"""مراجعة المحاسبة 4/5 — إقفال الفترة والسنة: فحوصات قبل الإقفال، إعادة فتح السنة، تاريخ القفل، ودقة قيد الإقفال."""
import datetime
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from apps.tenant.accounting import fiscal_year as fy
from apps.tenant.accounting import periods
from apps.tenant.accounting.models import (Account, FiscalYearClose, InternalTransfer, JournalEntry, JournalItem,
                                           PeriodClose, Voucher)
from apps.tenant.core.tests.factories import (account, build_world, make_branch, make_invoice, make_treasury,
                                              make_user, make_warehouse, stock_in)

TODAY = timezone.localdate()
LAST_YEAR = TODAY.year - 1
IN_PERIOD = datetime.date(LAST_YEAR, 3, 15)
PERIOD_END = datetime.date(LAST_YEAR, 3, 31)


def entry(lines, date=IN_PERIOD, status=JournalEntry.POSTED):
    e = JournalEntry.objects.create(date=date, description='تجربة', status=JournalEntry.DRAFT)
    for acc, debit, credit in lines:
        JournalItem.objects.create(entry=e, account=acc, debit=D(debit), credit=D(credit))
    if status == JournalEntry.POSTED:
        e.post()
    return e


class PreCloseChecksTests(TestCase):
    """1) every kind of open business in the period stops the close, naming the first documents."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def refused(self, *needles):
        with self.assertRaises(ValidationError) as ctx:
            periods.close_until(PERIOD_END, self.w.admin)
        text = ' '.join(ctx.exception.messages)
        for n in needles:
            self.assertIn(n, text)
        self.assertFalse(PeriodClose.objects.filter(action=PeriodClose.CLOSE).exists())
        return text

    def test_a_draft_entry_and_a_draft_invoice_with_their_numbers(self):
        e = entry([(account('1195'), '5', '0'), (account('3100'), '0', '5')], status=JournalEntry.DRAFT)
        inv = make_invoice(self.w, lines=[(self.w.product, 1, 10)], confirm=False, date=IN_PERIOD)
        self.refused('قيد مسودة', e.reference, 'فاتورة مسودة', inv.invoice_number)

    def test_a_draft_voucher_and_a_draft_transfer(self):
        v = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D('10'), account=account('3100'),
                                   treasury=self.w.treasury, date=IN_PERIOD)
        t = InternalTransfer.objects.create(amount=D('10'), date=IN_PERIOD, from_account_type=InternalTransfer.TREASURY,
                                            from_treasury=self.w.treasury, to_account_type=InternalTransfer.TREASURY,
                                            to_treasury=make_treasury(self.w.branch))
        self.refused('سند مسودة', v.voucher_number, 'تحويل داخلي مسودة', t.transfer_number)

    def test_a_transfer_still_in_transit(self):
        t = InternalTransfer.objects.create(amount=D('10'), date=IN_PERIOD, from_account_type=InternalTransfer.TREASURY,
                                            from_treasury=self.w.treasury, to_account_type=InternalTransfer.TREASURY,
                                            to_treasury=make_treasury(make_branch()))
        InternalTransfer.objects.filter(pk=t.pk).update(
            status=InternalTransfer.IN_TRANSIT,
            sent_at=timezone.make_aware(datetime.datetime(LAST_YEAR, 3, 20, 10)))
        self.refused('بالطريق', t.transfer_number)

    def test_an_open_pos_shift(self):
        from apps.tenant.invoicing.models import POSSession
        s = POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.admin)
        POSSession.objects.filter(pk=s.pk).update(start_time=timezone.make_aware(datetime.datetime(LAST_YEAR, 3, 2, 9)))
        self.refused('وردية نقطة بيع مفتوحة')

    def test_van_orders_approved_or_waiting(self):
        from apps.tenant.invoicing.models import LoadingOrder, SalesRep, UnloadingOrder
        rep = SalesRep.objects.create(employee=make_user(role='SALES_REP', branch=self.w.branch).employee_profile)
        van = make_warehouse(self.w.branch)
        lo = LoadingOrder.objects.create(rep=rep, from_warehouse=self.w.warehouse, to_warehouse=van,
                                         status=LoadingOrder.APPROVED, date=IN_PERIOD)
        uo = UnloadingOrder.objects.create(rep=rep, from_warehouse=van, to_warehouse=self.w.warehouse, date=IN_PERIOD)
        self.refused('طلب تحميل', lo.number, 'طلب تفريغ', uo.number)

    def test_the_inventory_gap_closes_only_when_confirmed_and_is_noted(self):
        stock_in(self.w.product, self.w.warehouse, 3, D('7'))              # stock with no ledger entry: a gap
        self.refused('قيمة المخزون', 'اقفل رغم الفرق')
        close = periods.close_until(PERIOD_END, self.w.admin, 'مارس', accept_inventory_gap=True)
        self.assertIn('اتقفل رغم فرق المخزون', close.note)
        self.assertIn('مارس', close.note)

    def test_only_the_first_five_numbers_are_listed(self):
        for _ in range(7):
            entry([(account('1195'), '1', '0'), (account('3100'), '0', '1')], status=JournalEntry.DRAFT)
        text = self.refused('فيه 7 قيد مسودة', 'أول 5')
        self.assertEqual(text.count('JE-MANUAL'), 5)

    def test_a_clean_period_closes(self):
        entry([(account('1195'), '5', '0'), (account('3100'), '0', '5')])
        self.assertEqual(periods.close_until(PERIOD_END, self.w.admin).lock_date, PERIOD_END)


class LockDateAndReopenTests(TestCase):
    """2) re-opening a year never past later closed periods (and recorded); 3) never close today or later."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_closing_today_or_later_is_refused(self):
        with self.assertRaisesMessage(ValidationError, 'النهارده أو بعده'):
            periods.close_until(TODAY, self.w.admin)

    def test_reopening_a_year_with_later_periods_closed_is_refused(self):
        year = TODAY.year - 2
        entry([(account('1195'), '50', '0'), (account('4110'), '0', '50')], date=datetime.date(year, 5, 1))
        close = fy.close_year(year, user=self.w.admin)
        periods.close_until(datetime.date(year + 1, 1, 31), self.w.admin)
        with self.assertRaisesMessage(ValidationError, 'افتح الفترات اللي بعد السنة الأول'):
            fy.reopen_year(FiscalYearClose.objects.get(pk=close.pk), user=self.w.admin)
        periods.reopen_to(datetime.date(year, 12, 31), self.w.admin, 'رجوع للسنة')
        fy.reopen_year(FiscalYearClose.objects.get(pk=close.pk), user=self.w.admin)
        rec = PeriodClose.objects.filter(action=PeriodClose.REOPEN).latest('id')
        self.assertEqual((rec.lock_date, rec.note), (None, f'إعادة فتح سنة {year}'))

    def test_close_year_runs_the_same_checks(self):
        entry([(account('1195'), '50', '0'), (account('4110'), '0', '50')], date=datetime.date(LAST_YEAR, 5, 1))
        v = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D('10'), account=account('3100'),
                                   treasury=self.w.treasury, date=datetime.date(LAST_YEAR, 11, 1))
        with self.assertRaisesMessage(ValidationError, v.voucher_number):
            fy.close_year(LAST_YEAR, user=self.w.admin)
        self.assertFalse(FiscalYearClose.objects.filter(year=LAST_YEAR).exists())


