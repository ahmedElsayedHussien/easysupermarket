"""
إقفال الفترات (الشهور): the books are closed up to a date (SystemSetting.accounting_lock_date) — every
posting dated on/before it is refused by JournalEntry.post(). Closing / re-opening goes through here
only (not through the settings form), with checks and a history (PeriodClose):

  close_until(date)  refused if a DRAFT entry is still in the period, if the period's posted entries
                     don't balance, or if the date isn't after the current lock date.
  reopen_to(date)    a reason is required, and never inside a closed fiscal year (re-open the year from
                     «إقفال السنة»). Needs the reopen permission (admins).
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum

ZERO = Decimal('0')


def current_lock():
    from apps.tenant.core.settings_helpers import accounting_lock_date
    return accounting_lock_date()


def _set_lock(date):
    from apps.tenant.core.models import SystemSetting
    s = SystemSetting.get_settings()
    s.accounting_lock_date = date
    s.save(update_fields=['accounting_lock_date'])


def _in_period(qs, field, start_after, until):
    """``qs`` narrowed to ``field`` (a date, or a datetime read as its local date) in (start_after, until]."""
    rng = {f'{field}__lte': until}
    if start_after:
        rng[f'{field}__gt'] = start_after
    return qs.filter(**rng)


def _listed(qs, number_field, label, fix):
    """'فيه N <label> في الفترة (أول 5: …) — <fix>.' or None."""
    count = qs.count()
    if not count:
        return None
    numbers = [str(n or '—') for n in qs.order_by('pk').values_list(number_field, flat=True)[:5]]
    return f'فيه {count} {label} في الفترة (أول {len(numbers)}: {"، ".join(numbers)}) — {fix}.'


def inventory_gap():
    """(stock value of the batches, ledger 1140 incl. sub-accounts, difference) — the reconciliation the tests run.
    Stock movements are stamped with the time they were entered, not the document's date, so a value «as of» an old
    day can't be rebuilt exactly; the check is the current one, made at closing."""
    from django.db.models import DecimalField, F
    from apps.tenant.inventory.models import InventoryBatch
    from .account_mapping import mapped_account
    from .models import Account
    stock = InventoryBatch.objects.exclude(quantity_remaining=0).aggregate(
        v=Sum(F('quantity_remaining') * F('unit_cost'), output_field=DecimalField(max_digits=22, decimal_places=4)))['v'] or ZERO
    acc = mapped_account('1140') or Account.objects.filter(code='1140').first()
    ledger = acc.current_balance if acc else ZERO
    return stock, ledger, stock - ledger


def pre_close_checks(start_after, until):
    """What stops closing (start_after, until] — for close_until and close_year alike: draft entries, draft documents
    dated in it (invoices, vouchers, transfers, expenses, e-services, payments), inter-branch transfers sent in it and
    still in transit, POS shifts opened in it and still open, van loading / unloading orders of it approved but not
    issued / received. Returns (blocking messages, inventory message or None) — the stock / ledger gap is the only
    one a user may close through, saying so explicitly."""
    from apps.tenant.invoicing.models import Invoice, LoadingOrder, POSSession, UnloadingOrder
    from apps.tenant.partners.models import Payment
    from .models import EServiceTransaction, Expense, InternalTransfer, JournalEntry, Voucher
    fix = 'رحّلها أو الغيها قبل الإقفال'
    checks = [
        (_in_period(JournalEntry.objects.filter(status=JournalEntry.DRAFT), 'date', start_after, until),
         'reference', 'قيد مسودة', fix),
        (_in_period(Invoice.objects.filter(status=Invoice.DRAFT), 'date', start_after, until),
         'invoice_number', 'فاتورة مسودة (بيع / شراء / مرتجع)', fix),
        (_in_period(Voucher.objects.filter(status=Voucher.DRAFT), 'date', start_after, until),
         'voucher_number', 'سند مسودة', fix),
        (_in_period(InternalTransfer.objects.filter(status=InternalTransfer.DRAFT), 'date', start_after, until),
         'transfer_number', 'تحويل داخلي مسودة', fix),
        (_in_period(Expense.objects.filter(status=Expense.DRAFT), 'date', start_after, until),
         'expense_number', 'مصروف مسودة', fix),
        (_in_period(EServiceTransaction.objects.filter(status=EServiceTransaction.DRAFT), 'date', start_after, until),
         'transaction_number', 'عملية خدمات إلكترونية مسودة', fix),
        (_in_period(Payment.objects.filter(status=Payment.DRAFT), 'date', start_after, until),
         'reference', 'دفعة شريك مسودة', fix),
        (_in_period(InternalTransfer.objects.filter(status=InternalTransfer.IN_TRANSIT), 'sent_at__date',
                    start_after, until),
         'transfer_number', 'تحويل بين فروع لسه بالطريق', 'الفرع التاني يستلمه أو يرفضه قبل الإقفال'),
        (_in_period(POSSession.objects.filter(status=POSSession.OPEN), 'start_time__date', start_after, until),
         'pk', 'وردية نقطة بيع مفتوحة', 'قفّلها قبل الإقفال'),
        (_in_period(LoadingOrder.objects.filter(status=LoadingOrder.APPROVED), 'date', start_after, until),
         'number', 'طلب تحميل معتمد ومااتصرفش', 'اصرفه أو الغيه قبل الإقفال'),
        (_in_period(UnloadingOrder.objects.filter(status=UnloadingOrder.PENDING), 'date', start_after, until),
         'number', 'طلب تفريغ مااتستلمش', 'استلمه أو الغيه قبل الإقفال'),
    ]
    blocking = [m for m in (_listed(*c) for c in checks) if m]
    stock, ledger, gap = inventory_gap()
    inventory = None
    if abs(gap) >= Decimal('0.01'):
        inventory = (f'قيمة المخزون ({stock:,.2f}) مش مطابقة لحساب المخزون في الأستاذ ({ledger:,.2f}) — '
                     f'الفرق {gap:,.2f}.')
    return blocking, inventory


