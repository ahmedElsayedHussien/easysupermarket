"""
أوامر الشراء: اقتراح الكميات من النواقص، الإنشاء، والاستلام بفاتورة شراء.

Suggestion for a warehouse: active stock items at / under their reorder level
(product.min_stock_level, else SystemSetting.low_stock_threshold). Suggested quantity =
(max_stock_level, else 2 x reorder level) - stock - quantity still open on purchase orders.
Supplier = the item's primary supplier (primary_supplier_field); price = last purchase price.
All quantities are summed by the database (a few grouped queries).
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import BigIntegerField, DecimalField, F, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce, Greatest

from .models import Invoice, InvoiceLine, PurchaseOrder, PurchaseOrderLine

ZERO = Decimal('0')
QTY = DecimalField(max_digits=18, decimal_places=3)


def last_supplier(field='partner'):
    """The supplier a product (the outer row) was last bought from. ``field``: what to read of the invoice."""
    return Subquery(InvoiceLine.objects.filter(product=OuterRef('pk'), invoice__invoice_type=Invoice.PURCHASE,
                                               invoice__status=Invoice.POSTED)
                    .order_by('-invoice__date', '-id').values(f'invoice__{field}')[:1])


def primary_supplier_field(field=''):
    """«المورد الأساسي» of a product, as an expression over Product rows — THE rule, for every screen and report: the one
    chosen on its card, else the last one it was bought from. ``field``: a field of the supplier (default: his id)."""
    if field:
        return Coalesce(F(f'primary_supplier__{field}'), last_supplier(f'partner__{field}'))
    return Coalesce(F('primary_supplier_id'), last_supplier('partner_id'), output_field=BigIntegerField())


def primary_supplier(product):
    """The Partner of the rule above for one product, or None."""
    from apps.tenant.inventory.models import Product
    from apps.tenant.partners.models import Partner
    pk = Product.objects.filter(pk=product.pk).values_list(primary_supplier_field(), flat=True).first()
    return Partner.objects.filter(pk=pk).first() if pk else None


def reorder_suggestions(warehouse):
    from django.core.exceptions import ValidationError
    from apps.tenant.core.settings_helpers import setting
    if getattr(warehouse, 'is_damaged', False):
        raise ValidationError('مخزن التوالف مالوش اقتراحات شراء.')
    from apps.tenant.inventory.models import InventoryBatch, Product
    try:
        default_level = Decimal(str(setting('low_stock_threshold', 0) or 0))
    except Exception:
        default_level = ZERO
    stock = dict(InventoryBatch.objects.filter(warehouse=warehouse).values('product_id')
                 .annotate(q=Sum('quantity_remaining')).values_list('product_id', 'q'))
    on_order = dict(PurchaseOrderLine.objects.filter(order__warehouse=warehouse,
                                                     order__status__in=PurchaseOrder.OPEN_STATUSES)
                    .values('product_id').annotate(q=Sum(Greatest(F('quantity') - F('received_quantity'),
                                                                   Value(ZERO), output_field=QTY)))
                    .values_list('product_id', 'q'))
    products = (Product.objects.filter(is_active=True).exclude(product_type='SERVICE')
                .annotate(suggested_supplier_id=primary_supplier_field()).select_related('category'))
    from apps.tenant.partners.models import Partner
    rows = []
    for p in products:
        level = p.min_stock_level if p.min_stock_level and p.min_stock_level > 0 else default_level
        if level <= 0:
            continue
        have = stock.get(p.id) or ZERO
        if have > level:
            continue
        target = p.max_stock_level if p.max_stock_level and p.max_stock_level > level else level * 2
        need = target - have - (on_order.get(p.id) or ZERO)
        if need <= 0:
            continue
        rows.append({'product': p, 'stock': have, 'level': level, 'on_order': on_order.get(p.id) or ZERO,
                     'quantity': need.quantize(Decimal('1')) if need == need.to_integral() else need,
                     'price': p.last_purchase_price or ZERO, 'supplier_id': p.suggested_supplier_id})
    suppliers = Partner.objects.in_bulk({r['supplier_id'] for r in rows if r['supplier_id']})
    for r in rows:
        r['supplier'] = suppliers.get(r['supplier_id'])
    rows.sort(key=lambda r: ((r['supplier'].name if r['supplier'] else 'ي'), r['product'].name))
    return rows


def create_order(supplier, warehouse, lines, user=None, expected_date=None, notes=''):
    """lines = [(product, quantity, unit_price, product_uom or None)]."""
    lines = [(p, Decimal(q), Decimal(pr or 0), u) for p, q, pr, u in lines if p is not None and Decimal(q or 0) > 0]
    if not lines:
        raise ValidationError('أضف صنف واحد على الأقل بكمية.')
    if supplier is None:
        raise ValidationError('اختار المورد.')
    with transaction.atomic():
        order = PurchaseOrder.objects.create(supplier=supplier, warehouse=warehouse, branch=warehouse.branch,
                                             expected_date=expected_date, notes=(notes or '').strip(), created_by=user)
        PurchaseOrderLine.objects.bulk_create([PurchaseOrderLine(order=order, product=p, quantity=q, unit_price=pr, uom=u)
                                               for p, q, pr, u in lines])
    return order


def check_order_link(order, supplier, branch):
    """The order a purchase invoice is made from: the same supplier and branch, still open."""
    if order is None:
        raise ValidationError('أمر الشراء مش موجود.')
    if order.supplier_id != getattr(supplier, 'pk', None):
        raise ValidationError(f'أمر الشراء {order} لمورد تاني ({order.supplier}).')
    if order.branch_id != getattr(branch, 'pk', None):
        raise ValidationError(f'أمر الشراء {order} لفرع تاني ({order.branch}).')
    if order.status in (PurchaseOrder.CANCELLED, PurchaseOrder.RECEIVED):
        raise ValidationError(f'أمر الشراء {order} {order.get_status_display()} — مينفعش يتربط بفاتورة.')


def _base_qty(invoice_line):
    """An invoice line's quantity in the product's base unit (its stored conversion factor)."""
    return invoice_line.quantity * (invoice_line.conversion_factor or Decimal('1'))


def _in_line_unit(base_qty, order_line):
    factor = order_line.uom.conversion_factor if order_line.uom_id and order_line.uom else None
    return base_qty / (factor or Decimal('1'))


def _matching_line(lines, invoice_line):
    same_unit = [l for l in lines if l.product_id == invoice_line.product_id and l.uom_id == invoice_line.uom_id]
    any_unit = [l for l in lines if l.product_id == invoice_line.product_id]
    return (same_unit or any_unit or [None])[0]


def _refresh_status(order):
    all_lines = list(order.lines.all())
    if all_lines and all(l.received_quantity >= l.quantity for l in all_lines):
        order.status = PurchaseOrder.RECEIVED
    elif any(l.received_quantity > 0 for l in all_lines):
        order.status = PurchaseOrder.PARTIAL
    elif order.status in (PurchaseOrder.RECEIVED, PurchaseOrder.PARTIAL):
        order.status = PurchaseOrder.SENT                  # nothing received any more
    order.save(update_fields=['status'])


def receive_from_invoice(order, invoice, user=None):
    """A posted purchase invoice made from the order: add its quantities — converted from the invoice's unit to
    the order line's, through the base unit (5 cartons × 20 = 100 pieces) — and update the order status.
    Receiving more than what is left happens: a warning (returned) and an AuditLog row, never a refusal."""
    if order is None or invoice.invoice_type != Invoice.PURCHASE:
        return []
    warnings = []
    with transaction.atomic():
        order = PurchaseOrder.objects.select_for_update(of=('self',)).get(pk=order.pk)
        lines = list(order.lines.select_related('uom', 'product'))
        for il in invoice.lines.all():
            target = _matching_line(lines, il)
            if target is None:
                continue
            got = _in_line_unit(_base_qty(il), target)
            if got > target.remaining:
                warnings.append(f'استلمت من «{target.product.name}» {got.normalize():f} والباقي في أمر الشراء '
                                f'{target.remaining.normalize():f} بس — اتسجل كده.')
            target.received_quantity += got
            target.save(update_fields=['received_quantity'])
        invoice.purchase_order = order
        invoice.save(update_fields=['purchase_order'])
        _refresh_status(order)
        if warnings:
            from apps.tenant.core.audit import _write
            _write('UPDATE', order, changes={'استلام أكتر من الباقي': [invoice.invoice_number, ' / '.join(warnings)]},
                   user=user)
    return warnings


def unreceive_invoice(invoice):
    """A cancelled purchase invoice of an order: its quantities come off the order lines (same conversion) and the
    status is recomputed."""
    with transaction.atomic():
        order = PurchaseOrder.objects.select_for_update(of=('self',)).get(pk=invoice.purchase_order_id)
        lines = list(order.lines.select_related('uom'))
        for il in invoice.lines.all():
            target = _matching_line(lines, il)
            if target is None:
                continue
            target.received_quantity = max(target.received_quantity - _in_line_unit(_base_qty(il), target),
                                           Decimal('0'))
            target.save(update_fields=['received_quantity'])
        _refresh_status(order)


def invoice_prefill(order):
    """posted_data / posted_lines for the purchase invoice screen (remaining quantities)."""
    lines = [{'product_id': str(l.product_id), 'quantity': str(l.remaining), 'price': str(l.unit_price),
              'uom_id': str(l.uom_id or ''), 'expiry_date': ''} for l in order.lines.all() if l.remaining > 0]
    data = {'invoice_type': Invoice.PURCHASE, 'supplier_id': str(order.supplier_id),
            'warehouse_id': str(order.warehouse_id), 'branch_id': str(order.branch_id), 'payment_type': 'CREDIT'}
    return data, lines