class CloseYearPrecisionTests(TestCase):
    """5) four-place lines: the closing entry posts and every revenue / expense account ends at exactly zero."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_fractions_close_to_exactly_zero(self):
        expense = Account.objects.filter(account_type=Account.EXPENSE, children__isnull=True,
                                         is_active=True).exclude(code__in=['5100', '5105', '5110']).first()
        d = datetime.date(LAST_YEAR, 6, 1)
        entry([(account('1195'), '100.3333', '0'), (account('4110'), '0', '100.3333')], date=d)
        entry([(expense, '33.1117', '0'), (account('1195'), '0', '33.1117')], date=d)
        entry([(account('1195'), '0.0001', '0'), (account('4110'), '0', '0.0001')], date=d)
        close = fy.close_year(LAST_YEAR, user=self.w.admin)
        self.assertEqual(close.closing_entry.status, JournalEntry.POSTED)
        self.assertEqual(close.net_profit, D('67.2217'))
        for acc in Account.objects.filter(account_type__in=[Account.REVENUE, Account.EXPENSE]):
            got = JournalItem.objects.filter(account=acc, entry__status='POSTED', entry__date__year=LAST_YEAR)
            from django.db.models import Sum
            agg = got.aggregate(d=Sum('debit'), c=Sum('credit'))
            self.assertEqual((agg['d'] or D('0')) - (agg['c'] or D('0')), D('0'), acc.code)
