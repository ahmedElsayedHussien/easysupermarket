"""النسب المالية: قايمة دخل وميزانية معروفين → كل نسبة بالرقم المتوقع؛ القسمة على صفر «—»؛ كل رقم لينكه بيفتح سطر القايمة
بنفس الرقم؛ الفرع."""
import datetime
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from apps.tenant.accounting import statements as st
from apps.tenant.accounting.models import JournalEntry, JournalItem
from apps.tenant.accounting.ratios import RATIOS, financial_ratios
from apps.tenant.advanced_reports.views import fmt
from apps.tenant.core.tests.factories import (account, assertInventoryMatchesLedger, build_world, login, make_branch,
                                              make_invoice, make_user, make_warehouse)

TODAY = datetime.date.today()
START = TODAY - datetime.timedelta(days=29)                                        # 30 days
PREVIOUS = (START - datetime.timedelta(days=30), START - datetime.timedelta(days=1))
EARLIER = START - datetime.timedelta(days=10)
PERIOD = {'period': 'custom', 'date_from': START.isoformat(), 'date_to': TODAY.isoformat()}


def entry(day, branch, *lines):
    e = JournalEntry.objects.create(date=day, reference=f'R-{JournalEntry.objects.count()}', description='نسب')
    for acc, debit, credit in lines:
        JournalItem.objects.create(entry=e, account=acc, debit=D(debit), credit=D(credit))
    e.post(branch=branch.pk)


class FinancialRatiosTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        """Before the period: capital 1000, 500 of goods on credit. In it: 200 more on credit, a credit sale of 600
        (cost 300), expenses 50 in cash → cash 950, customers 600, stock 400 | suppliers 700 | equity 1000 + 250."""
        w = cls.w = build_world()
        cash = w.treasury.account
        entry(EARLIER, w.branch, (cash, 1000, 0), (account('3100'), 0, 1000))
        make_invoice(w, 'PURCHASE', lines=[(w.product, 100, 5)], payment_type='CREDIT', date=EARLIER)
        make_invoice(w, 'PURCHASE', lines=[(w.product, 40, 5)], payment_type='CREDIT', date=START)
        make_invoice(w, lines=[(w.product, 60, 10)], payment_type='CREDIT', date=TODAY)
        entry(TODAY, w.branch, (account('5230'), 50, 0), (cash, 0, 50))

    def tearDown(self):
        assertInventoryMatchesLedger(self)

    def ratios(self, start=START, end=TODAY, previous=PREVIOUS, branch=None):
        return {r['key']: r for r in financial_ratios(start, end, previous, branch)}

    def test_every_ratio_of_a_known_income_and_balance(self):
        got = {k: r['value'] for k, r in self.ratios().items()}
        self.assertEqual(set(got), set(RATIOS))
        expected = {
            'current': D('1950') / 700, 'quick': D('1550') / 700, 'gross_margin': D('50'),
            'net_margin': D('250') * 100 / 600,
            'inventory_turnover': D('300') / 450,                                  # (500 + 400) ÷ 2
            'inventory_days': D('45'),
            'collection_days': D('15'),                                            # (0 + 600) ÷ 2 ÷ 600 × 30
            'payment_days': D('90'),                                               # (500 + 700) ÷ 2 ÷ 200 × 30
            'debt_to_equity': D('0.56'),                                           # 700 ÷ 1250
        }
        for key, value in expected.items():
            self.assertAlmostEqual(got[key], value, places=6, msg=key)

    def test_the_previous_period_is_beside_it(self):
        before = {k: r['prev'] for k, r in self.ratios().items()}
        self.assertEqual(before, {k: r['value'] for k, r in self.ratios(*PREVIOUS, PREVIOUS).items()})
        self.assertEqual((before['current'], before['debt_to_equity']), (D('3'), D('0.5')))
        self.assertIsNone(before['gross_margin'])                                  # nothing sold

    def test_a_division_by_zero_is_a_dash(self):
        start, end = datetime.date(2001, 1, 1), datetime.date(2001, 1, 31)
        empty = self.ratios(start, end, (start - datetime.timedelta(days=31), start - datetime.timedelta(days=1)))
        self.assertEqual({r['value'] for r in empty.values()}, {None})
        login(self.client, self.w.admin)
        page = self.client.get(reverse('advanced_reports:statements_ratios'), {
            'period': 'custom', 'date_from': start.isoformat(), 'date_to': end.isoformat()})
        self.assertEqual({r['text'] for r in page.context['ratios']}, {'—'})

    def test_each_figure_leads_to_its_line_with_the_same_number(self):
        login(self.client, self.w.admin)
        for branch in ('', str(self.w.branch.pk)):
            page = self.client.get(reverse('advanced_reports:statements_ratios'), {**PERIOD, 'branch': branch})
            self.assertEqual(page.status_code, 200)
            links = {(p['link'], p['text']) for r in page.context['ratios'] for p in r['parts'] if p['link']}
            self.assertGreater(len(links), 10)
            for link, text in links:
                url, line = link.split('#line-')
                statement = self.client.get(url)
                row = next((r for r in statement.context['rows'] if r['key'] == line), None)
                self.assertEqual(row['cells'][0]['text'] if row else fmt(D('0'), 'money'), text, link)
                if row:
                    self.assertContains(statement, f'id="line-{line}"')

    def test_a_branch_has_its_own_ratios_and_its_user_no_other(self):
        b2 = make_branch('فرع المعادي')
        wh2 = make_warehouse(b2, 'مخزن المعادي')
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product2, 10, 4)], payment_type='CREDIT', date=START,
                     branch=b2, warehouse=wh2)
        make_invoice(self.w, lines=[(self.w.product2, 5, 10)], payment_type='CREDIT', date=TODAY, branch=b2,
                     warehouse=wh2)
        self.assertAlmostEqual(self.ratios(branch=self.w.branch.pk)['net_margin']['value'], D('250') * 100 / 600, 6)
        self.assertEqual(self.ratios(branch=b2.pk)['gross_margin']['value'], D('60'))
        self.assertEqual(st.statement_balance(TODAY, branch=b2.pk)['balanced'], [True])
        user = make_user('acc_b', role='CASHIER', branch=b2, perms=('core.view_accounting_reports',
                                                                    'core.view_sales_reports'))
        login(self.client, user)
        page = self.client.get(reverse('advanced_reports:statements_ratios'), {**PERIOD, 'branch': self.w.branch.pk})
        shown = {r['key']: r for r in page.context['ratios']}
        self.assertEqual(shown['gross_margin']['text'], '60.0%')
        self.assertFalse([p for p in shown['current']['parts'] if p['link']])     # his statement is the income only

    def test_the_screen_needs_the_financial_reports_permission(self):
        login(self.client, make_user('seller', role='CASHIER', branch=self.w.branch, perms=('core.view_sales_reports',)))
        self.assertRedirects(self.client.get(reverse('advanced_reports:statements_ratios')),
                             reverse('advanced_reports:index'))