def period_check(start_after, until):
    """(drafts in the period, posted debit, posted credit) for entries dated in (start_after, until]."""
    from .models import JournalEntry, JournalItem
    rng = {'date__lte': until}
    if start_after:
        rng['date__gt'] = start_after
    drafts = JournalEntry.objects.filter(status=JournalEntry.DRAFT, **rng).count()
    sums = JournalItem.objects.filter(entry__status=JournalEntry.POSTED,
                                      **{f'entry__{k}': v for k, v in rng.items()}).aggregate(
        d=Sum('debit'), c=Sum('credit'))
    return drafts, sums['d'] or ZERO, sums['c'] or ZERO


def checked_note(start_after, until, note='', accept_inventory_gap=False):
    """Run pre_close_checks: a blocking finding refuses; the inventory gap refuses unless accepted — then it is
    added to the note. Returns the note to keep."""
    blocking, inventory = pre_close_checks(start_after, until)
    if blocking:
        raise ValidationError(blocking)
    note = (note or '').strip()
    if inventory:
        if not accept_inventory_gap:
            raise ValidationError(f'{inventory} راجعه، أو اقفل بتأكيد صريح «اقفل رغم الفرق».')
        note = f'{note} [اتقفل رغم فرق المخزون: {inventory}]'.strip()
    return note


@transaction.atomic
def close_until(until, user=None, note='', accept_inventory_gap=False):
    from django.utils import timezone
    from apps.tenant.core.models import SystemSetting
    from .models import PeriodClose
    SystemSetting.objects.select_for_update().filter(pk=1).first()          # one close at a time
    if until >= timezone.localdate():
        raise ValidationError('الإقفال لتاريخ عدّى بس — مينفعش تقفل النهارده أو بعده.')
    lock = current_lock()
    if lock and until <= lock:
        raise ValidationError(f'الدفاتر مقفولة أصلاً لحد {lock:%d/%m/%Y} — اختار تاريخ بعده.')
    note = checked_note(lock, until, note, accept_inventory_gap)
    drafts, debit, credit = period_check(lock, until)
    if abs(debit - credit) >= Decimal('0.0001'):
        raise ValidationError(f'قيود الفترة مش متوازنة (مدين {debit:.2f} / دائن {credit:.2f}) — راجعها قبل الإقفال.')
    _set_lock(until)
    return PeriodClose.objects.create(action=PeriodClose.CLOSE, lock_date=until, previous_lock_date=lock,
                                      user=user, note=note[:255])


@transaction.atomic
def reopen_to(new_lock, user=None, reason=''):
    """Move the lock date back (None = no lock at all)."""
    from apps.tenant.core.models import SystemSetting
    from .models import FiscalYearClose, PeriodClose
    reason = (reason or '').strip()
    if len(reason) < 3:
        raise ValidationError('اكتب سبب إعادة فتح الفترة.')
    SystemSetting.objects.select_for_update().filter(pk=1).first()
    lock = current_lock()
    if not lock:
        raise ValidationError('مفيش فترة مقفولة.')
    if new_lock and new_lock >= lock:
        raise ValidationError('تاريخ إعادة الفتح لازم يكون قبل تاريخ القفل الحالي.')
    # re-opening must not unlock any day of a closed fiscal year
    import datetime
    blocking = sorted(c.year for c in FiscalYearClose.objects.only('year')
                      if new_lock is None or new_lock < datetime.date(c.year, 12, 31))
    if blocking:
        raise ValidationError(f'سنة {blocking[-1]} مقفولة — افتحها الأول من «إقفال السنة المالية».')
    _set_lock(new_lock)
    return PeriodClose.objects.create(action=PeriodClose.REOPEN, lock_date=new_lock, previous_lock_date=lock,
                                      user=user, note=reason[:255])
