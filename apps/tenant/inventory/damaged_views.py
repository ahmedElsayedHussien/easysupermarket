"""التالف: «أعمار التالف» (what sits in the damaged-goods warehouses, since when, and its four ways out), «محاضر
الإعدام» (list, new, print, cancel) and «بيع تالف / خردة» (invoicing.scrap_sale)."""
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import DecimalField, F, ExpressionWrapper
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date

from apps.tenant.core import reasons
from apps.tenant.core.access import filter_by_branch
from apps.tenant.core.decorators import custom_permission_required
from apps.tenant.core.idempotency import idempotent_post, new_form_key

from .models import DamagedDisposal, InventoryBatch, Product, Warehouse

VIEW_PERM = 'inventory.view_damageddisposal'
DISPOSE_PERM = 'inventory.dispose_damaged'
SELL_PERM = 'inventory.sell_damaged'
ZERO = Decimal('0')


def damaged_stores(request):
    """The damaged-goods warehouses of the user's branch scope (a rep's «توالف العربية» included: it is damaged
    stock too, though only unloading empties it)."""
    return filter_by_branch(Warehouse.objects.filter(is_damaged=True, is_active=True).select_related('branch'),
                            request)


def _int(raw):
    return int(raw) if str(raw or '').isdigit() else None


@login_required
@custom_permission_required(VIEW_PERM, redirect_url='core:main_screen')
def damaged_aging(request):
    """«أعمار التالف»: each batch in a damaged-goods warehouse — the product, the warehouse, the quantity, its value,
    the day it came in and how long ago — with its ways out (supplier return, back to sound, disposal, scrap sale).
    Filters: branch, warehouse, «أقدم من» (days); Excel."""
    from apps.tenant.core.access import allowed_branches
    stores = damaged_stores(request)
    branch_id, warehouse_id, min_days = (_int(request.GET.get('branch')), _int(request.GET.get('warehouse')),
                                         _int(request.GET.get('days')))
    q = (request.GET.get('q') or '').strip()
    batches = (InventoryBatch.objects.filter(warehouse__in=stores, quantity_remaining__gt=0)
               .select_related('product', 'warehouse__branch')
               .annotate(value=ExpressionWrapper(F('quantity_remaining') * F('unit_cost'),
                                                 output_field=DecimalField(max_digits=24, decimal_places=4))))
    if branch_id:
        batches = batches.filter(warehouse__branch_id=branch_id)
    if warehouse_id:
        batches = batches.filter(warehouse_id=warehouse_id)
    if q:
        batches = batches.filter(product__name__icontains=q) | batches.filter(product__barcode=q)
    today = timezone.localdate()
    rows = []
    for b in batches.order_by('created_at', 'id'):
        entered = timezone.localtime(b.created_at).date() if b.created_at else today
        days = (today - entered).days
        if min_days and days < min_days:
            continue
        rows.append({'batch': b, 'product': b.product, 'warehouse': b.warehouse, 'qty': b.quantity_remaining,
                     'value': b.value, 'entered': entered, 'days': days})
    total_qty = sum((r['qty'] for r in rows), ZERO)
    total_value = sum((r['value'] for r in rows), ZERO)

    if request.GET.get('export') == 'excel':
        from apps.tenant.core.excel import build_workbook, excel_response
        columns = [('الصنف', lambda r: r['product'].name), ('الباركود', lambda r: r['product'].barcode or ''),
                   ('المخزن', lambda r: r['warehouse'].name), ('الفرع', lambda r: str(r['warehouse'].branch or '')),
                   ('الكمية', lambda r: r['qty'], 'qty'), ('القيمة', lambda r: r['value'], 'money'),
                   ('تاريخ دخوله التالف', lambda r: r['entered'], 'date'), ('عدد الأيام', lambda r: r['days'], 'int')]
        wb = build_workbook('أعمار التالف', columns, rows, request=request, period=f'حتى {today}',
                            totals=['الإجمالي', '', '', '', total_qty, total_value, '', ''])
        return excel_response(wb, 'damaged_aging.xlsx')

    return render(request, 'inventory/damaged_aging.html', {
        'title': 'أعمار التالف', 'rows': rows, 'total_qty': total_qty, 'total_value': total_value,
        'stores': stores, 'branches': allowed_branches(request), 'branch_id': branch_id,
        'warehouse_id': warehouse_id, 'min_days': min_days, 'q': q,
        'can_dispose': request.user.has_perm(DISPOSE_PERM), 'can_sell': request.user.has_perm(SELL_PERM),
        'can_transfer': request.user.has_perm('inventory.change_inventorybatch'),
        'can_return': request.user.has_perm('invoicing.view_invoice'),
    })


