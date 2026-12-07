"""مراجعة التقارير — الجزء التالت: كشف الخزينة من القيود بس، مطابقة حسابات الضرايب، ومطابقة سجل الأصول."""
import datetime
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.accounting import asset_services as svc
from apps.tenant.accounting.models import Account, FixedAsset, JournalEntry, JournalItem
from apps.tenant.core.tests.factories import (account, assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_treasury)

TODAY = timezone.localdate()


class TreasuryStatementTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        login(self.client, self.w.admin)

    def test_the_opening_balance_is_counted_once_from_its_entry(self):
        from apps.tenant.accounting import statements
        from apps.tenant.accounting.models import Voucher
        opened = TODAY - datetime.timedelta(days=10)
        t = make_treasury(self.w.branch, 'خزينة الكشف', opening_balance=D('5000'), opening_balance_date=opened)
        v = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D('1000'), account=account('3100'), treasury=t)
        v.confirm_voucher()

        def statement(date_from):
            return self.client.get(reverse('core:report_treasury'), {
                'account': f'treasury_{t.pk}', 'date_from': date_from.isoformat(), 'date_to': TODAY.isoformat()}).context
        before = statement(opened - datetime.timedelta(days=5))
        self.assertEqual((before['starting_balance'], before['ending_balance']), (D('0'), D('6000')))
        self.assertEqual(before['statement_lines'][-1]['debit'], D('5000'))          # the opening line (oldest last)
        self.assertEqual(before['statement_lines'][-1]['date'], opened)
        after = statement(opened + datetime.timedelta(days=1))
        self.assertEqual((after['starting_balance'], after['ending_balance']), (D('5000'), D('6000')))
        r = self.client.get(reverse('core:report_liquidity_position'))
        self.assertEqual(next(x for x in r.context['treasuries'] if x.pk == t.pk).current_balance, D('6000'))
        tb = statements.trial_balance(datetime.date(2000, 1, 1), TODAY)
        row = next(a for a in tb['accounts'] if a['id'] == t.account_id)
        self.assertEqual(row['net_debit'] - row['net_credit'], D('6000'))


class TaxReconciliationTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        login(self.client, self.w.admin)

    def rows(self):
        r = self.client.get(reverse('core:report_taxes'), {'start_date': TODAY.isoformat(),
                                                          'end_date': TODAY.isoformat()})
        return {row['account'].code: row for row in r.context['reconciliation']}

    def test_sales_purchases_and_a_return_match_the_tax_accounts(self):
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 10, 50, 14)], payment_type='CREDIT')
        sale = make_invoice(self.w, lines=[(self.w.product, 3, 100, 14)], payment_type='CREDIT')
        make_invoice(self.w, 'RETURN_SALE', lines=[(self.w.product, 1, 100, 14)], payment_type='CREDIT',
                     parent_invoice=sale)
        rows = self.rows()
        self.assertEqual((rows['2130']['moved'], rows['2130']['report']), (D('28'), D('28')))     # 42 − 14
        self.assertEqual((rows['1190']['moved'], rows['1190']['report']), (D('70'), D('70')))
        for code, row in rows.items():
            self.assertEqual(row['difference'], D('0'), code)
        assertInventoryMatchesLedger(self)

    def test_a_manual_entry_on_output_vat_is_in_other_entries(self):
        e = JournalEntry.objects.create(date=TODAY, reference='VAT-MANUAL', description='قيد يدوي')
        JournalItem.objects.create(entry=e, account=account('2130'), debit=D('50'), credit=D('0'))
        JournalItem.objects.create(entry=e, account=self.w.treasury.ensure_account(), debit=D('0'), credit=D('50'))
        e.post()
        row = self.rows()['2130']
        self.assertEqual((row['difference'], row['settlement'], row['other']), (D('-50'), D('0'), D('-50')))
        r = self.client.get(reverse('core:report_taxes'), {'start_date': TODAY.isoformat()})
        self.assertContains(r, 'قيود تانية')
        self.assertContains(r, f'?account_id={row["account"].id}&start_date={TODAY.isoformat()}')


class AssetRegisterCheckTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.expense = Account.objects.filter(code='5220').first() or Account.objects.filter(
            account_type=Account.EXPENSE, children__isnull=True).first()

    def test_an_asset_and_two_months_of_depreciation_match(self):
        login(self.client, self.w.admin)
        year = TODAY.year - 1
        a = FixedAsset.objects.create(
            name='ثلاجة عرض', purchase_date=datetime.date(year, 1, 1), purchase_cost=D('12000'),
            is_opening_balance=True, opening_accumulated_depreciation=D('0'), useful_life_years=D('10'),
            asset_account=account('1210'), accumulated_depreciation_account=account('1220'),
            depreciation_expense_account=self.expense)
        svc.book_asset_opening(a)
        for month in (6, 7):
            self.client.post(reverse('accounting:fixed_asset_depreciation_run'), {
                'year': year, 'month': month, 'run_date': svc.month_end(year, month).isoformat(), 'notes': 'إهلاك'})
        self.assertEqual(a.depreciation_logs.count(), 2)
        check = self.client.get(reverse('core:report_fixed_assets'), {'q': 'لا يوجد'}).context['ledger_check']
        self.assertEqual((check['cost'], check['cost_ledger'], check['cost_gap']), (D('12000'), D('12000'), D('0')))
        self.assertEqual((check['depreciation'], check['depreciation_ledger'], check['depreciation_gap']),
                         (D('200'), D('200'), D('0')))
