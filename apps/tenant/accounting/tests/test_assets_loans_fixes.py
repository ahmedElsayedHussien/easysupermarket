"""مراجعة المحاسبة 5/5 — الأصول الثابتة والقروض: القيد الافتتاحي والسجل مقابل الأستاذ، شهر الإهلاك، قفل الحسابات، حساب
المورد، رصيد الخزنة، والتصليح (إلغاء آخر إهلاك، إلغاء الاستبعاد، إلغاء سداد قسط)."""
import datetime
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.accounting import asset_services as svc
from apps.tenant.accounting.models import (Account, AssetDepreciationLog, FixedAsset, JournalEntry, JournalItem, Loan,
                                           LoanInstallment)
from apps.tenant.core.tests.factories import account, build_world, login, make_partner, make_user

TODAY = timezone.localdate()
Y = TODAY.year - 1


def bal(acc):
    agg = JournalItem.objects.filter(account=acc, entry__status='POSTED').aggregate(d=Sum('debit'), c=Sum('credit'))
    return (agg['d'] or D('0')) - (agg['c'] or D('0'))


def treasury_balance(t):
    return bal(t.ensure_account())


class AssetBase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.expense = Account.objects.filter(code='5220').first() or Account.objects.filter(
            account_type=Account.EXPENSE, children__isnull=True).first()

    def asset(self, cost='12000', opening_dep='0', opening=False, bought=None, life='10', **kw):
        return FixedAsset.objects.create(
            name=kw.pop('name', 'ثلاجة'), purchase_date=bought or datetime.date(Y, 1, 1), purchase_cost=D(cost),
            is_opening_balance=opening, opening_accumulated_depreciation=D(opening_dep), useful_life_years=D(life),
            asset_account=account('1210'), accumulated_depreciation_account=account('1220'),
            depreciation_expense_account=self.expense, **kw)

    def fund(self, amount):
        from apps.tenant.accounting.models import Voucher
        v = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D(str(amount)), account=account('3100'),
                                   treasury=self.w.treasury)
        v.confirm_voucher()

    def run_depreciation(self, year, month, run_date=None):
        login(self.client, self.w.admin)
        return self.client.post(reverse('accounting:fixed_asset_depreciation_run'), {
            'year': year, 'month': month, 'run_date': (run_date or svc.month_end(year, month)).isoformat(),
            'notes': 'إهلاك'})

    def dispose(self, a, amount='0'):
        login(self.client, self.w.admin)
        return self.client.post(reverse('accounting:fixed_asset_dispose', args=[a.pk]), {
            'disposal_date': TODAY.isoformat(), 'disposal_amount': amount, 'destination_type': 'NONE'})


class OpeningAssetTests(AssetBase):
    """1) an opening asset gets its own entry; after depreciation and disposal its accounts are back at zero."""

    def test_the_opening_entry_and_the_register_after_depreciation_and_disposal(self):
        a = self.asset(opening=True, opening_dep='2000')
        e = svc.book_asset_opening(a)
        self.assertEqual(e.reference, f'OPENING-ASSET-{a.pk}')
        lines = {(i.account.code, i.debit, i.credit) for i in e.items.select_related('account')}
        self.assertEqual(lines, {('1210', D('12000'), D('0')), ('1220', D('0'), D('2000')), ('3999', D('0'), D('10000'))})
        self.assertEqual(svc.book_asset_opening(a).pk, e.pk)                      # never twice
        self.assertFalse(any(r['diff'] for r in svc.register_vs_ledger()))
        self.run_depreciation(Y, 6)
        self.assertEqual(a.depreciation_logs.count(), 1)
        self.assertFalse(any(r['diff'] for r in svc.register_vs_ledger()))
        self.dispose(a)
        self.assertEqual(FixedAsset.objects.get(pk=a.pk).status, FixedAsset.AssetStatus.DISPOSED)
        self.assertEqual((bal(account('1210')), bal(account('1220'))), (D('0'), D('0')))
        self.assertFalse(any(r['diff'] for r in svc.register_vs_ledger()))

    def test_an_old_asset_is_booked_at_the_opening_date_not_the_purchase_date(self):
        from apps.tenant.accounting import periods
        periods.close_until(datetime.date(Y, 6, 30), self.w.admin)               # an old period closed
        car = self.asset(opening=True, opening_dep='4000', bought=datetime.date(2018, 3, 1), name='عربية')
        e = svc.book_asset_opening(car)                                            # no date: today, not 2018
        self.assertEqual(e.date, TODAY)
        self.assertEqual(FixedAsset.objects.get(pk=car.pk).opening_balance_date, TODAY)
        start = datetime.date(Y, 7, 1)
        van = self.asset(opening=True, bought=datetime.date(2019, 5, 1), name='فان', opening_balance_date=start)
        self.assertEqual(svc.book_asset_opening(van).date, start)
        self.assertEqual(FixedAsset.objects.get(pk=van.pk).purchase_date, datetime.date(2019, 5, 1))

    def test_the_command_takes_the_go_live_date(self):
        old = self.asset(opening=True, bought=datetime.date(2017, 1, 1), name='قديم جدًا')
        start = datetime.date(Y, 1, 1)
        call_command('book_asset_openings', '--apply', f'--date={start.isoformat()}')
        self.assertEqual(svc.opening_entry(old).date, start)
        self.assertEqual(FixedAsset.objects.get(pk=old.pk).opening_balance_date, start)

    def test_the_create_screen_books_it_and_the_command_finds_the_old_ones(self):
        old = self.asset(opening=True, opening_dep='500', name='قديم')
        self.assertEqual([x.pk for x in svc.assets_without_opening()], [old.pk])
        call_command('book_asset_openings')                                        # dry run: nothing booked
        self.assertIsNone(svc.opening_entry(old))
        call_command('book_asset_openings', '--apply')
        self.assertIsNotNone(svc.opening_entry(old))
        self.assertEqual(svc.assets_without_opening(), [])
        login(self.client, self.w.admin)
        r = self.client.get(reverse('accounting:fixed_asset_register_vs_ledger'))
        self.assertEqual(r.status_code, 200)


