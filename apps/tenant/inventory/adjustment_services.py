"""
A stock increase (تسوية بالزيادة / رصيد افتتاحي): the goods enter at their cost and the entry is posted —
the stock-adjustment screen and the rep's day close (goods counted in his van above the books) share it.

    post_increase(adj, user)            the lines of a locked draft IN / OPENING adjustment → batches, entry, POSTED
    surplus_adjustment(...)             makes and posts an IN adjustment (the rep's day close)
    cancel_surplus(adj, user, reason)   undoes one: only while none of its goods was used

Call inside transaction.atomic() and stock_operation().
"""
from decimal import Decimal

from django.core.exceptions import ValidationError

from .models import InventoryBatch, StockAdjustment, StockAdjustmentLine, StockMovement

ZERO = Decimal('0')


class AdjustmentAbort(ValueError):
    """Raised inside the caller's atomic block so every partial write is rolled back."""


def reference_of(adj):
    return f'تسوية {adj.id}'


def with_values(adjustments):
    """The adjustments with what they moved at cost, from their own stock movements: ``value_in`` (a surplus, an
    opening balance) and ``value_out`` (a loss) — zero for a draft, and for a cancelled one (it moved nothing in the
    end)."""
    from django.db.models import Case, CharField, DecimalField, OuterRef, Subquery, Sum, Value, When
    from django.db.models.functions import Cast, Coalesce, Concat
    money_field = DecimalField(max_digits=20, decimal_places=4)

    def moved(types):
        rows = StockMovement.objects.filter(
            reference=Concat(Value('تسوية '), Cast(OuterRef('pk'), CharField())), movement_type__in=types,
            warehouse=OuterRef('warehouse')).order_by().values('reference').annotate(s=Sum('value')).values('s')
        return Case(When(status=StockAdjustment.POSTED, then=Coalesce(
            Subquery(rows, output_field=money_field), Value(ZERO), output_field=money_field)),
            default=Value(ZERO), output_field=money_field)
    return adjustments.annotate(value_in=moved(['ADJUSTMENT_IN', 'OPENING_BALANCE']),
                                value_out=moved(['ADJUSTMENT_OUT']))


def mark_reason(adj, line, ref, stocktake_code=None):
    """The line's reason on the stock movements it just made (a stock-take line: «زيادة جرد» / «عجز جرد» by the
    sign of its variance when it has none)."""
    from apps.tenant.core import reasons
    reason = line.reason_code
    if reason is None and stocktake_code:
        reason = reasons.system(stocktake_code)
        line.reason_code = reason
        line.save(update_fields=['reason_code'])
    if reason is not None:
        StockMovement.objects.filter(reference=ref, product=line.product, warehouse=adj.warehouse,
                                     reason__isnull=True).update(reason=reason)


def post_adjustment_journal(adj, user, reference, description, items):
    """items: list of (account, debit, credit, description) — posted through accounting.posting."""
    from apps.tenant.accounting.posting import post_entry
    try:
        return post_entry(date=adj.date, reference=reference, description=description, lines=items, user=user,
                          source=adj)
    except ValidationError as e:
        raise AdjustmentAbort(
            f'حدث خطأ محاسبي أثناء ترحيل القيد: {e.message if hasattr(e, "message") else str(e)}'
        )


def base_cost(adj, line, factor):
    """The cost of one base unit of the line: the one typed, else the product's average / last purchase price."""
    if line.unit_cost > ZERO and factor > ZERO:
        return line.unit_cost / factor
    cost = line.product.get_average_cost(adj.warehouse) or line.product.last_purchase_price or ZERO
    if cost <= ZERO:
        # goods at cost 0 would make every later sale of them look like pure profit
        raise AdjustmentAbort(f'الصنف "{line.product.name}" مالوش تكلفة (لا متوسط ولا آخر سعر شراء) — '
                              'اكتب تكلفة الوحدة في سطر التسوية.')
    return cost


def require_reasons(adj):
    """أسباب الحركات — the one gate: every line says why."""
    missing = [l.product.name for l in adj.lines.select_related('product') if l.reason_code_id is None]
    if missing:
        raise AdjustmentAbort('لازم سبب التسوية لكل صنف: ' + '، '.join(missing))


