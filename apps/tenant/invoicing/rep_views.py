"""مناديب المبيعات (invoicing.rep_services)."""
import datetime
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from apps.tenant.core.access import allowed_branches, filter_by_branch
from apps.tenant.core.decorators import custom_permission_required
from apps.tenant.core.idempotency import idempotent_post
from apps.tenant.core.models import Employee
from apps.tenant.inventory.models import InventoryBatch, Warehouse

from apps.tenant.accounting.models import Treasury

from . import rep_services as svc
from . import van_services as van
from .models import Invoice, SalesRep

AR_MONTHS = ['يناير', 'فبراير', 'مارس', 'أبريل', 'مايو', 'يونيو', 'يوليو', 'أغسطس', 'سبتمبر', 'أكتوبر', 'نوفمبر', 'ديسمبر']


def _period(request):
    today = timezone.localdate()
    try:
        y, m = int(request.GET.get('year') or today.year), int(request.GET.get('month') or today.month)
        if 1 <= m <= 12:
            return y, m
    except ValueError:
        pass
    return today.year, today.month


def _pick(model, request, field):
    """The chosen warehouse / treasury — of the user's branch (the admin's: the header's); another one is refused."""
    v = request.POST.get(field) or ''
    if not v.isdigit():
        return None
    found = filter_by_branch(model.objects.all(), request).filter(pk=int(v)).first()
    if found is None:
        raise ValidationError('المخزن / الخزنة المختارة مش من فرعك.')
    return found


def _rep_candidates(request):
    """Active employees who are not reps yet (incl. ones not linked to a branch: the rep's branch is chosen
    on creation)."""
    from django.db.models import Q
    used = SalesRep.objects.values('employee_id')
    qs = Employee.objects.filter(user__is_active=True).exclude(id__in=used)
    return qs.filter(Q(branch__in=allowed_branches(request)) | Q(branch__isnull=True))


def _source_warehouses():
    """Warehouses a rep can load from: active, not a rep's van."""
    vans = SalesRep.objects.exclude(van_warehouse=None).values('van_warehouse')
    return Warehouse.objects.filter(is_active=True, is_damaged=False).exclude(pk__in=vans).order_by(
        'branch__name', 'name')


def _reps(request):
    return filter_by_branch(SalesRep.objects.select_related('employee__user', 'employee__branch', 'van_warehouse'),
                            request, 'employee__branch')


@login_required
@custom_permission_required('invoicing.view_rep_shortage_report', redirect_url='core:main_screen')
def shortage_report(request):
    """تقرير فواتير عجز المناديب: per rep, the van and the damaged store apart, with an Excel export."""
    import datetime
    from django.utils.dateparse import parse_date
    from . import rep_shortage as rs
    today = timezone.localdate()
    date_from = parse_date(request.GET.get('from') or '') or today.replace(day=1)
    date_to = parse_date(request.GET.get('to') or '') or today
    reps = filter_by_branch(SalesRep.objects.all(), request, 'employee__branch')
    rows = rs.report(date_from, date_to, reps)
    totals = {k: sum((r[k] for r in rows), 0) for k in ('van_n', 'van_total', 'damaged_n', 'damaged_total', 'n', 'total')}
    if request.GET.get('export') == 'excel':
        from apps.tenant.core.excel import build_workbook, excel_response
        columns = [('المندوب', lambda r: str(r['rep'])), ('عجز العربية — عدد', 'van_n', 'int'),
                   ('عجز العربية — إجمالي', 'van_total', 'money'), ('عجز التوالف — عدد', 'damaged_n', 'int'),
                   ('عجز التوالف — إجمالي', 'damaged_total', 'money'), ('عدد الفواتير', 'n', 'int'),
                   ('الإجمالي', 'total', 'money')]
        foot = ['الإجمالي', totals['van_n'], totals['van_total'], totals['damaged_n'], totals['damaged_total'],
                totals['n'], totals['total']]
        wb = build_workbook('فواتير عجز المناديب', columns, rows, period=f'من {date_from} إلى {date_to}',
                            totals=foot, request=request)
        return excel_response(wb, f'rep_shortages_{date_from}_{date_to}.xlsx')
    return render(request, 'invoicing/rep_shortage_report.html', {
        'title': 'فواتير عجز المناديب', 'rows': rows, 'totals': totals, 'date_from': date_from, 'date_to': date_to,
    })


