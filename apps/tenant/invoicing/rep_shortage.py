"""
فاتورة عجز المندوب.

The warehouse counts the rep's van (or his «توالف العربية») and something is missing: the accountant sells the
missing goods to the «عجز مبيعات» cash customer, from that store, at the normal sale price (never below cost).
It is an ordinary SALE confirmed through confirm_invoice: the goods leave at their FIFO cost (COGS), the money
lands in the rep's cash box and stays his to hand over — or is charged to him on the existing hand-over screen
(Dr 1135, a loan deducted from his salary). One invoice per store. A count shortage of an unloading
(UnloadingOrderLine.shortage_qty) can be settled by it: once linked it is no longer shown.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.tenant.core.money import money, unit

ZERO = Decimal('0')
VAN, DAMAGED = 'VAN', 'DAMAGED'
SOURCES = {VAN: 'العربية', DAMAGED: 'توالف العربية'}


def source_warehouse(rep, source):
    warehouse = rep.van_damaged_warehouse if source == DAMAGED else rep.van_warehouse if source == VAN else None
    if warehouse is None:
        raise ValidationError('اختار المخزن: العربية أو توالف العربية.')
    return warehouse


def open_shortages(rep, product_ids=None):
    """Count shortages of the rep's received unloadings not settled by a shortage invoice yet."""
    from .models import UnloadingOrder, UnloadingOrderLine
    qs = UnloadingOrderLine.objects.filter(order__rep=rep, order__status=UnloadingOrder.RECEIVED, shortage_qty__gt=0,
                                           shortage_invoice__isnull=True).select_related('order', 'product')
    if product_ids is not None:
        qs = qs.filter(product_id__in=list(product_ids))
    return qs.order_by('order__received_at', 'id')


def stock_rows(rep, source):
    """[{product, qty, price, cost}] of the chosen store, priced by the pricing engine (normal sale price)."""
    from apps.tenant.inventory.models import Product
    from apps.tenant.partners.models import rep_shortage_partner
    from .van_services import van_stock
    from .views import _pos_unit_price
    warehouse = source_warehouse(rep, source)
    stock = van_stock(warehouse)
    partner = rep_shortage_partner()
    rows = []
    for p in Product.objects.filter(pk__in=list(stock)).order_by('name'):
        price, _min = _pos_unit_price(p, None, partner, warehouse.branch, Decimal('1'))
        rows.append({'product': p, 'qty': stock[p.id], 'price': money(price),
                     'cost': unit(p.get_average_cost(warehouse) or ZERO)})
    return rows


def create_shortage_invoice(rep, source, rows, user=None, unloading_line_ids=()):
    """rows: [{'product_id', 'qty', 'price' (optional: the normal sale price)}]. Returns the confirmed invoice."""
    from apps.tenant.inventory.models import Product
    from apps.tenant.partners.models import rep_shortage_partner
    from apps.tenant.services.invoice_service import confirm_invoice
    from .models import Invoice, InvoiceLine, SalesRep, UnloadingOrderLine
    from .van_services import _dec, rep_name, van_stock
    from .views import _pos_unit_price
    warehouse = source_warehouse(rep, source)
    if not rep.treasury_id:
        raise ValidationError('المندوب مالوش خزنة.')
    partner = rep_shortage_partner()
    ids = [int(r['product_id']) for r in rows if str(r.get('product_id') or '').isdigit()]
    products = Product.objects.in_bulk(ids)
    with transaction.atomic():
        SalesRep.objects.select_for_update().filter(pk=rep.pk).first()
        stock = van_stock(warehouse, ids)
        lines = []
        for r in rows:
            product = products.get(int(r['product_id'])) if str(r.get('product_id') or '').isdigit() else None
            if product is None:
                continue
            qty = _dec(r.get('qty'), product.name)
            if qty <= 0:
                continue
            if qty > (stock.get(product.id) or ZERO):
                raise ValidationError(f'"{product.name}": الكمية ({qty.normalize():f}) أكبر من رصيد '
                                      f'{warehouse.name} ({(stock.get(product.id) or ZERO).normalize():f}).')
            normal, _min = _pos_unit_price(product, None, partner, warehouse.branch, qty)
            price = money(_dec(r.get('price'), product.name)) if r.get('price') not in (None, '') else money(normal)
            cost = unit(product.get_average_cost(warehouse) or ZERO)
            if price < cost:
                raise ValidationError(f'"{product.name}": السعر ({price:.2f}) أقل من التكلفة ({cost:.2f}).')
            lines.append((product, qty, price))
        if not lines:
            raise ValidationError('اكتب كمية لصنف واحد على الأقل.')
        label = ('فاتورة عجز توالف عربية' if source == DAMAGED else 'فاتورة عجز عربية') + f' {rep_name(rep)}'
        invoice = Invoice.objects.create(
            source=Invoice.SOURCE_REP_SHORTAGE,               # never a bonus
            invoice_type=Invoice.SALE, payment_type=Invoice.CASH, partner=partner, sales_rep=rep,
            branch=warehouse.branch, warehouse=warehouse, treasury=rep.treasury, status=Invoice.DRAFT,
            date=timezone.localdate(),
            cashier=user, notes=label, rounding_amount=ZERO)
        for product, qty, price in lines:
            InvoiceLine.objects.create(invoice=invoice, product=product, quantity=qty, unit_price=price,
                                       tax_rate=ZERO, wht_rate=ZERO)
        from .line_taxes import apply_invoice_taxes
        apply_invoice_taxes(invoice)                     # the shortage customer is never taxable: none
        invoice.paid_cash = invoice.total_amount
        invoice.save(update_fields=['paid_cash', 'updated_at'])
        invoice = confirm_invoice(invoice.id)
        if unloading_line_ids:
            settle_shortages(invoice, unloading_line_ids)
    return invoice