class DepreciationMonthTests(AssetBase):
    """2) only assets bought by the month's last day; the run date inside the month."""

    def test_an_asset_bought_after_the_month_is_not_in_it_and_the_run_date_stays_in_the_month(self):
        a = self.asset(bought=datetime.date(Y, 1, 20))
        self.run_depreciation(Y - 1, 12)
        self.assertFalse(a.depreciation_logs.exists())                            # bought 20/1: not in December
        self.run_depreciation(Y, 2, run_date=datetime.date(Y, 3, 5))              # a date in another month
        self.assertFalse(a.depreciation_logs.exists())
        self.run_depreciation(Y, 1)
        self.assertEqual(a.depreciation_logs.get().month, 1)


class LockAndSupplierTests(AssetBase):
    """3) accounts / purchase date locked once posted, the estimate not; 4) the supplier's own account."""

    def test_accounts_and_date_locked_the_life_and_salvage_editable(self):
        a = self.asset(opening=True)
        svc.book_asset_opening(a)
        a = FixedAsset.objects.get(pk=a.pk)
        a.asset_account = account('1215') if Account.objects.filter(code='1215').exists() else account('1100')
        with self.assertRaisesMessage(ValidationError, 'مقفولين'):
            a.save()
        a = FixedAsset.objects.get(pk=a.pk)
        a.useful_life_years, a.salvage_value = D('8'), D('100')
        a.save()
        self.assertEqual(FixedAsset.objects.get(pk=a.pk).useful_life_years, D('8'))
        from apps.tenant.accounting.forms import FixedAssetForm
        self.assertTrue(FixedAssetForm(instance=a).fields['purchase_date'].disabled)

    def test_a_credit_purchase_needs_the_supplier_s_own_account(self):
        bare = make_partner('مورد من غير حساب', 'SUPPLIER')
        type(bare).objects.filter(pk=bare.pk).update(payable_account=None, account=None)
        with self.assertRaisesMessage(ValidationError, 'مالوش حساب خاص'):
            svc.supplier_payable_account(type(bare).objects.get(pk=bare.pk))
        supplier = type(self.w.supplier).objects.get(pk=self.w.supplier.pk)
        self.assertEqual(svc.supplier_payable_account(supplier), supplier.payable_account or supplier.account)


class CashGuardTests(AssetBase):
    """5) a cash purchase and an installment never take the treasury below zero."""

    def create_payload(self, cost):
        return {'name': 'لاب توب', 'category': 'ELECTRONICS', 'purchase_date': TODAY.isoformat(), 'purchase_cost': cost,
                'salvage_value': '0', 'opening_accumulated_depreciation': '0', 'useful_life_years': '5',
                'depreciation_rate': '20', 'asset_account': account('1210').pk,
                'accumulated_depreciation_account': account('1220').pk,
                'depreciation_expense_account': self.expense.pk, 'payment_method_type': 'TREASURY',
                'treasury': self.w.treasury.pk}

    def test_a_cash_purchase_beyond_the_treasury_is_refused(self):
        self.fund(1000)
        login(self.client, self.w.admin)
        r = self.client.post(reverse('accounting:fixed_asset_create'), self.create_payload('1500'))
        self.assertContains(r, 'مش مكفي')
        self.assertFalse(FixedAsset.objects.filter(name='لاب توب').exists())
        self.client.post(reverse('accounting:fixed_asset_create'), self.create_payload('900'))
        self.assertEqual(treasury_balance(self.w.treasury), D('100'))

    def test_an_installment_beyond_the_treasury_is_refused(self):
        loan = make_loan(self, D('1000'))
        self.fund(300)
        inst = loan.installments.order_by('installment_number').first()           # 500
        login(self.client, self.w.admin)
        self.client.post(reverse('accounting:loan_installment_pay', args=[inst.pk]), {
            'payment_date': TODAY.isoformat(), 'payment_destination': 'TREASURY', 'treasury': self.w.treasury.pk})
        self.assertFalse(LoanInstallment.objects.get(pk=inst.pk).is_paid)
        self.assertEqual(treasury_balance(self.w.treasury), D('300'))


