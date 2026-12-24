"""
«نقل البيانات من برنامج تاني» (partners.import_legacy_data): download a template -> upload it filled -> preview
every row -> save (a DataImport that can be undone). The file waits between the steps in a private temp folder,
named by its sha256 (never under MEDIA). The archive of the old invoices (LegacyInvoice) is read with
partners.view_partner.
"""
import datetime
import hashlib
import os
import re
import tempfile
import time

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import connection
from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.tenant.core.decorators import custom_permission_required
from apps.tenant.core.excel import excel_response

from . import legacy_import as svc
from .models import DataImport, LegacyInvoice, Partner

MAX_UPLOAD = 30 * 1024 * 1024
TOKEN_RE = re.compile(r'^[0-9a-f]{64}\.xlsx$')
PREVIEW_ROWS = 400


def _folder():
    path = os.path.join(tempfile.gettempdir(), 'masar_legacy_import', getattr(connection, 'schema_name', '') or 'default')
    os.makedirs(path, exist_ok=True)
    return path


def _prune(folder, max_age=24 * 3600):
    """Files left from uploads that were never confirmed."""
    cutoff = time.time() - max_age
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        try:
            if TOKEN_RE.match(name) and os.path.getmtime(path) < cutoff:
                os.remove(path)
        except OSError:
            pass


def _discard(token):
    try:
        os.remove(os.path.join(_folder(), token))
    except OSError:
        pass


def _store(upload):
    if not (upload.name or '').lower().endswith(('.xlsx', '.xlsm')):
        raise svc.ImportFileError('ارفع ملف إكسيل ‎.xlsx (القالب بعد ما تملاه).')
    data = upload.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise svc.ImportFileError('الملف أكبر من 30 ميجا — قسّمه على كذا ملف.')
    token = f'{hashlib.sha256(data).hexdigest()}.xlsx'
    _prune(_folder())
    with open(os.path.join(_folder(), token), 'wb') as fh:
        fh.write(data)
    return token, data


def _load(token):
    if not TOKEN_RE.match(token or ''):
        raise svc.ImportFileError('الملف مش موجود — ارفعه تاني.')
    try:
        with open(os.path.join(_folder(), token), 'rb') as fh:
            return fh.read()
    except OSError:
        raise svc.ImportFileError('الملف مش موجود — ارفعه تاني.')


def _kind(value):
    return value if value in svc.KINDS else None


def _opening_date(text):
    try:
        return datetime.date.fromisoformat(text or '')
    except ValueError:
        return None


def _page(request, **extra):
    imports = DataImport.objects.select_related('created_by', 'reverted_by')[:50]
    return render(request, 'partners/data_import.html', {
        'title': 'نقل البيانات من برنامج تاني',
        'kinds': [(k, v['title']) for k, v in svc.KINDS.items()],
        'imports': imports, 'today': timezone.localdate(), **extra})


@login_required
@custom_permission_required('partners.import_legacy_data', redirect_url='core:main_screen')
def data_import(request):
    if request.method != 'POST':
        return _page(request)
    kind = _kind(request.POST.get('kind'))
    if kind is None:
        messages.error(request, 'اختار نوع البيانات.')
        return redirect('partners:data_import')
    partners = kind in (DataImport.CUSTOMERS, DataImport.SUPPLIERS)
    opening_date = _opening_date(request.POST.get('opening_date')) if partners else None
    if partners and opening_date is None:
        messages.error(request, 'اكتب تاريخ الأرصدة الافتتاحية (يوم بداية الشغل على البرنامج).')
        return redirect('partners:data_import')
    if partners and opening_date > timezone.localdate():
        messages.error(request, 'تاريخ الأرصدة الافتتاحية مينفعش يكون في المستقبل.')
        return redirect('partners:data_import')
    try:
        if request.POST.get('action') == 'confirm':
            token = request.POST.get('token', '')
            data = _load(token)
            plan = svc.make_plan(kind, data, opening_date)
            if not plan['ok']:
                messages.error(request, 'في صفوف غلط — صلّحها في الملف وارفعه تاني.')
            else:
                imp = svc.save_plan(plan, request.POST.get('file_name', ''), token[:64], user=request.user)
                _discard(token)
                messages.success(request, f'اتنقل {imp.get_kind_display()}: {imp.created_count} جديد'
                                 + (f'، {imp.updated_count} اتكمّلت بياناته' if imp.updated_count else '')
                                 + (f'، {imp.skipped_count} موجود قبل كده' if imp.skipped_count else '') + '.')
                if kind == DataImport.INVOICES and plan['rows']:
                    total = sum(len(r['lines']) for r in plan['rows'] if r['action'] == svc.NEW)
                    if total:
                        messages.info(request, f'ومعاهم {total} سطر أصناف.')
                return redirect('partners:data_import')
            return _page(request, plan=_view(plan), kind=kind, kind_title=svc.KINDS[kind]['title'], token=token,
                         file_name=request.POST.get('file_name', ''), opening_date=opening_date,
                         same_file=_same_file(token))
        upload = request.FILES.get('file')
        if not upload:
            raise svc.ImportFileError('اختار الملف.')
        token, data = _store(upload)
        plan = svc.make_plan(kind, data, opening_date)
    except svc.ImportFileError as e:
        messages.error(request, str(e))
        return redirect('partners:data_import')
    except ValidationError as e:
        messages.error(request, ' '.join(e.messages))
        return redirect('partners:data_import')
    return _page(request, plan=_view(plan), kind=kind, kind_title=svc.KINDS[kind]['title'], token=token,
                 file_name=upload.name, opening_date=opening_date, same_file=_same_file(token))