def settle_shortages(invoice, unloading_line_ids):
    """Link unloading count shortages to this shortage invoice (same rep, a product the invoice sold)."""
    from .models import UnloadingOrderLine
    sold = set(invoice.lines.values_list('product_id', flat=True))
    lines = list(open_shortages(invoice.sales_rep).filter(pk__in=list(unloading_line_ids)).select_for_update(
        of=('self',)))
    if len(lines) != len(set(unloading_line_ids)):
        raise ValidationError('فرق تفريغ مش موجود أو اتحسم قبل كده أو مش للمندوب ده.')
    wrong = [l.product.name for l in lines if l.product_id not in sold]
    if wrong:
        raise ValidationError('فرق التفريغ لأصناف مش في الفاتورة: ' + '، '.join(wrong))
    UnloadingOrderLine.objects.filter(pk__in=[l.pk for l in lines]).update(shortage_invoice=invoice)
    return lines


def report(date_from, date_to, reps=None):
    """Shortage invoices per rep in [date_from, date_to], van and damaged store apart — ONE grouped query.
    [{rep, van_n, van_total, damaged_n, damaged_total, n, total}] ordered by the total, largest first."""
    from django.db.models import Count, DecimalField, F, Q, Sum, Value
    from django.db.models.functions import Coalesce
    from .models import Invoice, SalesRep
    money_field = DecimalField(max_digits=18, decimal_places=2)
    qs = Invoice.objects.filter(status=Invoice.POSTED, invoice_type=Invoice.SALE, partner__is_rep_shortage=True,
                                sales_rep__isnull=False, date__gte=date_from, date__lte=date_to)
    if reps is not None:
        qs = qs.filter(sales_rep__in=reps)
    damaged = Q(warehouse_id=F('sales_rep__van_damaged_warehouse_id'))
    rows = list(qs.order_by().values('sales_rep').annotate(
        damaged_n=Count('id', filter=damaged),
        damaged_total=Coalesce(Sum('total_amount', filter=damaged), Value(ZERO), output_field=money_field),
        n=Count('id'),
        total=Coalesce(Sum('total_amount'), Value(ZERO), output_field=money_field)))
    by_id = SalesRep.objects.select_related('employee__user').in_bulk([r['sales_rep'] for r in rows])
    out = []
    for r in rows:
        out.append({'rep': by_id.get(r['sales_rep']), 'n': r['n'], 'total': r['total'],
                    'damaged_n': r['damaged_n'], 'damaged_total': r['damaged_total'],
                    'van_n': r['n'] - r['damaged_n'], 'van_total': r['total'] - r['damaged_total']})
    return sorted(out, key=lambda x: -x['total'])


def before_cancel(invoice):
    """A shortage invoice is not cancelled once the rep handed cash over after it was posted (its money may be
    gone — handed over or charged to him), whatever his box holds now."""
    if not (invoice.partner_id and invoice.partner.is_rep_shortage and invoice.sales_rep_id):
        return
    from apps.tenant.accounting.models import Treasury
    from .van_services import cash_left_since
    rep = invoice.sales_rep
    Treasury.objects.select_for_update().filter(pk=rep.treasury_id).first()       # no hand-over meanwhile
    if cash_left_since(rep, invoice):
        raise ValueError(f'مينفعش إلغاء فاتورة العجز {invoice.invoice_number}: فلوسها مش في خزنة المندوب — '
                         'اتعمل توريد بعدها (اتورّدت أو اتحمّلت عليه).')


def after_cancel(invoice):
    from .models import UnloadingOrderLine
    UnloadingOrderLine.objects.filter(shortage_invoice=invoice).update(shortage_invoice=None)