@login_required
@custom_permission_required('invoicing.view_salesrep', redirect_url='core:main_screen')
def rep_list(request):
    if request.method == 'POST':
        if not request.user.has_perm('invoicing.add_salesrep'):
            messages.error(request, 'عفواً، لا تملك صلاحية إضافة مناديب.')
            return redirect('invoicing:rep_list')
        from django.db import transaction
        emp = _rep_candidates(request).filter(pk=request.POST.get('employee') or 0).first()
        branch = allowed_branches(request).filter(pk=request.POST.get('branch') or 0).first()
        source = _source_warehouses().filter(pk=request.POST.get('source_warehouse') or 0).first()
        try:
            if emp is None:
                raise ValidationError('اختار موظف مش مندوب بالفعل.')
            if branch is None:
                raise ValidationError('اختار فرع المندوب.')
            if source is None or source.branch_id != branch.id:
                raise ValidationError(f'اختار المخزن اللي هيحمّل منه من مخازن فرع {branch.name}.')
            with transaction.atomic():
                emp.branch = branch                       # the rep belongs to the chosen branch
                emp.save(update_fields=['branch'])
                rep = SalesRep.objects.create(
                    employee=emp, source_warehouse=source,
                    commission_rate=Decimal(request.POST.get('commission_rate') or '0'),
                    monthly_target=Decimal(request.POST.get('monthly_target') or '0'))
                van.ensure_rep_setup(rep, create_van=True, create_treasury=True)   # in the rep's branch
            messages.success(request, f'اتضاف المندوب {rep} على فرع {branch.name}: اتعمل له «{rep.van_warehouse.name}» '
                                      f'و«{rep.treasury.name}»، وبيحمّل من {source.name}.'
                             + ('' if emp.role == 'SALES_REP' else
                                ' خلّي دوره «مندوب مبيعات» من شاشة المستخدمين عشان يدخل على واجهة الموبايل.'))
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
        except InvalidOperation:
            messages.error(request, 'نسبة أو تارجت غير صالح.')
        return redirect('invoicing:rep_list')
    year, month = _period(request)
    reps = list(_reps(request))
    perf = svc.month_performance(reps, year, month)
    credit = svc.rep_credit_exposure(reps)                  # حد الآجل: one call for the whole list
    unsettled = svc.rep_unsettled_collections(reps)
    for r in perf.values():
        r['credit'] = credit.get(r['rep'].pk)
        r['unsettled'] = unsettled[r['rep'].pk]['total']
    rows = sorted(perf.values(), key=lambda r: -r['net'])
    totals = {k: sum((r[k] for r in rows), Decimal('0')) for k in ('net', 'target', 'commission')}
    return render(request, 'invoicing/rep_list.html', {
        'title': 'مناديب المبيعات', 'rows': rows, 'totals': totals, 'year': year, 'month': month,
        'month_name': AR_MONTHS[month - 1], 'months': list(enumerate(AR_MONTHS, start=1)),
        'employees': _rep_candidates(request).select_related('user', 'branch'),
        'branches': allowed_branches(request),
        'source_warehouses': _source_warehouses().filter(branch__in=allowed_branches(request)).select_related('branch'),
        'can_add': request.user.has_perm('invoicing.add_salesrep'),
    })


