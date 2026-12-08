"""The stock movements are the subsidiary ledger of the inventory account (1140): each one carries its value
(positive; in or out by its type, like the quantity), and their signed values up to any date = the account's
balance up to that date.

Goods movements are worth quantity × unit cost. Whatever the ledger moves on 1140 with no goods moving — a deficit
covered at another cost, a FIFO rounding, an opening-stock revaluation, a part's cost — is written as a COST
ADJUSTMENT movement (quantity 0, value only) by ONE mechanism: every operation that moves stock runs inside
``stock_operation()``, which collects its movements and the 1140 lines of the entries it posts, and on the way
out writes the difference as a cost adjustment on the operation's product and warehouse."""
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal

from apps.tenant.core.money import unit

logger = logging.getLogger(__name__)

ZERO = Decimal('0')
INVENTORY_ACCOUNT = '1140'

# the directions — every movement type is in exactly one (the guard test checks every choice)
IN_TYPES = ('IN', 'TRANSFER_IN', 'ADJUSTMENT_IN', 'OPENING_BALANCE', 'OPENING_ADJ_IN', 'RETURN_IN', 'CANCEL_IN')
OUT_TYPES = ('OUT', 'TRANSFER_OUT', 'ADJUSTMENT_OUT', 'OPENING_ADJ_OUT', 'RETURN_OUT', 'CANCEL_OUT')
COST_ADJ_IN, COST_ADJ_OUT = 'COST_ADJ_IN', 'COST_ADJ_OUT'
COST_ADJ_TYPES = (COST_ADJ_IN, COST_ADJ_OUT)
VALUE_IN_TYPES = IN_TYPES + (COST_ADJ_IN,)
VALUE_OUT_TYPES = OUT_TYPES + (COST_ADJ_OUT,)


def goods_value(quantity, unit_cost):
    return unit((quantity or ZERO) * (unit_cost or ZERO))


def signed_value(movement):
    return movement.value if movement.movement_type in VALUE_IN_TYPES else -movement.value


def inventory_account_ids():
    """1140 and its sub-accounts."""
    from apps.tenant.accounting.models import Account
    root = Account.objects.filter(code=INVENTORY_ACCOUNT).first()
    return list(root.get_descendants(include_self=True).values_list('pk', flat=True)) if root else []


class _Operation:
    def __init__(self, product=None, warehouse=None, reference=''):
        self.product, self.warehouse, self.reference = product, warehouse, reference
        self.movements = []                   # the movements written (ids are read back: a savepoint may undo some)
        self.seen = set()                     # their ids (a movement is counted once)
        self.entries = []                     # the entries posted


_OPERATION = ContextVar('stock_operation', default=None)


@contextmanager
def stock_operation(product=None, warehouse=None, reference=''):
    """Run an operation that moves stock and / or posts on 1140; on success, write the difference between what
    its entries put on 1140 and its movements' values as a cost adjustment. Nested: joins the outer one.
    ``product`` / ``warehouse``: where a difference goes when the operation moved no goods (a revaluation)."""
    if _OPERATION.get() is not None:
        yield _OPERATION.get()
        return
    op = _Operation(product, warehouse, reference)
    token = _OPERATION.set(op)
    try:
        yield op
        settle_stock_value(op)
    finally:
        _OPERATION.reset(token)


def collect_movement(movement):
    op = _OPERATION.get()
    if op is not None and movement.pk not in op.seen:
        op.seen.add(movement.pk)
        op.movements.append(movement)


def collect_entry(entry):
    op = _OPERATION.get()
    if op is not None:
        op.entries.append(entry.pk)


def settle_stock_value(op):
    """The cost adjustment for what the operation's entries moved on 1140 beyond its movements' values."""
    from django.db.models import Sum
    from apps.tenant.accounting.models import JournalItem
    from .models import StockMovement
    if not op.movements and not op.entries:
        return None
    # read back what is still there (a row rolled back to its savepoint is not)
    kept = {m.pk for m in StockMovement.objects.filter(pk__in=[m.pk for m in op.movements]).only('pk')}
    movements = [m for m in op.movements if m.pk in kept]
    agg = JournalItem.objects.filter(entry_id__in=op.entries, entry__status='POSTED',
                                     account_id__in=inventory_account_ids()).aggregate(d=Sum('debit'), c=Sum('credit'))
    ledger = (agg['d'] or ZERO) - (agg['c'] or ZERO)
    gap = unit(ledger - sum((signed_value(m) for m in movements), ZERO))
    if gap == ZERO:
        return None
    goods = [m for m in movements if m.movement_type not in COST_ADJ_TYPES]
    target = max(goods, key=lambda m: abs(m.value)) if goods else None
    product = target.product if target else op.product
    warehouse = target.warehouse if target else op.warehouse
    if product is None or warehouse is None:
        logger.error('stock value: %s on 1140 with no product / warehouse to put it on (%s)', gap, op.reference)
        return None
    return StockMovement.objects.create(
        product=product, warehouse=warehouse, batch=target.batch if target else None,
        movement_type=COST_ADJ_IN if gap > 0 else COST_ADJ_OUT, quantity=ZERO, unit_cost=ZERO, value=abs(gap),
        reference=(target.reference if target else op.reference)[:100],
        notes='تسوية تكلفة: اللي اتقيّد على حساب المخزون زيادة عن قيمة الحركات (عجز اتغطّى بسعر تاني، تقريب، '
              'إعادة تقييم)')