def post_increase(adj, user):
    """The batches and the entry (Dr 1140 / Cr 4999 gain, or 3999 for an opening balance) of an IN / OPENING
    adjustment, then POSTED. add_inventory_batch offsets any prior deficit batches."""
    from apps.tenant.services.fifo_engine import add_inventory_batch
    from apps.tenant.services.journal_service import _get_system_account
    require_reasons(adj)
    ref, total = reference_of(adj), ZERO
    opening = adj.adjustment_type == 'OPENING'
    for line in adj.lines.select_related('product', 'uom', 'reason_code').order_by('product_id', 'id'):
        factor = line.factor
        base_qty = line.quantity * factor
        if line.product.product_type == 'SERVICE':
            continue                                  # a service has no stock to add (nor its value)
        if base_qty <= ZERO:
            raise AdjustmentAbort(f'كمية الزيادة للصنف "{line.product.name}" لازم تكون أكبر من صفر.')
        cost = base_cost(adj, line, factor)
        add_inventory_batch(product=line.product, warehouse=adj.warehouse, quantity=base_qty, unit_cost=cost,
                            batch_number=ref, reference=ref,
                            movement_type='OPENING_BALANCE' if opening else 'ADJUSTMENT_IN',
                            update_last_purchase_price=False, notes=adj.reason)
        total += base_qty * cost
        mark_reason(adj, line, ref)
    if total > ZERO:
        desc = f'رصيد افتتاحي بضاعة تسوية {adj.id}' if opening else f'زيادة بضاعة تسوية {adj.id}'
        post_adjustment_journal(adj, user, f'ADJ-{adj.id}', f'تسوية مخزون رقم {adj.id}: {adj.reason}', [
            (_get_system_account('1140'), total, ZERO, desc),
            (_get_system_account('3999' if opening else '4999'), ZERO, total, desc)])
    adj.status = StockAdjustment.POSTED
    adj.save()
    return total


def surplus_adjustment(warehouse, rows, reason, user=None):
    """rows: [(product, base quantity, ReasonCode)]. An IN adjustment dated today, at the warehouse's average cost
    (else the company's, else the last purchase price), posted. The program's own: a rep's van is refused on the
    adjustment screen, its count goes through his day close."""
    adj = StockAdjustment.objects.create(adjustment_type='IN', warehouse=warehouse, reason=reason[:255], created_by=user)
    for product, qty, code in rows:
        here = InventoryBatch.objects.filter(product=product, warehouse=warehouse, quantity_remaining__gt=0).exists()
        cost = product.get_average_cost(warehouse if here else None) or ZERO
        if cost <= ZERO:
            raise AdjustmentAbort(f'"{product.name}" مالوش تكلفة (لا متوسط ولا آخر سعر شراء) — سجّلها في كارت الصنف الأول.')
        StockAdjustmentLine.objects.create(adjustment=adj, product=product, quantity=qty, unit_cost=cost,
                                           conversion_factor=Decimal('1'), reason_code=code)
    post_increase(adj, user)
    return adj


def cancel_surplus(adj, user=None, reason=''):
    """The goods leave from the very batches the adjustment made, and its entry is reversed. Refused once any of
    them was sold or moved (or covered an older deficit)."""
    from apps.tenant.services.journal_service import reverse_document_entries
    adj = StockAdjustment.objects.select_for_update(of=('self',)).select_related('warehouse').get(pk=adj.pk)
    if adj.adjustment_type != 'IN' or adj.status != StockAdjustment.POSTED:
        raise AdjustmentAbort(f'التسوية #{adj.pk} مش تسوية زيادة مرحّلة.')
    batches = list(InventoryBatch.objects.select_for_update(of=('self',)).select_related('product').filter(
        warehouse=adj.warehouse, batch_number=reference_of(adj),
        product_id__in=adj.lines.values('product_id')).order_by('id'))
    used = [b.product.name for b in batches if b.quantity_remaining != b.quantity_original]
    if used:
        raise AdjustmentAbort(f'مينفعش إلغاء تسوية الزيادة #{adj.pk}: اتباع أو اتنقل من بضاعتها — '
                              + '، '.join(dict.fromkeys(used)))
    for b in batches:
        qty = b.quantity_remaining
        b.quantity_remaining = ZERO
        b.save(update_fields=['quantity_remaining', 'updated_at'])
        StockMovement.objects.create(product=b.product, warehouse=adj.warehouse, batch=b, movement_type='CANCEL_OUT',
                                     quantity=qty, unit_cost=b.unit_cost, reference=f'إلغاء {reference_of(adj)}',
                                     notes=f'إلغاء تسوية الزيادة #{adj.pk}: {reason}'[:500])
    reverse_document_entries(adj, reason=f'إلغاء تسوية الزيادة #{adj.pk}: {reason}'[:200], user=user)
    adj.status = StockAdjustment.CANCELLED
    adj.save(update_fields=['status', 'updated_at'])
    return adj