@login_required
@custom_permission_required('invoicing.view_salesrep', redirect_url='core:main_screen')
def rep_detail(request, pk):
    rep = get_object_or_404(_reps(request), pk=pk)
    year, month = _period(request)
    if request.method == 'POST':
        action = request.POST.get('action')
        try:
            if action == 'settings' and request.user.has_perm('invoicing.change_salesrep'):
                rep.van_warehouse = _pick(Warehouse, request, 'van_warehouse')
                rep.treasury = _pick(Treasury, request, 'treasury')
                rep.source_warehouse = _pick(Warehouse, request, 'source_warehouse')
                if rep.source_warehouse_id and rep.source_warehouse_id == rep.van_warehouse_id:
                    raise ValidationError('مخزن التحميل لازم يكون غير مخزن العربية.')
                rep.commission_rate = Decimal(request.POST.get('commission_rate') or '0')
                rep.monthly_target = Decimal(request.POST.get('monthly_target') or '0')
                rep.is_active = bool(request.POST.get('is_active'))
                rep.save()
                van.ensure_rep_setup(rep, create_van=request.POST.get('van_warehouse') == 'new',
                                     create_treasury=request.POST.get('treasury') == 'new')
                van.sync_rep_branch(rep)
                messages.success(request, 'اتحفظت إعدادات المندوب.')
            elif action == 'approve' and request.user.has_perm('invoicing.add_repcommission'):
                c = svc.approve_commission(rep, int(request.POST.get('year')), int(request.POST.get('month')),
                                           user=request.user)
                messages.success(request, f'اتعمدت عمولة {c.month}/{c.year}: {c.amount} — هتتضاف لمرتبه في المسير.')
            else:
                messages.error(request, 'عفواً، لا تملك الصلاحية.')
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
        except (InvalidOperation, ValueError, TypeError):
            messages.error(request, 'بيانات غير صالحة.')
        return redirect(f'{request.path}?year={year}&month={month}')
    perf = svc.month_performance([rep], year, month)[rep.id]
    van_stock = []
    if rep.van_warehouse_id:
        van_stock = list(InventoryBatch.objects.filter(warehouse=rep.van_warehouse, quantity_remaining__gt=0)
                         .values('product__name').annotate(q=Sum('quantity_remaining')).order_by('product__name'))
    main_wh = filter_by_branch(Warehouse.objects.filter(is_active=True), request).exclude(
        pk=rep.van_warehouse_id).first()
    month_invoices = Invoice.objects.filter(sales_rep=rep, status=Invoice.POSTED, date__year=year, date__month=month)
    invoices = (month_invoices.exclude(partner__is_rep_shortage=True)
                .select_related('partner').order_by('-date', '-id')[:30])
    shortage_invoices = list(month_invoices.filter(partner__is_rep_shortage=True).order_by('-date', '-id'))
    from .models import LoadingOrder, RepCashHandover, UnloadingOrder
    return render(request, 'invoicing/rep_detail.html', {
        'title': f'المندوب {rep}', 'rep': rep, 'perf': perf, 'year': year, 'month': month,
        'credit': svc.rep_credit_exposure([rep])[rep.pk],
        'unsettled': svc.rep_unsettled_collections([rep])[rep.pk]['total'],
        'cash': van.cash_balance(rep), 'source_wh': van.default_source_warehouse(rep),
        'rep_credit': __import__('apps.tenant.invoicing.rep_credit', fromlist=['balance']).balance(rep),
        'treasuries': filter_by_branch(Treasury.objects.all(), request),
        'loadings': LoadingOrder.objects.filter(rep=rep).order_by('-id')[:8],
        'unloadings': UnloadingOrder.objects.filter(rep=rep).order_by('-id')[:5],
        'handovers': RepCashHandover.objects.filter(rep=rep).order_by('-id')[:5],
        'month_name': AR_MONTHS[month - 1], 'months': list(enumerate(AR_MONTHS, start=1)),
        'van_stock': van_stock, 'main_wh': main_wh, 'invoices': invoices, 'shortage_invoices': shortage_invoices,
        'warehouses': filter_by_branch(Warehouse.objects.filter(is_active=True, is_damaged=False), request),
        'can_change': request.user.has_perm('invoicing.change_salesrep'),
        'can_approve': request.user.has_perm('invoicing.add_repcommission'),
    })


