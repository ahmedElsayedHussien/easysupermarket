"""شاشة العروض: list (pricing.view_promotion); add / edit / stop / delete (pricing.manage_promotion)."""
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST

from apps.tenant.core.access import allowed_branches
from apps.tenant.core.decorators import custom_permission_required

from . import promotions as svc
from .models import Promotion


def _products():
    from apps.tenant.inventory.models import Product
    return Product.objects.filter(is_active=True).exclude(product_type__in=['SERIALIZED', 'SERVICE']).order_by('name')


def _qty(raw, label, required=True):
    raw = (raw or '').strip()
    if not raw:
        if required:
            raise ValidationError(f'اكتب {label}.')
        return None
    try:
        return Decimal(raw)
    except InvalidOperation:
        raise ValidationError(f'{label} مش رقم صحيح.')


@login_required
@custom_permission_required('pricing.view_promotion', redirect_url='core:main_screen')
def promotion_list(request):
    promos = Promotion.objects.select_related('buy_product', 'free_product').prefetch_related('branches')
    return render(request, 'pricing/promotion_list.html', {
        'title': 'العروض', 'promotions': promos,
        'can_manage': request.user.has_perm('pricing.manage_promotion')})


@login_required
@custom_permission_required('pricing.manage_promotion', redirect_url='pricing:promotion_list')
def promotion_form(request, pk=None):
    promo = get_object_or_404(Promotion, pk=pk) if pk else Promotion()
    branches = allowed_branches(request)
    if request.method == 'POST':
        try:
            products = {str(p.pk): p for p in _products()}
            promo.name = (request.POST.get('name') or '').strip()[:150]
            if not (promo.pk and svc.promotion_used(promo)):              # a used promotion keeps its rule
                promo.buy_product = products.get(request.POST.get('buy_product') or '')
                promo.free_product = products.get(request.POST.get('free_product') or '') or promo.buy_product
                promo.buy_qty = _qty(request.POST.get('buy_qty'), 'كمية الشرط')
                promo.free_qty = _qty(request.POST.get('free_qty'), 'كمية البونص')
                promo.max_free_per_invoice = _qty(request.POST.get('max_free_per_invoice'), 'أقصى بونص',
                                                  required=False)
            promo.date_from = parse_date(request.POST.get('date_from') or '') or promo.date_from
            promo.date_to = parse_date(request.POST.get('date_to') or '')
            promo.for_rep_app = bool(request.POST.get('for_rep_app'))
            promo.for_office = bool(request.POST.get('for_office'))
            promo.is_active = bool(request.POST.get('is_active'))
            branch_ids = [b.pk for b in branches.filter(pk__in=request.POST.getlist('branches'))]
            svc.save_promotion(promo, branch_ids, user=request.user)
            messages.success(request, f'اتحفظ العرض «{promo.name}».')
            return redirect('pricing:promotion_list')
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
    return render(request, 'pricing/promotion_form.html', {
        'title': 'تعديل عرض' if pk else 'عرض جديد', 'promo': promo, 'products': _products(),
        'used': bool(promo.pk) and svc.promotion_used(promo),
        'branches': branches, 'chosen': set(promo.branches.values_list('pk', flat=True)) if promo.pk else set()})


@login_required
@require_POST
@custom_permission_required('pricing.manage_promotion', redirect_url='pricing:promotion_list')
def promotion_toggle(request, pk):
    promo = get_object_or_404(Promotion, pk=pk)
    try:
        if promo.is_active:
            svc.stop_promotion(promo)                                   # stopping: is_active only
        else:
            promo.is_active = True                                       # starting: the full validation
            svc.save_promotion(promo, list(promo.branches.values_list('pk', flat=True)))
        messages.success(request, f'العرض «{promo.name}» ' + ('اشتغل.' if promo.is_active else 'اتوقف.'))
    except ValidationError as e:
        messages.error(request, ' '.join(e.messages))
    return redirect('pricing:promotion_list')


@login_required
@require_POST
@custom_permission_required('pricing.manage_promotion', redirect_url='pricing:promotion_list')
def promotion_delete(request, pk):
    promo = get_object_or_404(Promotion, pk=pk)
    if svc.promotion_used(promo):
        messages.error(request, f'العرض «{promo.name}» اتستخدم في فواتير مرحّلة — مينفعش يتمسح، وقّفه بس.')
    else:
        promo.delete()
        messages.success(request, 'اتمسح العرض.')
    return redirect('pricing:promotion_list')


@login_required
@custom_permission_required('pricing.view_promotion', redirect_url='core:main_screen')
def promotion_report_view(request):
    """تقرير العروض: per promotion in a period (net of returns), detail per rep and customer, Excel export."""
    import datetime
    from django.utils import timezone
    from apps.tenant.core.access import filter_by_branch
    from .promotion_report import promotion_report
    today = timezone.localdate()
    date_to = parse_date(request.GET.get('to') or '') or today
    date_from = parse_date(request.GET.get('from') or '') or date_to.replace(day=1)
    data = promotion_report(date_from, date_to, scope=lambda qs, field: filter_by_branch(qs, request, field))
    if request.GET.get('export') == 'xlsx':
        return _promotion_report_excel(data, date_from, date_to)
    return render(request, 'pricing/promotion_report.html', {
        'title': 'تقرير العروض', 'rows': data, 'date_from': date_from, 'date_to': date_to,
        'total_cost': sum((r['cost'] for r in data), Decimal('0'))})


def _promotion_report_excel(data, date_from, date_to):
    import openpyxl
    from django.http import HttpResponse
    from openpyxl.styles import Font
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'العروض'
    ws.sheet_view.rightToLeft = True
    ws.append(['العرض', 'صنف الشرط', 'كمية صنف الشرط', 'كمية البونص', 'تكلفة البونص'])
    for e in data:
        ws.append([e['promotion'].name, e['promotion'].buy_product.name, float(e['buy_qty']), float(e['bonus_qty']),
                   float(e['cost'])])
    detail = wb.create_sheet('التفاصيل')
    detail.sheet_view.rightToLeft = True
    detail.append(['العرض', 'المندوب', 'العميل', 'كمية صنف الشرط', 'كمية البونص', 'تكلفة البونص'])
    for e in data:
        for r in e['rows']:
            detail.append([e['promotion'].name, str(r['rep'] or '—'), str(r['partner'] or '—'), float(r['buy_qty']),
                           float(r['bonus_qty']), float(r['cost'])])
    for sheet in (ws, detail):
        for cell in sheet[1]:
            cell.font = Font(bold=True)
    resp = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp['Content-Disposition'] = f'attachment; filename="promotions_{date_from}_{date_to}.xlsx"'
    wb.save(resp)
    return resp
