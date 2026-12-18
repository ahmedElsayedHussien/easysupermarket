"""A branch user sees his branch's figures — profit on the accounting dashboard, balances on the chart of accounts —
from his branch's entries only; the company's are the admin's, or the holder of accounting.view_company_figures."""
import datetime
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from apps.tenant.accounting.models import JournalEntry, JournalItem
from apps.tenant.core.tests.factories import account, add_perms, build_world, login, make_branch, make_user

VIEW = ('accounting.view_journalentry', 'accounting.view_account')


def entry(branch, amount, ref, cash):
    e = JournalEntry.objects.create(date=datetime.date.today(), reference=ref, description=ref, branch=branch,
                                    status=JournalEntry.POSTED)
    JournalItem.objects.create(entry=e, account=cash, debit=amount, credit=0)
    JournalItem.objects.create(entry=e, account=account('4100'), debit=0, credit=amount)
    e.post()
    JournalEntry.objects.filter(pk=e.pk).update(branch=branch)     # a posted entry of that branch


class BranchFiguresTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.b = make_branch('فرع ب')
        cash = cls.w.treasury.ensure_account()
        entry(cls.w.branch, D('1000'), 'A-SALE', cash)
        entry(cls.b, D('200'), 'B-SALE', cash)
        entry(None, D('7'), 'COMPANY', cash)                       # the company's own (no branch)
        cls.user_b = make_user('acc_b', role='ACCOUNTANT', branch=cls.b, perms=VIEW)

    def figures(self, user):
        login(self.client, user)
        dash = self.client.get(reverse('accounting:accounting_dashboard'))
        chart = self.client.get(reverse('accounting:chart_of_accounts'))
        sales = next(a for a in chart.context['accounts'] if a.code == '4100')
        return dash, chart, (dash.context['revenue_month'], sales.current_balance)

    def test_a_branch_user_sees_his_branch_only(self):
        dash, chart, figures = self.figures(self.user_b)
        self.assertEqual(figures, (D('200'), D('200')))          # nothing of branch A's 1000, nor the company's 7
        self.assertContains(dash, 'فرعك')
        self.assertContains(chart, 'أرصدة فرعك')
        self.assertNotContains(chart, '1,207')
        self.assertEqual(dash.context['inventory_diff'], 0)       # the company's check: not his

    def test_the_admin_and_the_permission_see_the_company(self):
        self.assertEqual(self.figures(self.w.admin)[2], (D('1207'), D('1207')))
        add_perms(self.user_b, 'accounting.view_company_figures')
        dash, chart, figures = self.figures(type(self.user_b).objects.get(pk=self.user_b.pk))
        self.assertEqual(figures, (D('1207'), D('1207')))
        self.assertContains(chart, 'أرصدة الشركة كلها')
