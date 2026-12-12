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
        return _promotion_report_excel(request, data, date_from, date_to)
    return render(request, 'pricing/promotion_report.html', {
        'title': 'تقرير العروض', 'rows': data, 'date_from': date_from, 'date_to': date_to,
        'total_cost': sum((r['cost'] for r in data), Decimal('0'))})


def _promotion_report_excel(request, data, date_from, date_to):
    from apps.tenant.core.excel import Sheet, build_workbook, excel_response
    qty = ('كمية صنف الشرط', 'buy_qty', 'qty'), ('كمية البونص', 'bonus_qty', 'qty'), ('تكلفة البونص', 'cost', 'money')
    summary = Sheet('العروض', [('العرض', lambda e: e['promotion'].name),
                               ('صنف الشرط', lambda e: e['promotion'].buy_product.name), *qty], data,
                    totals=['الإجمالي', '', None, None, sum((e['cost'] for e in data), Decimal('0'))])
    detail = Sheet('التفاصيل', [('العرض', 'promotion'), ('المندوب', 'rep'), ('العميل', 'partner'), *qty],
                   [{**r, 'promotion': e['promotion'].name, 'rep': str(r['rep'] or '—'), 'partner': str(r['partner'] or '—')}
                    for e in data for r in e['rows']])
    wb = build_workbook('تقرير العروض', period=f'من {date_from} إلى {date_to}', sheets=[summary, detail],
                        request=request)
    return excel_response(wb, f'promotions_{date_from}_{date_to}.xlsx')
