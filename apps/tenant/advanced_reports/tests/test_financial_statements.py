"""التقارير المتقدمة — القوائم المالية: الحسبة من accounting/statements.py والقسم بيعرضها. صافي الربح = القايمة القديمة =
year_summary (قبل الإقفال وبعده)، أعمدة الشهور والفروع مجموعها = الإجمالي، كل فرع بربحه، الميزانية متوازنة في كل
عمود، التصنيف الموروث و«غير مصنّف»، التحليل الرأسي، اللينك لسطور القيود، وعدد استعلامات ثابت مع 12 عمود."""
import datetime
import io
from decimal import Decimal as D

from django.db import connection
from django.db.models import Sum
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.tenant.accounting import statements as st
from apps.tenant.accounting.models import Account, JournalEntry, JournalItem
from apps.tenant.accounting.statement_lines import inherited_from, line_map, unclassified_with_postings
from apps.tenant.core.tests.factories import (account, assertInventoryMatchesLedger, build_world, login, make_branch,
                                              make_invoice, make_treasury, make_user, make_warehouse)

TODAY = datetime.date.today()
YEAR_START, YEAR_END = TODAY.replace(month=1, day=1), TODAY.replace(month=12, day=31)


def entry(day, lines, user=None):
    """A posted manual entry: [(account, debit, credit)]."""
    e = JournalEntry.objects.create(date=day, reference=f'FS-{JournalEntry.objects.count()}', description='قوايم')
    for acc, d, c in lines:
        JournalItem.objects.create(entry=e, account=acc, debit=D(str(d)), credit=D(str(c)))
    e.post(user)
    return e


def line(data, key):
    return next(l for l in data['lines'] if l.get('key') == key)


class FinancialStatementsTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        from apps.tenant.accounting.models import Expense
        from apps.tenant.hr.models import Payroll
        from apps.tenant.hr.services import post_payroll
        w = cls.w = build_world()
        cls.b2 = make_branch('فرع المعادي')
        cls.wh2 = make_warehouse(cls.b2, 'مخزن المعادي')
        cls.t2 = make_treasury(cls.b2, 'خزنة المعادي')
        make_invoice(w, 'PURCHASE', lines=[(w.product, 40, 5)], payment_type='CREDIT')
        make_invoice(w, 'PURCHASE', lines=[(w.product, 40, 5)], payment_type='CREDIT', branch=cls.b2,
                     warehouse=cls.wh2)
        cls.sale1 = make_invoice(w, lines=[(w.product, 4, 10)], payment_type='CREDIT')
        cls.sale2 = make_invoice(w, lines=[(w.product, 6, 10)], payment_type='CASH', branch=cls.b2,
                                 warehouse=cls.wh2, treasury=cls.t2)
        make_invoice(w, 'RETURN_SALE', lines=[(w.product, 1, 10)], payment_type='CREDIT', parent_invoice=cls.sale1)
        cls.expense = Expense.objects.create(branch=cls.b2, expense_account=account('5210'),
                                             payment_account=cls.t2.account, amount=D('9'), description='نور')
        cls.expense.confirm_expense()
        clerk = make_user(role='CASHIER', branch=cls.b2)
        cls.payroll = post_payroll(Payroll.objects.create(employee=clerk.employee_profile, month=TODAY.month,
                                                          year=TODAY.year, base_pay=D('100'), net_salary=D('100')))
        # an entry with no branch: other income (a commission) and a finance cost
        entry(TODAY, [(w.treasury.account, 7, 0), (account('4240'), 0, 7)])
        entry(TODAY, [(account('5500'), 2, 0), (w.treasury.account, 0, 2)])

    def setUp(self):
        login(self.client, self.w.admin)

    # --- the same net profit as before ------------------------------------------------------------------------
    def test_the_net_profit_is_the_old_statement_and_the_year_summary(self):
        from apps.tenant.accounting.fiscal_year import year_summary
        new = st.statement_income(YEAR_START, YEAR_END)
        old = st.income_statement(YEAR_START, YEAR_END)
        self.assertEqual(new['net_profit'][0], old['net_income'])
        self.assertEqual(new['net_profit'][0], year_summary(TODAY.year)['net_profit'])
        # the old statement counts every revenue as a sale; the new one puts the commission (4240) in «إيرادات أخرى»
        other = line(new, 'OTHER_INCOME')['values'][0]
        self.assertEqual(other, D('7'))
        self.assertEqual(new['totals']['net_sales'][0] + other, old['net_sales'])
        assertInventoryMatchesLedger(self)

    def test_before_and_after_closing_a_year(self):
        from apps.tenant.accounting.fiscal_year import close_year, year_summary
        last = TODAY.year - 1
        day = datetime.date(last, 6, 30)
        entry(day, [(self.w.treasury.account, 100, 0), (account('4100'), 0, 100)])
        entry(day, [(account('5230'), 30, 0), (self.w.treasury.account, 0, 30)])
        start, end = datetime.date(last, 1, 1), datetime.date(last, 12, 31)
        before = st.statement_income(start, end)['net_profit'][0]
        self.assertEqual(before, D('70'))
        self.assertEqual(before, year_summary(last)['net_profit'])
        close_year(last, self.w.admin, accept_inventory_gap=True)
        after = st.statement_income(start, end)
        self.assertEqual(after['net_profit'][0], D('70'))                     # the closing entry is not a profit
        self.assertEqual(after['net_profit'][0], st.income_statement(start, end)['net_income'])
        self.assertEqual(after['net_profit'][0], year_summary(last)['net_profit'])
        balance = st.statement_balance(end)
        self.assertEqual(balance['balanced'], [True])

    # --- columns ----------------------------------------------------------------------------------------------
    def test_the_month_columns_and_the_branch_columns_add_up_to_the_total(self):
        total = st.statement_income(YEAR_START, YEAR_END)
        months = st.statement_income(YEAR_START, YEAR_END, columns='month')
        self.assertEqual(len(months['columns']), 12)
        branches = st.statement_income(YEAR_START, YEAR_END, columns='branch')
        self.assertIn('من غير فرع', [c['label'] for c in branches['columns']])
        by_key = {l['key']: l['values'][0] for l in total['lines']}
        for data in (months, branches):
            for l in data['lines']:
                self.assertEqual(sum(l['values'], D('0')), by_key[l['key']], l['label'])

    def test_each_branch_with_its_own_profit(self):
        b1 = st.statement_income(YEAR_START, YEAR_END, branch=self.w.branch.pk)['net_profit'][0]
        b2 = st.statement_income(YEAR_START, YEAR_END, branch=self.b2.pk)['net_profit'][0]
        none = st.statement_income(YEAR_START, YEAR_END, branch=st.NO_BRANCH)['net_profit'][0]
        self.assertEqual(b2, D('60') - D('30') - D('9') - D('100'))           # sale − its cost − expense − payroll
        self.assertEqual(b1, D('40') - D('10') - (D('20') - D('5')))          # sale − return − cost net of return
        self.assertEqual(none, D('7') - D('2'))
        self.assertEqual(b1 + b2 + none, st.statement_income(YEAR_START, YEAR_END)['net_profit'][0])

    def test_the_balance_sheet_balances_in_every_column(self):
        data = st.statement_balance(TODAY, [TODAY, YEAR_START - datetime.timedelta(days=1),
                                            TODAY.replace(day=1) - datetime.timedelta(days=1)])
        self.assertEqual(data['balanced'], [True, True, True])
        lines = line_map()
        current = [aid for aid, l in lines.items() if l == 'CURRENT_ASSET']
        agg = JournalItem.objects.filter(entry__status='POSTED', account_id__in=current,
                                         entry__date__lte=TODAY).aggregate(d=Sum('debit'), c=Sum('credit'))
        self.assertEqual(line(data, 'CURRENT_ASSET')['values'][0], (agg['d'] or 0) - (agg['c'] or 0))
        old = st.balance_sheet(TODAY)
        self.assertEqual(data['totals']['total_assets'][0], old['total_assets'])

    # --- classification ---------------------------------------------------------------------------------------
    def test_a_sub_account_inherits_and_an_unclassified_one_is_shown_and_counted(self):
        admin = Account.objects.get(code='5300')
        child = Account.objects.create(code='5395', name='مصروف إداري جديد', account_type=Account.EXPENSE,
                                       parent=admin)
        self.assertEqual(inherited_from(child), ('ADMIN', admin))
        root = Account.objects.get(code='5000')
        stray = Account.objects.create(code='5900', name='مصروف من غير تصنيف', account_type=Account.EXPENSE,
                                       parent=root)
        entry(TODAY, [(child, 4, 0), (stray, 6, 0), (self.w.treasury.account, 0, 10)])
        data = st.statement_income(YEAR_START, YEAR_END)
        admin_ids = {l['account_id'] for l in data['lines'] if l.get('section') == 'ADMIN'}
        self.assertIn(child.pk, admin_ids)
        self.assertEqual(line(data, 'UNCLASSIFIED_EXPENSE')['values'][0], D('6'))
        self.assertIn(stray, unclassified_with_postings())
        self.assertNotIn(child, unclassified_with_postings())
        page = self.client.get(reverse('advanced_reports:statements'))
        self.assertContains(page, 'حساب عليه حركة ومش متصنّف')
        self.assertContains(page, '5900')
        form = self.client.get(reverse('accounting:account_update', args=[child.pk]))
        self.assertContains(form, 'موروث من')
        dash = self.client.get(reverse('accounting:accounting_dashboard'))
        self.assertContains(dash, 'حسابات عليها حركة ومش متصنّفة')

    # --- the screen --------------------------------------------------------------------------------------------
    def test_vertical_analysis_and_the_link_to_the_journal_lines(self):
        url = reverse('advanced_reports:statements') + '?kind=income&period=this_year&vertical=1'
        r = self.client.get(url)
        rows = r.context['rows']
        net_sales = next(x for x in rows if x['key'] == 'net_sales')
        self.assertEqual(net_sales['cells'][0]['pct'], '100.0%')
        for code in ('4100', '5210'):
            acc = Account.objects.get(code=code)
            row = next(x for x in rows if x['key'] == f'a{acc.pk}')
            lines = self.client.get(row['cells'][0]['link'])
            self.assertEqual(lines.context['result'].totals['net_by_nature'], row['cells'][0]['value'], code)

    def test_every_statement_opens_and_exports(self):
        import openpyxl
        for kind, extra in (('income', '&columns=month&compare=previous'), ('balance', '&columns=compare_dates'),
                            ('trial', '&level=1'), ('cash', '&columns=quarter')):
            r = self.client.get(reverse('advanced_reports:statements') + f'?kind={kind}{extra}')
            self.assertEqual(r.status_code, 200, kind)
            x = self.client.get(reverse('advanced_reports:statements') + f'?kind={kind}{extra}&export=excel')
            ws = openpyxl.load_workbook(io.BytesIO(x.content)).active
            above = [row[0] for row in ws.iter_rows(max_row=5, values_only=True)]
            self.assertIn('المبالغ بالجنيه المصري', above, kind)
            self.assertTrue(ws.sheet_view.rightToLeft, kind)
        tb = st.trial_balance_levels(YEAR_START, TODAY, level=1)
        self.assertEqual(tb['total_debit'], st.trial_balance(YEAR_START, TODAY)['total_debit'])
        self.assertTrue(all(Account.objects.get(pk=a['id']).level == 0 for a in tb['accounts']))

    def test_a_branch_user_sees_his_branch_income_only(self):
        clerk = make_user(role='ACCOUNTANT', branch=self.b2, perms=('core.view_accounting_reports',))
        login(self.client, clerk)
        r = self.client.get(reverse('advanced_reports:statements') + '?kind=balance')
        self.assertEqual(r.context['c']['kind'], 'income')                    # no balance sheet: the company's
        self.assertEqual(r.context['c']['branch'], str(self.b2.pk))
        self.assertEqual(r.context['data']['net_profit'][0],
                         st.statement_income(r.context['c']['date_from'], r.context['c']['date_to'],
                                             branch=self.b2.pk)['net_profit'][0])

    def test_a_saved_statement_comes_back(self):
        from apps.tenant.advanced_reports.models import SavedReport
        query = 'kind=income&period=this_year&columns=quarter&vertical=1'
        self.client.post(reverse('advanced_reports:statements_save'), {'name': 'دخل ربع سنوي', 'query': query})
        report = SavedReport.objects.get(name='دخل ربع سنوي')
        r = self.client.get(reverse('advanced_reports:saved', args=[report.pk]), follow=True)
        self.assertEqual((r.context['c']['columns'], r.context['c']['vertical']), ('quarter', True))
        self.assertContains(self.client.get(reverse('advanced_reports:index')), 'دخل ربع سنوي')

    def test_twelve_month_columns_take_the_queries_of_one(self):
        st.statement_income(YEAR_START, YEAR_END, columns='month')
        counts = []
        for start in (TODAY.replace(day=1), YEAR_START):
            with CaptureQueriesContext(connection) as ctx:
                st.statement_income(start, YEAR_END if start == YEAR_START else TODAY, columns='month')
            counts.append(len(ctx.captured_queries))
        self.assertEqual(counts[0], counts[1])