# ---------------------------------------------------------------------------- حدود آجل المناديب
def _usage_level(e):
    """(percent used, colour) — green under 80%, yellow 80-99%, red at 100% or more; no limit: (None, '')."""
    if e['limit'] is None:
        return None, ''
    pct = Decimal('100') if e['limit'] <= 0 else (e['used'] / e['limit'] * 100).quantize(Decimal('1'))
    if e['limit'] <= 0 and e['used'] <= 0:
        pct = Decimal('100')                      # a zero limit: no credit at all
    return pct, ('red' if pct >= 100 else 'yellow' if pct >= 80 else 'green')


def _parse_limit(raw, rep):
    """'' -> None (no limit); else a money amount >= 0."""
    from apps.tenant.core.money import money
    raw = (raw or '').strip().replace(',', '')
    if raw == '':
        return None
    try:
        value = money(Decimal(raw))
    except (InvalidOperation, ValueError):
        raise ValidationError(f'حد الآجل لـ {rep} مش رقم صحيح.')
    if value < 0:
        raise ValidationError(f'حد الآجل لـ {rep} لازم يكون صفر أو أكتر.')
    return value


@login_required
@custom_permission_required('invoicing.set_rep_credit_limit', redirect_url='core:main_screen')
@idempotent_post
def rep_credit_limits(request):
    """حدود آجل المناديب: every active rep of the user's branches, his limit (editable), what his credit sales owe
    and what is left — one rep_credit_exposure() call for the whole table, one «حفظ» for all of it. Every change
    is in the AuditLog (core.audit TRACKED); a limit under what is already used is saved with a warning."""
    from django.db import transaction
    reps = list(_reps(request).filter(is_active=True).order_by('employee__user__first_name', 'pk'))
    if request.method == 'POST':
        try:
            changed = []
            for rep in reps:
                key = f'limit_{rep.pk}'
                if key not in request.POST:
                    continue
                value = _parse_limit(request.POST.get(key), rep)
                if value != rep.credit_limit:
                    rep.credit_limit = value
                    changed.append(rep)
            with transaction.atomic():
                for rep in changed:
                    rep.save(update_fields=['credit_limit'])        # audited (old -> new, who)
            if changed:
                messages.success(request, f'اتحفظت حدود الآجل ({len(changed)} مندوب).')
                exposure = svc.rep_credit_exposure(changed)
                for rep in changed:
                    e = exposure[rep.pk]
                    if e['limit'] is not None and e['used'] > e['limit']:
                        messages.warning(request, f'{rep}: المستخدم {e["used"]:,.2f} أكبر من الحد {e["limit"]:,.2f} — '
                                                  'البيع الآجل للمندوب هيقف لحد ما يحصّل.')
            else:
                messages.info(request, 'مفيش تغيير في الحدود.')
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
        return redirect('core:rep_credit_limits')

    exposure = svc.rep_credit_exposure(reps)
    unsettled = svc.rep_unsettled_collections(reps)
    rows = []
    for rep in reps:
        e = exposure[rep.pk]
        pct, level = _usage_level(e)
        rows.append({'rep': rep, 'limit': e['limit'], 'used': e['used'], 'available': e['available'],
                     'unsettled': unsettled[rep.pk]['total'], 'pct': pct, 'level': level})
    return render(request, 'invoicing/rep_credit_limits.html', {'title': 'حدود آجل المناديب', 'rows': rows})


