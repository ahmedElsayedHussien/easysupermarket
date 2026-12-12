"""The stock movements are the subsidiary ledger of the inventory account (1140): each one carries its value
(positive; in or out by its type, like the quantity), and their signed values up to any date = the account's
balance up to that date.

Goods movements are worth quantity × unit cost. Whatever the ledger moves on 1140 with no goods moving — a deficit
covered at another cost, a FIFO rounding, an opening-stock revaluation, a part's cost — is written as a COST
ADJUSTMENT movement (quantity 0, value only) by ONE mechanism: every operation that moves stock runs inside
``stock_operation()``, which collects its movements and the 1140 lines of the entries it posts, and on the way
out writes the difference as a cost adjustment on the operation's product and warehouse.

A cost adjustment never hides a mistake: each operation has a REASON that bounds its difference —
'rounding' (every operation, the default): at most 0.05 for the whole operation; 'revaluation' (an opening
balance's cost changed — allow_revaluation()): any amount. (A deficit covered at another cost writes its own
adjustment before the settlement, so it is no difference.) Beyond the bound — or with no product / warehouse to
put it on — the tests fail (STOCK_VALUE_STRICT: StockValueMismatch, with the operation's movements and 1140
lines); in production the adjustment is still written (the books stay equal), logged, and kept as a
StockValueAlert for the accountant to review."""
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal

from apps.tenant.core.money import unit

logger = logging.getLogger(__name__)

ZERO = Decimal('0')
INVENTORY_ACCOUNT = '1140'
ROUNDING, REVALUATION = 'rounding', 'revaluation'
TOLERANCE = {ROUNDING: Decimal('0.05'), REVALUATION: None}          # None: any difference


class StockValueMismatch(Exception):
    """An operation's 1140 lines and its movements differ beyond what its reason allows (tests only)."""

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


def stock_on_hand_value():
    """What the stock on hand is worth — the batches (negative ones included) AND the serial-numbered units in a
    warehouse (each at its own cost: a serial has no batch). The figure 1140 must equal."""
    from django.db.models import DecimalField, F, Sum
    from .models import InventoryBatch, SerialItem
    money = DecimalField(max_digits=24, decimal_places=8)
    batches = InventoryBatch.objects.exclude(quantity_remaining=ZERO).aggregate(
        v=Sum(F('quantity_remaining') * F('unit_cost'), output_field=money))['v'] or ZERO
    serials = SerialItem.objects.filter(warehouse__isnull=False, is_sold=False, is_returned=False).aggregate(
        v=Sum('actual_cost'))['v'] or ZERO
    return batches + serials


def inventory_accounts():
    """The inventory accounts: the one sales and purchases post to (1140 or what the admin mapped it to — ربط
    الحسابات) and its sub-accounts; and the default 1140 tree too when the mapping moved away from it (what it
    holds from before is still stock)."""
    from apps.tenant.accounting.models import Account
    from apps.tenant.services.journal_service import find_system_account
    ids = set()
    roots = [find_system_account(INVENTORY_ACCOUNT)]
    roots += list(Account.objects.filter(code=INVENTORY_ACCOUNT).exclude(pk__in=[r.pk for r in roots if r]))
    for root in roots:
        if root is not None:
            ids.update(root.get_descendants(include_self=True).values_list('pk', flat=True))
    return ids


def inventory_account_ids():
    """The inventory accounts' ids (inventory_accounts)."""
    return list(inventory_accounts())


def inventory_ledger_balance():
    """The posted balance (debit − credit) of the inventory accounts — what stock_on_hand_value() must equal."""
    from django.db.models import Sum
    from apps.tenant.accounting.models import JournalEntry, JournalItem
    sums = JournalItem.objects.filter(account_id__in=inventory_accounts(), entry__status=JournalEntry.POSTED) \
        .aggregate(d=Sum('debit'), c=Sum('credit'))
    from apps.tenant.core.money import unit
    return unit((sums['d'] or ZERO) - (sums['c'] or ZERO))


class _Operation:
    def __init__(self, product=None, warehouse=None, reference='', reason=ROUNDING):
        if reason not in TOLERANCE:
            raise ValueError(f'stock_operation: unknown reason {reason!r}')
        self.product, self.warehouse, self.reference, self.reason = product, warehouse, reference, reason
        self.movements = []                   # the movements written (ids are read back: a savepoint may undo some)
        self.seen = set()                     # their ids (a movement is counted once)
        self.entries = []                     # the entries posted


_OPERATION = ContextVar('stock_operation', default=None)