@login_required
@custom_permission_required(VIEW_PERM, redirect_url='core:main_screen')
def disposal_list(request):
    """«محاضر الإعدام» of the user's branch's damaged warehouses."""
    from django.core.paginator import Paginator
    qs = (filter_by_branch(DamagedDisposal.objects.all(), request, 'warehouse__branch')
          .select_related('warehouse__branch', 'reason', 'created_by').order_by('-date', '-id'))
    page_obj = Paginator(qs, 25).get_page(request.GET.get('page'))
    return render(request, 'inventory/disposal_list.html', {
        'title': 'محاضر الإعدام', 'disposals': page_obj, 'page_obj': page_obj,
        'can_dispose': request.user.has_perm(DISPOSE_PERM)})


def _rows(post):
    out = []
    ids, qtys = post.getlist('product_id[]'), post.getlist('quantity[]')
    products = Product.objects.in_bulk([int(i) for i in ids if str(i).isdigit()])
    for i, pid in enumerate(ids):
        raw = (qtys[i] if i < len(qtys) else '').strip().replace(',', '')
        if not str(pid).isdigit() and not raw:
            continue
        p = products.get(int(pid)) if str(pid).isdigit() else None
        if p is None:
            raise ValidationError('اختار الصنف في كل سطر.')
        try:
            qty = Decimal(raw)
        except (InvalidOperation, ValueError):
            raise ValidationError(f'"{p.name}": الكمية مش رقم.')
        if not qty.is_finite() or qty <= 0:
            raise ValidationError(f'"{p.name}": الكمية لازم تكون أكبر من صفر.')
        out.append((p, qty))
    return out


def _stock_of(store):
    """[(product, quantity, value)] in a damaged warehouse — what the disposal / scrap-sale screens offer."""
    from django.db.models import Sum
    rows = (InventoryBatch.objects.filter(warehouse=store, quantity_remaining__gt=0).order_by()
            .values('product_id').annotate(q=Sum('quantity_remaining'),
                                           v=Sum(F('quantity_remaining') * F('unit_cost'),
                                                 output_field=DecimalField(max_digits=24, decimal_places=4))))
    products = Product.objects.in_bulk([r['product_id'] for r in rows])
    return sorted(((products[r['product_id']], r['q'], r['v']) for r in rows), key=lambda t: t[0].name)


@login_required
@custom_permission_required(DISPOSE_PERM, redirect_url='core:main_screen')
@idempotent_post
def disposal_create(request):
    """«محضر إعدام جديد»: a damaged warehouse, its products and quantities, the reason (required), the committee."""
    from .disposal import create_disposal
    stores = damaged_stores(request)
    store = stores.filter(pk=_int(request.POST.get('warehouse') or request.GET.get('warehouse')) or 0).first()
    if request.method == 'POST':
        def _do():
            if store is None:
                raise ValidationError('اختار مخزن التالف.')
            reason = reasons.required(reasons.STOCK_ADJ, request.POST.get('reason'), 'سبب الإعدام')
            return create_disposal(store, _rows(request.POST), reason, user=request.user,
                                   committee=request.POST.get('committee', ''), notes=request.POST.get('notes', ''),
                                   date=parse_date(request.POST.get('date') or '') or None)
        try:
            doc = _do()
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
        else:
            messages.success(request, f'اتعمل محضر الإعدام {doc.number} بتكلفة {doc.total_cost:.2f}.')
            return redirect('inventory:disposal_detail', pk=doc.pk)
    return render(request, 'inventory/disposal_form.html', {
        'title': 'محضر إعدام جديد', 'stores': stores, 'store': store, 'stock': _stock_of(store) if store else [],
        'reasons': reasons.choices(reasons.STOCK_ADJ), 'form_key': new_form_key(request),
        'picked': _int(request.GET.get('product')), 'today': timezone.localdate()})