# ---------------------------------------------------------------------------- أعمار ديون المناديب
def _rep_aging_excel(request, data, labels):
    from apps.tenant.core.excel import Sheet, build_workbook, excel_response
    buckets = [(label, (lambda i: lambda r: r['buckets'][i])(i), 'money') for i, label in enumerate(labels)]
    summary = Sheet('ملخص المناديب', [('المندوب', lambda r: str(r['rep'])), *buckets, ('الإجمالي', 'total', 'money')],
                    data, totals=['الإجمالي', *[sum((r['buckets'][i] for r in data), Decimal('0'))
                                                for i in range(len(labels))],
                                  sum((r['total'] for r in data), Decimal('0'))])
    detail = Sheet('تفاصيل العملاء', [('المندوب', 'rep'), ('العميل', 'partner'), *buckets, ('الإجمالي', 'total', 'money'),
                                      ('أقدم تأخير (يوم)', 'oldest', 'int')],
                   [{**c, 'rep': str(r['rep']), 'partner': c['partner'].name} for r in data for c in r['customers']])
    wb = build_workbook('أعمار ديون المناديب', sheets=[summary, detail], request=request)
    return excel_response(wb, 'rep_aging.xlsx')


@login_required
@custom_permission_required('invoicing.view_rep_aging', redirect_url='core:main_screen')
def rep_aging(request):
    """أعمار ديون المناديب: what every rep's credit sales still owe, split by days past the due date, with the detail
    per customer; ?export=xlsx downloads it. One rep_aging() call (one open_invoices) for the whole page."""
    from apps.tenant.accounting.allocation_services import AGE_BUCKETS
    labels = [label for _, _, label in AGE_BUCKETS]
    data = svc.rep_aging(_reps(request).order_by('pk'))
    if request.GET.get('export') == 'xlsx':
        return _rep_aging_excel(request, data, labels)
    totals = [sum((r['buckets'][i] for r in data), Decimal('0')) for i in range(len(labels))]
    return render(request, 'invoicing/rep_aging.html', {
        'title': 'أعمار ديون المناديب', 'rows': data, 'labels': labels, 'totals': totals,
        'grand_total': sum(totals, Decimal('0'))})


# ---------------------------------------------------------------------------- لوحة المناديب
@login_required
@custom_permission_required('invoicing.view_rep_dashboard', redirect_url='core:main_screen')
def rep_dashboard_view(request):
    """لوحة المناديب: a card per active rep of the user's branches for today (rep_dashboard: one batch for all)."""
    from .rep_day import unclosed_days
    date, alerts_only, data = _rep_dashboard_data(request)
    late = filter_by_branch(unclosed_days().select_related('rep__employee__user'), request, 'rep__employee__branch')
    return render(request, 'invoicing/rep_dashboard.html', {
        'late_days': list(late.order_by('date', 'pk')),
        'title': 'لوحة المناديب', 'date': date, 'today': timezone.localdate(), 'alerts_only': alerts_only,
        'is_today': date == timezone.localdate(), **data})


def _rep_dashboard_data(request):
    """(date, alerts_only, rep_dashboard data) from ?date= (today or any day before — never the future) and
    ?alerts=; active reps of the user's branches."""
    from django.utils.dateparse import parse_date
    from .rep_dashboard import rep_dashboard
    today = timezone.localdate()
    date = min(parse_date(request.GET.get('date') or '') or today, today)
    reps = _reps(request).filter(is_active=True).select_related('treasury').order_by('employee__user__first_name', 'pk')
    alerts_only = bool(request.GET.get('alerts'))
    return date, alerts_only, rep_dashboard(reps, date, alerts_only=alerts_only)


@login_required
@custom_permission_required('invoicing.view_rep_dashboard', redirect_url='core:main_screen')
def rep_dashboard_data(request):
    """The auto-refresh of «لوحة المناديب» (every 60 s): the same service and permission, as JSON — the figures,
    and the cards / totals rendered (the page swaps them without reloading)."""
    from django.http import JsonResponse
    from django.template.loader import render_to_string
    from .rep_dashboard import as_json
    date, alerts_only, data = _rep_dashboard_data(request)
    html = render_to_string('invoicing/_rep_dashboard_cards.html', {**data, 'date': date, 'alerts_only': alerts_only,
                                                                       'is_today': date == timezone.localdate()},
                            request=request)
    return JsonResponse({'date': date.isoformat(), **as_json(data), 'html': html})
