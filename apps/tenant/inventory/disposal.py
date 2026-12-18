"""«محضر إعدام»: damaged goods destroyed — one of the four ways out of a damaged-goods warehouse (with a return to
the supplier, a return to the sound stock and a scrap sale).

    create_disposal(warehouse, rows, reason, user, committee, notes, date)
        the goods leave their batches FIFO (DISPOSAL_OUT) and Dr 5250 «مصاريف تالف وهالك» / Cr 1141 at their exact
        cost — one operation, checked like every other (stock_value)
    cancel_disposal(disposal, reason, user)
        the entry reversed and every unit back in the batch it left (DISPOSAL_CANCEL), at the cost it left at
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.tenant.core import reasons

ZERO = Decimal('0')
LOSS_CODE = '5250'


def _check_store(warehouse):
    if warehouse is None or not warehouse.is_damaged:
        raise ValidationError('محضر الإعدام من مخزن تالف بس.')
    if not warehouse.is_active:
        raise ValidationError(f'المخزن "{warehouse.name}" موقوف.')


def create_disposal(warehouse, rows, reason, user=None, committee='', notes='', date=None):
    """rows: [(product, base quantity)]. Returns the posted DamagedDisposal; ValidationError (nothing done) when a
    line can't leave."""
    from apps.tenant.accounting.posting import post_entry
    from apps.tenant.services.fifo_engine import consume_fifo_batches, lock_order
    from apps.tenant.services.journal_service import _get_system_account
    from .inventory_account import inventory_account_for
    from .models import DamagedDisposal, DamagedDisposalLine
    from .movement_date import stock_document_date
    from .stock_value import stock_operation
    _check_store(warehouse)
    reasons.check(reasons.STOCK_ADJ, reason, 'محضر إعدام')
    rows = [(p, Decimal(str(q))) for p, q in rows if q and Decimal(str(q)) > ZERO]
    if not rows:
        raise ValidationError('اختار صنف وكمية واحدة على الأقل.')
    for product, _ in rows:
        if product.product_type != 'PRODUCT':
            raise ValidationError(f'"{product.name}": الإعدام للأصناف المخزنية العادية بس.')
    rows = lock_order(rows, key=lambda r: r[0].pk)
    date = date or timezone.localdate()
    with transaction.atomic(), stock_document_date(date), stock_operation(warehouse=warehouse, reference='إعدام'):
        doc = DamagedDisposal.objects.create(date=date, warehouse=warehouse, reason=reason,
                                             committee=(committee or '').strip(), notes=(notes or '').strip(),
                                             created_by=user if getattr(user, 'pk', None) else None)
        total = ZERO
        for product, qty in rows:
            try:
                used = consume_fifo_batches(product=product, warehouse=warehouse, quantity_needed=qty,
                                            reference=doc.number, notes=f'محضر إعدام {doc.number}',
                                            movement_type='DISPOSAL_OUT', allow_negative=False)
            except ValueError as e:
                raise ValidationError(f'"{product.name}": {e}')
            cost = sum((Decimal(str(c['total_cost'])) for c in used), ZERO)
            DamagedDisposalLine.objects.create(disposal=doc, product=product, quantity=qty,
                                               unit_cost=(cost / qty) if qty else ZERO, total_cost=cost)
            total += cost
        doc.total_cost = total
        if total > ZERO:
            label = f'محضر إعدام {doc.number} — {warehouse.name}: {reason.name}'
            doc.entry = post_entry(date=date, reference=doc.number, description=label, user=user, source=doc,
                                   kind='DAMAGED', branch=warehouse.branch_id,
                                   lines=[(_get_system_account(LOSS_CODE), total, ZERO, label),
                                          (inventory_account_for(warehouse), ZERO, total, label)])
        doc.save(update_fields=['total_cost', 'entry'])
    return doc


def cancel_disposal(disposal, reason, user=None):
    """Reverse a posted disposal: its entry, and its goods back to the batches they left."""
    from apps.tenant.services.journal_service import reverse_document_entries
    from .models import DamagedDisposal, InventoryBatch, StockMovement
    from .stock_value import stock_operation
    reasons.check(reasons.CANCEL, reason, 'إلغاء محضر إعدام')
    with transaction.atomic():
        doc = DamagedDisposal.objects.select_for_update(of=('self',)).select_related('warehouse').get(pk=disposal.pk)
        if doc.status != DamagedDisposal.POSTED:
            raise ValidationError(f'المحضر {doc.number} ملغي قبل كده.')
        with stock_operation(warehouse=doc.warehouse, reference=f'إلغاء {doc.number}'):
            for m in (StockMovement.objects.select_for_update(of=('self',))
                      .filter(reference=doc.number, movement_type='DISPOSAL_OUT', warehouse=doc.warehouse)
                      .select_related('batch', 'product').order_by('id')):
                batch = InventoryBatch.objects.select_for_update(of=('self',)).filter(pk=m.batch_id).first()
                if batch is not None and batch.unit_cost == m.unit_cost:
                    batch.quantity_remaining += m.quantity
                    batch.save(update_fields=['quantity_remaining', 'updated_at'])
                else:                       # its cost changed since (or it is gone): a batch at the cost it left at
                    batch = InventoryBatch.objects.create(
                        product=m.product, warehouse=doc.warehouse, quantity_original=m.quantity,
                        quantity_remaining=m.quantity, unit_cost=m.unit_cost,
                        expiry_date=m.batch.expiry_date if m.batch_id else None,
                        batch_number=f'إلغاء {doc.number}')
                StockMovement.objects.create(product=m.product, warehouse=doc.warehouse, batch=batch,
                                             movement_type='DISPOSAL_CANCEL', quantity=m.quantity,
                                             unit_cost=m.unit_cost, reference=f'إلغاء {doc.number}',
                                             notes=f'إلغاء محضر الإعدام {doc.number}: {reason.name}'[:500])
            rev = reverse_document_entries(doc, reason=f'إلغاء محضر الإعدام {doc.number}: {reason.name}'[:200],
                                           user=user)
        doc.status = DamagedDisposal.CANCELLED
        doc.cancel_reason = reason
        doc.cancel_entry = rev[0] if rev else None
        doc.cancelled_by = user if getattr(user, 'pk', None) else None
        doc.cancelled_at = timezone.now()
        doc.save(update_fields=['status', 'cancel_reason', 'cancel_entry', 'cancelled_by', 'cancelled_at'])
    return doc