def _same_file(token):
    """The import this very file (same sha256) was saved as before, still standing."""
    return DataImport.objects.filter(file_hash=token[:64], reverted_at__isnull=True).first()


def _view(plan):
    """The rows to show: the wrong ones first, then the rest (at most PREVIEW_ROWS)."""
    rows = sorted(plan['rows'], key=lambda r: (r['action'] != svc.ERROR, r['row']))
    plan = dict(plan)
    plan['shown'] = [dict(r, action_label=svc.ACTION_LABELS[r['action']]) for r in rows[:PREVIEW_ROWS]]
    plan['hidden'] = max(len(rows) - PREVIEW_ROWS, 0)
    return plan


@login_required
@custom_permission_required('partners.import_legacy_data', redirect_url='core:main_screen')
def data_import_template(request, kind):
    if _kind(kind) is None:
        return redirect('partners:data_import')
    return excel_response(svc.build_template(kind), svc.KINDS[kind]['file'])


@login_required
@require_POST
@custom_permission_required('partners.import_legacy_data', redirect_url='core:main_screen')
def data_import_undo(request, pk):
    imp = get_object_or_404(DataImport, pk=pk)
    try:
        svc.undo_import(imp, user=request.user)
        messages.success(request, f'اتلغى نقل «{imp.get_kind_display()}» ({imp.file_name}).')
    except ValidationError as e:
        messages.error(request, ' '.join(e.messages))
    return redirect('partners:data_import')


@login_required
@custom_permission_required('partners.view_partner', redirect_url='core:main_screen')
def legacy_invoice_list(request):
    qs = LegacyInvoice.objects.filter(data_import__reverted_at__isnull=True).select_related('partner')
    q = (request.GET.get('q') or '').strip()
    kind = request.GET.get('kind') or ''
    partner = None
    if request.GET.get('partner', '').isdigit():
        partner = Partner.objects.filter(pk=request.GET['partner']).first()
        if partner:
            qs = qs.filter(partner=partner)
    if q:
        qs = qs.filter(Q(number__icontains=q) | Q(partner_name__icontains=q) | Q(partner__name__icontains=q))
    if kind in dict(LegacyInvoice.KIND_CHOICES):
        qs = qs.filter(kind=kind)
    date_from, date_to = _opening_date(request.GET.get('from')), _opening_date(request.GET.get('to'))
    if date_from:
        qs = qs.filter(date__gte=date_from)
    if date_to:
        qs = qs.filter(date__lte=date_to)
    totals = qs.aggregate(total=Sum('total'), paid=Sum('paid'), n=Count('id'))
    page = Paginator(qs.annotate(lines_count=Count('lines')).order_by('-date', '-id'), 50).get_page(request.GET.get('page'))
    query = request.GET.copy()
    query.pop('page', None)
    return render(request, 'partners/legacy_invoices.html', {
        'title': 'أرشيف فواتير البرنامج القديم', 'page': page, 'q': q, 'kind': kind, 'partner': partner,
        'kinds': LegacyInvoice.KIND_CHOICES, 'totals': totals, 'date_from': date_from, 'date_to': date_to,
        'query': query.urlencode()})


@login_required
@custom_permission_required('partners.view_partner', redirect_url='core:main_screen')
def legacy_invoice_detail(request, pk):
    inv = get_object_or_404(LegacyInvoice.objects.select_related('partner', 'data_import'),
                            pk=pk, data_import__reverted_at__isnull=True)
    return render(request, 'partners/legacy_invoice.html', {
        'title': f'{inv.get_kind_display()} رقم {inv.number} (البرنامج القديم)', 'inv': inv,
        'lines': inv.lines.all()})