def make_loan(test, principal):
    loan = Loan.objects.create(name='قرض', lender_name='بنك', principal_amount=principal, start_date=TODAY,
                               installments_count=2, first_due_date=TODAY, loan_account=account('2210'),
                               interest_expense_account=test.expense)
    loan.generate_installments_schedule()
    return loan


class FixTests(AssetBase):
    """6) «إلغاء آخر إهلاك», «إلغاء الاستبعاد», «إلغاء سداد قسط»: the balances come back, the statuses too."""

    def test_cancelling_the_last_depreciation(self):
        a = self.asset(cost='1200', life='0.25')                                  # 3 months: 400 a month
        before = (bal(account('1220')), bal(self.expense))
        self.run_depreciation(Y, 1)
        self.run_depreciation(Y, 2)
        self.run_depreciation(Y, 3)
        self.assertEqual(FixedAsset.objects.get(pk=a.pk).status, FixedAsset.AssetStatus.FULLY_DEPRECIATED)
        mid = (bal(account('1220')), bal(self.expense))
        clerk = make_user(role='ACCOUNTANT', branch=self.w.branch)
        with self.assertRaisesMessage(ValidationError, 'صلاحية'):
            svc.revert_last_depreciation(a, 'غلط', clerk)
        svc.revert_last_depreciation(a, 'الشهر اتحسب غلط', self.w.admin)
        a = FixedAsset.objects.get(pk=a.pk)
        self.assertEqual(a.status, FixedAsset.AssetStatus.ACTIVE)
        self.assertEqual(list(a.depreciation_logs.values_list('month', flat=True).order_by('month')), [1, 2])
        self.assertEqual((bal(account('1220')), bal(self.expense)), (mid[0] + D('400'), mid[1] - D('400')))
        svc.revert_last_depreciation(a, 'تاني', self.w.admin)
        svc.revert_last_depreciation(FixedAsset.objects.get(pk=a.pk), 'تالت', self.w.admin)
        self.assertEqual((bal(account('1220')), bal(self.expense)), before)

    def test_cancelling_a_disposal(self):
        a = self.asset(opening=True, opening_dep='3000')
        svc.book_asset_opening(a)
        before = (bal(account('1210')), bal(account('1220')))
        self.dispose(a)
        svc.revert_disposal(FixedAsset.objects.get(pk=a.pk), 'اتستبعد بالغلط', self.w.admin)
        a = FixedAsset.objects.get(pk=a.pk)
        self.assertEqual((a.status, a.disposal_entry_id), (FixedAsset.AssetStatus.ACTIVE, None))
        self.assertEqual((bal(account('1210')), bal(account('1220'))), before)
        self.dispose(a)                                                            # may be disposed again
        self.assertEqual(FixedAsset.objects.get(pk=a.pk).status, FixedAsset.AssetStatus.DISPOSED)

    def test_cancelling_the_last_installment(self):
        loan = make_loan(self, D('1000'))
        self.fund(2000)
        login(self.client, self.w.admin)
        for inst in loan.installments.order_by('installment_number'):
            self.client.post(reverse('accounting:loan_installment_pay', args=[inst.pk]), {
                'payment_date': TODAY.isoformat(), 'payment_destination': 'TREASURY', 'treasury': self.w.treasury.pk})
        self.assertEqual(Loan.objects.get(pk=loan.pk).status, Loan.LoanStatus.FULLY_PAID)
        box, liability = treasury_balance(self.w.treasury), bal(account('2210'))
        svc.revert_last_installment(loan, 'القسط اتدفع مرتين', self.w.admin)
        last = loan.installments.get(installment_number=2)
        self.assertFalse(last.is_paid)
        self.assertTrue(loan.installments.get(installment_number=1).is_paid)       # the last one only
        self.assertEqual(Loan.objects.get(pk=loan.pk).status, Loan.LoanStatus.ACTIVE)
        self.assertEqual((treasury_balance(self.w.treasury), bal(account('2210'))), (box + D('500'), liability - D('500')))
        self.client.post(reverse('accounting:loan_installment_pay', args=[last.pk]), {   # paid again: fine
            'payment_date': TODAY.isoformat(), 'payment_destination': 'TREASURY', 'treasury': self.w.treasury.pk})
        self.assertTrue(LoanInstallment.objects.get(pk=last.pk).is_paid)

    def test_the_permissions_are_the_manager_s(self):
        from apps.tenant.core.permission_catalog import ROLE_DEFAULTS
        for code in ('accounting.revert_fixedasset', 'accounting.revert_loaninstallment'):
            self.assertIn(code, ROLE_DEFAULTS['MANAGER'])
            self.assertNotIn(code, ROLE_DEFAULTS['ACCOUNTANT'])
