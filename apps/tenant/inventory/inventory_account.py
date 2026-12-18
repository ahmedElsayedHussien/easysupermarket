"""THE rule of the inventory accounts: which account a warehouse's stock is on.

    a damaged-goods warehouse (Warehouse.is_damaged: the branch's «توالف», each rep's «توالف العربية»)
        -> 1141 «بضاعة تالفة تحت التصرف»
    every other warehouse
        -> 1140 «المخزون»

Every entry that touches stock takes its account from inventory_account_for() — never a written '1140' / '1141'
(inventory.tests.test_damaged_goods: the guard). Each account is matched with its own warehouses' batches
(stock_value: stock_on_hand_value(damaged=…) against inventory_ledger_balance(damaged=…)).
"""
from decimal import Decimal

SOUND_CODE = '1140'
DAMAGED_CODE = '1141'
ZERO = Decimal('0')


def is_damaged_store(warehouse):
    """A damaged-goods warehouse (an id or a Warehouse; None = no)."""
    if warehouse is None:
        return False
    if isinstance(warehouse, int):
        from .models import Warehouse
        return Warehouse.objects.filter(pk=warehouse, is_damaged=True).exists()
    return bool(getattr(warehouse, 'is_damaged', False))


def code_for(warehouse):
    return DAMAGED_CODE if is_damaged_store(warehouse) else SOUND_CODE


def sound_account():
    from apps.tenant.services.journal_service import _get_system_account
    return _get_system_account(SOUND_CODE)


def damaged_account():
    """1141 «بضاعة تالفة تحت التصرف» — by its mapping (accounting.promotions_account: the code may be taken)."""
    from apps.tenant.accounting.promotions_account import damaged_stock_account
    return damaged_stock_account()


def inventory_account_for(warehouse):
    """The account the stock of ``warehouse`` is on (see the module)."""
    return damaged_account() if is_damaged_store(warehouse) else sound_account()


def split_by_store(rows):
    """[(warehouse, amount)] -> [(account, amount)]: the amounts summed per inventory account, zero ones dropped,
    the sound account first."""
    sums = {}
    for warehouse, amount in rows:
        code = code_for(warehouse)
        sums[code] = sums.get(code, ZERO) + (amount or ZERO)
    out = []
    for code in (SOUND_CODE, DAMAGED_CODE):
        if sums.get(code):
            out.append((sound_account() if code == SOUND_CODE else damaged_account(), sums[code]))
    return out


RECLASS_REFERENCE = 'DMG-RECLASS'


def reclassify_damaged_stock(user=None):
    """«إعادة تصنيف التالف» — ONCE: the damaged warehouses' stock from before 1141 existed (bought / moved on 1140)
    moves to 1141 in one entry dated today: Dr 1141 / Cr 1140 at those batches' value. Runs after every migrate
    (accounting.apps) and does nothing once done — or once anything was ever posted on 1141 (then there is no old
    stock to move: the operations have kept each account with its own warehouses since). Returns the entry or None."""
    from apps.tenant.accounting.models import JournalEntry, JournalItem
    from apps.tenant.accounting.posting import post_entry
    from .stock_value import inventory_account_ids, stock_on_hand_value
    if JournalEntry.objects.filter(reference__startswith=RECLASS_REFERENCE).exists():
        return None
    if JournalItem.objects.filter(account_id__in=inventory_account_ids(True)).exists():
        return None
    value = stock_on_hand_value(True)
    if value <= ZERO:
        return None
    label = 'إعادة تصنيف التالف: بضاعة مخازن التالف من حساب المخزون لـ«بضاعة تالفة تحت التصرف»'
    return post_entry(reference=RECLASS_REFERENCE, description=label, user=user, kind='DAMAGED',
                      lines=[(damaged_account(), value, ZERO, label), (sound_account(), ZERO, value, label)])