@contextmanager
def stock_operation(product=None, warehouse=None, reference='', reason=ROUNDING):
    """Run an operation that moves stock and / or posts on 1140; on success, write the difference between what
    its entries put on 1140 and its movements' values as a cost adjustment. Nested: joins the outer one (and
    its reason). ``product`` / ``warehouse``: where a difference goes when the operation moved no goods."""
    if _OPERATION.get() is not None:
        yield _OPERATION.get()
        return
    op = _Operation(product, warehouse, reference, reason)
    token = _OPERATION.set(op)
    try:
        yield op
        settle_stock_value(op)
    finally:
        _OPERATION.reset(token)


def allow_revaluation():
    """The running operation revalues stock (an existing opening balance's cost changed): any difference is its
    cost adjustment. Called at the very point the cost changes — nothing wider."""
    op = _OPERATION.get()
    if op is not None:
        op.reason = REVALUATION


def collect_movement(movement):
    op = _OPERATION.get()
    if op is not None and movement.pk not in op.seen:
        op.seen.add(movement.pk)
        op.movements.append(movement)


def collect_entry(entry):
    op = _OPERATION.get()
    if op is not None:
        op.entries.append(entry.pk)


def _strict():
    from django.conf import settings
    return bool(getattr(settings, 'STOCK_VALUE_STRICT', False) or getattr(settings, 'TESTING', False))


def _details(op, movements, items, ledger, gap):
    lines = [f'العملية: {op.reference or "-"} (السبب: {op.reason})',
             f'قيد 1140: {ledger} — قيمة الحركات: {ledger - gap} — الفرق: {gap}', 'الحركات:']
    lines += [f'  #{m.pk} {m.movement_type} صنف {m.product_id} مخزن {m.warehouse_id} كمية {m.quantity} '
              f'× {m.unit_cost} = {m.value} ({m.reference})' for m in movements] or ['  (مفيش)']
    lines.append('سطور 1140:')
    lines += [f'  قيد {i.entry.reference} ({i.entry.date}): مدين {i.debit} دائن {i.credit} — {i.description}'
              for i in items] or ['  (مفيش)']
    return '\n'.join(lines)


def settle_stock_value(op):
    """The cost adjustment for what the operation's entries moved on 1140 beyond its movements' values — within
    what its reason allows; beyond it (or with nowhere to put it): a failure in the tests, an alert in
    production."""
    from apps.tenant.accounting.models import JournalItem
    from .models import StockMovement
    if not op.movements and not op.entries:
        return None
    # read back what is still there (a row rolled back to its savepoint is not)
    kept = {m.pk for m in StockMovement.objects.filter(pk__in=[m.pk for m in op.movements]).only('pk')}
    movements = [m for m in op.movements if m.pk in kept]
    items = list(JournalItem.objects.filter(entry_id__in=op.entries, entry__status='POSTED',
                                            account_id__in=inventory_account_ids()).select_related('entry'))
    ledger = sum((i.debit - i.credit for i in items), ZERO)
    gap = unit(ledger - sum((signed_value(m) for m in movements), ZERO))
    if gap == ZERO:
        return None
    goods = [m for m in movements if m.movement_type not in COST_ADJ_TYPES]
    target = max(goods, key=lambda m: abs(m.value)) if goods else None
    product = target.product if target else op.product
    warehouse = target.warehouse if target else op.warehouse
    tolerance = TOLERANCE[op.reason]
    nowhere = product is None or warehouse is None
    wrong = nowhere or (tolerance is not None and abs(gap) > tolerance)
    details = _details(op, movements, items, ledger, gap) if wrong else ''
    if wrong:
        why = 'مفيش صنف أو مخزن يتحط عليه الفرق' if nowhere else f'الفرق أكبر من المسموح ({tolerance}) للسبب'
        logger.error('stock value: %s — %s\n%s', why, op.reference, details)
        if _strict():
            raise StockValueMismatch(f'{why}\n{details}')
    adjustment = None
    if not nowhere:
        adjustment = StockMovement.objects.create(
            product=product, warehouse=warehouse, batch=target.batch if target else None,
            movement_type=COST_ADJ_IN if gap > 0 else COST_ADJ_OUT, quantity=ZERO, unit_cost=ZERO, value=abs(gap),
            reference=(target.reference if target else op.reference)[:100],
            notes='تسوية تكلفة: اللي اتقيّد على حساب المخزون زيادة عن قيمة الحركات (عجز اتغطّى بسعر تاني، تقريب، '
                  'إعادة تقييم)')
    if wrong:
        from apps.tenant.accounting.models import StockValueAlert
        StockValueAlert.objects.create(
            date=adjustment.document_date if adjustment else _document_date(), reference=op.reference[:200],
            gap=gap, product=product, warehouse=warehouse, adjustment=adjustment, reason=op.reason,
            details=details)
    return adjustment


def _document_date():
    from .movement_date import current_document_date
    return current_document_date()
