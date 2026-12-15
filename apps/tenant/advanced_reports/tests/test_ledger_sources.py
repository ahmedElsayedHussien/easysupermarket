"""التقارير المتقدمة — المرحلة 2: مصادر الحسابات والخزن والشيكات (قراية بس). سطور القيود = ميزان المراجعة، الرصيد في
تاريخ = رصيد آخر المدة، قيود الإقفال برا إلا لو اتطلبت، صافي الخزنة = فرق رصيدها في كشف الخزينة، الشيكات اللي
في الحافظة = رصيد أوراق القبض (والدفع)، نطاق الفرع، وكل بُعد بيشتغل."""
import datetime
from decimal import Decimal as D

from django.db.models import Sum
from django.test import RequestFactory, TestCase
from django.urls import reverse

from apps.tenant.advanced_reports.engine.definition import Selection
from apps.tenant.advanced_reports.engine.query import run
from apps.tenant.advanced_reports.engine.registry import DATASETS, PRESETS
from apps.tenant.advanced_reports.views import screen_url
from apps.tenant.core.tests.factories import (account, assertInventoryMatchesLedger, build_world, login,
                                              make_bank_account, make_invoice, make_user)

TODAY = datetime.date.today()
FROM = datetime.date(2000, 1, 1)
EVER = {'period': 'custom', 'date_from': FROM.isoformat(), 'date_to': TODAY.isoformat()}
NEW_SOURCES = ('journal_lines', 'account_balances', 'cash_movements', 'cheques')


def posted(acc):
    """Debit − credit posted on ``acc``."""
    from apps.tenant.accounting.models import JournalItem
    agg = JournalItem.objects.filter(account=acc, entry__status='POSTED').aggregate(d=Sum('debit'), c=Sum('credit'))
    return (agg['d'] or D('0')) - (agg['c'] or D('0'))


class LedgerSourcesTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        from apps.tenant.accounting.models import Cheque, ChequeType, Expense, Voucher
        w = cls.w = build_world()
        make_invoice(w, 'PURCHASE', lines=[(w.product, 50, 5)], payment_type='CREDIT')
        cls.cash_sale = make_invoice(w, lines=[(w.product, 3, 10)], payment_type='CASH')
        cls.credit_sale = make_invoice(w, lines=[(w.product, 5, 10)], payment_type='CREDIT')
        cls.voucher = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D('20'), partner=w.customer,
                                             account=w.customer.receivable_account, payment_method=Voucher.CASH,
                                             treasury=w.treasury)
        cls.voucher.confirm_voucher()
        Expense.objects.create(branch=w.branch, expense_account=account('5210'),
                               payment_account=w.treasury.account, amount=D('7'), description='نور').confirm_expense()
        cls.bank = make_bank_account()

        def cheque(kind, number, amount, partner, **kw):
            c = Cheque.objects.create(cheque_type=kind, cheque_number=number, amount=D(amount), due_date=TODAY,
                                      received_date=TODAY, partner=partner, **kw)
            (c.action_receive if kind == ChequeType.RECEIVABLE else c.action_issue)(user=w.admin)
            return Cheque.objects.get(pk=c.pk)
        cls.open_cheque = cheque(ChequeType.RECEIVABLE, 'R1', '500', w.customer, drawer_bank_name='بنك مصر')
        cls.bounced = cheque(ChequeType.RECEIVABLE, 'R2', '300', w.customer, drawer_bank_name='بنك مصر')
        cls.bounced.action_bounce('رصيد غير كافي', user=w.admin)
        cls.issued = cheque(ChequeType.PAYABLE, 'P1', '200', w.supplier, bank_account=cls.bank)

    def setUp(self):
        login(self.client, self.w.admin)

    def engine(self, dataset, d1, measures, user=None, **choices):
        request = RequestFactory().get('/')
        request.user = user or self.w.admin
        return run(Selection(dataset, d1=d1, measures=list(measures), **choices), request)

    # --- journal lines ---------------------------------------------------------------------------------------------
    def test_net_per_account_is_its_movement_in_the_trial_balance(self):
        from apps.tenant.accounting.statements import trial_balance
        start = TODAY.replace(day=1)
        result = self.engine('journal_lines', 'account', ['debit', 'credit', 'net'], period='custom',
                             date_from=start.isoformat(), date_to=TODAY.isoformat())
        tb = {a['id']: a['debit'] - a['credit'] for a in trial_balance(start, TODAY)['accounts']
              if a['debit'] or a['credit']}
        mine = {r['keys'][0][1]: r['values']['net'] for r in result.rows}
        self.assertEqual(mine, tb)
        self.assertEqual(result.totals['debit'], result.totals['credit'])
        self.assertEqual(result.totals['net'], 0)

    def test_the_balance_on_a_date_is_the_trial_balance_closing(self):
        from apps.tenant.accounting.statements import trial_balance
        result = self.engine('account_balances', 'account', ['net', 'net_by_nature'], period='today')
        tb = {a['id']: a['net_debit'] - a['net_credit'] for a in trial_balance(None, TODAY)['accounts']}
        mine = {r['keys'][0][1]: r['values']['net'] for r in result.rows if r['values']['net']}
        self.assertEqual(mine, {k: v for k, v in tb.items() if v})
        by_type = self.engine('account_balances', 'account_type', ['net_by_nature'], period='today')
        nature = {r['keys'][0][1]: r['values']['net_by_nature'] for r in by_type.rows}
        self.assertGreater(nature['REVENUE'], 0)                        # a credit balance shown positive
        self.assertGreater(nature['ASSET'], 0)
        top = self.engine('account_balances', 'parent_account', ['net'], period='today')
        self.assertEqual(top.totals['net'], 0)
        self.assertTrue(all(r['keys'][0][1] is not None for r in top.rows))

    def test_closing_entries_are_out_unless_asked(self):
        from apps.tenant.accounting.models import FiscalYearClose, JournalEntry, JournalItem
        e = JournalEntry.objects.create(date=TODAY, reference='CLOSE-TEST', description='إقفال')
        JournalItem.objects.create(entry=e, account=account('4100'), debit=D('99'), credit=0)
        JournalItem.objects.create(entry=e, account=account('3200'), debit=0, credit=D('99'))
        e.post(self.w.admin, kind='CLOSING')
        FiscalYearClose.objects.create(year=1999, closing_entry=e)
        plain = self.engine('journal_lines', 'document_type', ['debit', 'entries'], **EVER)
        self.assertNotIn('CLOSING', [r['keys'][0][1] for r in plain.rows])
        shown = self.engine('journal_lines', 'document_type', ['debit', 'entries'], options=['closing'], **EVER)
        closing = next(r for r in shown.rows if r['keys'][0][1] == 'CLOSING')
        self.assertEqual((closing['values']['debit'], closing['values']['entries']), (D('99'), 1))
        self.assertEqual(shown.totals['debit'] - plain.totals['debit'], D('99'))
        r = self.client.get(screen_url(shown.selection))
        self.assertEqual(r.context['sel'].options, ['closing'])
        self.assertContains(r, 'اعرض قيود الإقفال')

    def test_the_document_behind_each_entry(self):
        result = self.engine('journal_lines', 'document_type', ['entries'], **EVER)
        kinds = {r['keys'][0][1]: r['values']['entries'] for r in result.rows}
        self.assertEqual(kinds['INV_SALE'], 2)
        self.assertEqual(kinds['INV_PURCHASE'], 1)
        self.assertEqual(kinds['VCH_RECEIPT'], 1)
        self.assertEqual(kinds['EXPENSE'], 1)
        self.assertEqual(kinds['CHEQUE'], 4)                               # 2 received, 1 bounced, 1 issued
        partners = self.engine('journal_lines', 'partner', ['entries'], **EVER)
        by_partner = {r['keys'][0][1]: r['values']['entries'] for r in partners.rows}
        self.assertEqual(by_partner[self.w.customer.pk], 2 + 1 + 3)        # 2 sales, the voucher, 3 cheque stages
        self.assertEqual(by_partner[self.w.supplier.pk], 1 + 1)
        branches = self.engine('journal_lines', 'branch', ['entries'], **EVER)
        self.assertIn(self.w.branch.pk, [r['keys'][0][1] for r in branches.rows])

    # --- money boxes -------------------------------------------------------------------------------------------------
    def test_net_per_box_is_the_change_of_its_balance_in_the_treasury_statement(self):
        start = TODAY.replace(day=1)
        result = self.engine('cash_movements', 'treasury', ['received', 'paid', 'net'], period='custom',
                             date_from=start.isoformat(), date_to=TODAY.isoformat())
        row = next(r for r in result.rows if r['keys'][0][1] == self.w.treasury.account_id)
        r = self.client.get(reverse('core:report_treasury'), {'account': f'treasury_{self.w.treasury.pk}',
                                                              'date_from': start.isoformat(),
                                                              'date_to': TODAY.isoformat()})
        ctx = r.context
        self.assertEqual(row['values']['net'], ctx['ending_balance'] - ctx['starting_balance'])
        self.assertEqual((row['values']['received'], row['values']['paid']), (ctx['total_in'], ctx['total_out']))
        self.assertEqual(row['values']['received'], D('30') + D('20'))     # the cash sale, the voucher
        kinds = self.engine('cash_movements', 'document_type', ['received', 'paid'], **EVER)
        self.assertEqual({r['keys'][0][1] for r in kinds.rows} >= {'INV_SALE', 'VCH_RECEIPT', 'EXPENSE'}, True)

    def test_a_branch_user_sees_his_boxes_only_and_no_ledger(self):
        from apps.tenant.accounting.models import JournalEntry, JournalItem
        clerk = make_user(role='ACCOUNTANT', branch=self.w.branch, perms=('core.view_accounting_reports',
                                                                          'accounting.view_cheque'))
        e = JournalEntry.objects.create(date=TODAY, reference='BANK-IN', description='إيداع')
        JournalItem.objects.create(entry=e, account=self.bank.account, debit=D('1000'), credit=0)
        JournalItem.objects.create(entry=e, account=account('3100'), debit=0, credit=D('1000'))
        e.post(self.w.admin)
        everything = self.engine('cash_movements', 'treasury', ['received'], **EVER)
        self.assertIn(self.bank.account_id, [r['keys'][0][1] for r in everything.rows])
        mine = self.engine('cash_movements', 'treasury', ['received'], user=clerk, **EVER)
        self.assertEqual([r['keys'][0][1] for r in mine.rows], [self.w.treasury.account_id])
        self.assertEqual(self.engine('journal_lines', 'account', ['debit'], user=clerk, **EVER).rows, [])
        self.assertEqual(self.engine('account_balances', 'account', ['net'], user=clerk, period='today').rows, [])

    # --- cheques -----------------------------------------------------------------------------------------------------
    def test_the_open_cheques_are_the_notes_accounts(self):
        from apps.tenant.accounting.models import Cheque
        result = self.engine('cheques', 'direction', ['amount', 'count'], filters={'status': ['UNDER_COLLECTION',
                                                                                             'ISSUED']}, **EVER)
        open_ = {r['keys'][0][1]: r['values']['amount'] for r in result.rows}
        self.assertEqual(open_['RECEIVABLE'], posted(Cheque.get_notes_receivable_account()))
        self.assertEqual(open_['RECEIVABLE'], D('500'))
        self.assertEqual(open_['PAYABLE'], -posted(Cheque.get_notes_payable_account()))
        self.assertEqual(open_['PAYABLE'], D('200'))
        statuses = self.engine('cheques', 'status', ['amount'], **EVER)
        self.assertEqual({r['keys'][0][1]: r['values']['amount'] for r in statuses.rows},
                         {'UNDER_COLLECTION': D('500'), 'BOUNCED': D('300'), 'ISSUED': D('200')})
        banks = self.engine('cheques', 'bank', ['amount'], **EVER)
        self.assertEqual({r['keys'][0][2]: r['values']['amount'] for r in banks.rows},
                         {'بنك مصر': D('800'), self.bank.name: D('200')})

    # --- every dimension, every preset, the section's page -----------------------------------------------------------
    def test_every_dimension_and_attribute_of_the_new_sources_runs(self):
        for key in NEW_SOURCES:
            ds = DATASETS[key]
            choices = {'period': 'today'} if ds.date_mode == 'as_of' else EVER
            for dim_key, dim in ds.dimensions.items():
                result = self.engine(key, dim_key, list(ds.measures), attrs={dim_key: list(dim.attributes)},
                                     **choices)
                self.assertEqual(sum(r['values'][list(ds.measures)[0]] for r in result.rows),
                                 result.totals[list(ds.measures)[0]], f'{key}.{dim_key}')
                if dim.filter_ui:
                    request = RequestFactory().get('/')
                    request.user = self.w.admin
                    self.assertIsInstance(dim.options(request), list)

    def test_the_presets_open_and_the_sections_are_in_order(self):
        for key, p in PRESETS.items():
            if p.selection.dataset in NEW_SOURCES:
                r = self.client.get(reverse('advanced_reports:preset', args=[key]), follow=True)
                self.assertEqual(r.status_code, 200, key)
                self.assertIsNotNone(r.context['result'], key)
        r = self.client.get(reverse('advanced_reports:index'))
        self.assertEqual(list(r.context['sections']), ['المبيعات', 'المشتريات', 'المخزون', 'الحسابات',
                                                       'الخزن والشيكات', 'الديون والتسويات', 'تقارير مركّبة',
                                                       'القوائم المالية'])
        assertInventoryMatchesLedger(self)