@login_required
@custom_permission_required(VIEW_PERM, redirect_url='core:main_screen')
def disposal_detail(request, pk):
    """The disposal, printable with the committee's signatures."""
    doc = get_object_or_404(filter_by_branch(DamagedDisposal.objects.all(), request, 'warehouse__branch')
                            .select_related('warehouse__branch', 'reason', 'created_by', 'entry', 'cancel_reason'),
                            pk=pk)
    committee = [n.strip() for n in doc.committee.replace('،', '\n').replace(',', '\n').splitlines() if n.strip()]
    return render(request, 'inventory/disposal_detail.html', {
        'title': f'محضر إعدام {doc.number}', 'doc': doc, 'lines': doc.lines.select_related('product'),
        'committee': committee, 'can_cancel': request.user.has_perm(DISPOSE_PERM) and doc.status == doc.POSTED,
        'cancel_reasons': reasons.choices(reasons.CANCEL)})


@login_required
@custom_permission_required(DISPOSE_PERM, redirect_url='core:main_screen')
def disposal_cancel(request, pk):
    from .disposal import cancel_disposal
    doc = get_object_or_404(filter_by_branch(DamagedDisposal.objects.all(), request, 'warehouse__branch'), pk=pk)
    if request.method == 'POST':
        try:
            reason = reasons.required(reasons.CANCEL, request.POST.get('reason'))
            cancel_disposal(doc, reason, user=request.user)
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
        else:
            messages.success(request, f'اتلغى محضر الإعدام {doc.number} ورجعت البضاعة لمخزن التالف.')
    return redirect('inventory:disposal_detail', pk=doc.pk)


@login_required
@custom_permission_required(SELL_PERM, redirect_url='core:main_screen')
def scrap_sale_create(request):
    """«بيع تالف / خردة»: a sale invoice from a damaged warehouse, at the price agreed (posted at once)."""
    from apps.tenant.accounting.forms import scoped_treasuries
    from apps.tenant.invoicing.models import Invoice
    from apps.tenant.invoicing.scrap_sale import create_scrap_sale, scrap_warehouses
    from apps.tenant.partners.models import Partner
    stores = scrap_warehouses(request.user)
    store = stores.filter(pk=_int(request.POST.get('warehouse') or request.GET.get('warehouse')) or 0).first()
    if request.method == 'POST':
        ids, qtys, prices = (request.POST.getlist('product_id[]'), request.POST.getlist('quantity[]'),
                             request.POST.getlist('price[]'))
        data = {'warehouse_id': store.pk if store else None, 'partner_id': request.POST.get('partner') or None,
                'date': request.POST.get('date') or None, 'payment': request.POST.get('payment') or Invoice.CASH,
                'treasury_id': request.POST.get('treasury') or None, 'notes': request.POST.get('notes', ''),
                'idempotency_key': request.POST.get('idempotency_key'),
                'lines': [{'product_id': pid, 'qty': (qtys[i] if i < len(qtys) else '').replace(',', ''),
                           'price': (prices[i] if i < len(prices) else '').replace(',', '')}
                          for i, pid in enumerate(ids) if str(pid).isdigit()]}
        try:
            inv = create_scrap_sale(data, request.user)
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
        else:
            messages.success(request, f'اتعملت فاتورة بيع التالف {inv.invoice_number}.')
            return redirect('invoicing:invoice_detail', invoice_id=inv.pk)
    customers = Partner.objects.filter(partner_type__in=['CUSTOMER', 'BOTH'], is_active=True,
                                       is_rep_shortage=False).order_by('name')
    return render(request, 'inventory/scrap_sale_form.html', {
        'title': 'بيع تالف / خردة', 'stores': stores, 'store': store, 'stock': _stock_of(store) if store else [],
        'customers': customers, 'treasuries': scoped_treasuries(request.user), 'form_key': new_form_key(request),
        'picked': _int(request.GET.get('product')), 'today': timezone.localdate()})
