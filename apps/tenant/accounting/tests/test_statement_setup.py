"""القوائم المالية — التنبيه والتصنيف الافتراضي وحسابات الأطراف: التنبيه بحسابات كل قايمة بس، زرار «طبّق التصنيف
الافتراضي»، أمر apply_statement_lines، الـ post_migrate ما يبلعش الخطأ وبيصنّف لوحده، وحساب عميل تحت حساب غلط بيظهر
في الفحص ويتنقل بـ fix_partner_accounts --apply ويبان في الأصول المتداولة."""
import datetime
import io
from decimal import Decimal as D
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from apps.tenant.accounting import statements as st
from apps.tenant.accounting.models import Account, JournalEntry, JournalItem
from apps.tenant.accounting.partner_accounts import misplaced
from apps.tenant.accounting.statement_lines import defaults_missing
from apps.tenant.core.tests.factories import (account, build_world, login, make_invoice, make_partner, make_user)

TODAY = datetime.date.today()


def entry(lines):
    e = JournalEntry.objects.create(date=TODAY, reference=f'SS-{JournalEntry.objects.count()}', description='x')
    for acc, d, c in lines:
        JournalItem.objects.create(entry=e, account=acc, debit=D(str(d)), credit=D(str(c)))
    e.post()
    return e


class AlertTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.revenue = Account.objects.create(code='4950', name='إيراد من غير تصنيف', account_type=Account.REVENUE,
                                             parent=Account.objects.get(code='4000'))
        cls.asset = Account.objects.create(code='1950', name='أصل من غير تصنيف', account_type=Account.ASSET,
                                           parent=Account.objects.get(code='1000'))
        entry([(cls.w.treasury.account, 12, 0), (cls.revenue, 0, 12)])
        entry([(cls.asset, 5, 0), (cls.w.treasury.account, 0, 5)])

    def setUp(self):
        login(self.client, self.w.admin)

    def page(self, kind):
        return self.client.get(reverse('advanced_reports:statements') + f'?kind={kind}')

    def test_each_statement_alerts_its_own_accounts_only(self):
        income = self.page('income')
        self.assertEqual([a.code for a in income.context['unclassified']], ['4950'])
        self.assertContains(income, '1 حساب عليه حركة ومش متصنّف للقوايم — اعرضهم')
        self.assertContains(income, 'صنّفهم من دليل الحسابات')
        self.assertEqual(income.context['unclassified'][0].balance, D('12'))   # a revenue: its credit balance
        balance = self.page('balance')
        self.assertEqual([a.code for a in balance.context['unclassified']], ['1950'])
        trial = self.page('trial')
        self.assertEqual(sorted(a.code for a in trial.context['unclassified']), ['1950', '4950'])

    def test_the_default_classification_button(self):
        Account.objects.filter(code__in=('1100', '4100')).update(statement_line='')
        self.assertEqual(defaults_missing(), ['1100', '4100'])
        page = self.page('balance')
        self.assertContains(page, 'طبّق التصنيف الافتراضي')
        self.client.post(reverse('advanced_reports:statements_apply_defaults'), {'query': 'kind=balance'})
        self.assertEqual(defaults_missing(), [])
        self.assertEqual(Account.objects.get(code='1100').statement_line, 'CURRENT_ASSET')
        clerk = make_user(role='ACCOUNTANT', branch=self.w.branch, perms=('core.view_accounting_reports',))
        login(self.client, clerk)
        Account.objects.filter(code='1100').update(statement_line='')
        self.assertNotContains(self.page('income'), 'طبّق التصنيف الافتراضي')          # no change_account
        r = self.client.post(reverse('advanced_reports:statements_apply_defaults'), {'query': ''})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(defaults_missing(), ['1100'])

    def test_the_command_classifies_and_counts(self):
        Account.objects.filter(code__in=('2100', '5300')).update(statement_line='')
        out = io.StringIO()
        call_command('apply_statement_lines', stdout=out)
        self.assertIn('2 account(s) classified', out.getvalue())
        self.assertIn('with postings', out.getvalue())
        self.assertEqual(Account.objects.get(code='5300').statement_line, 'ADMIN')

    def test_after_migrate_a_failure_is_logged_and_the_classification_still_runs(self):
        from apps.tenant.accounting.apps import auto_populate_chart_of_accounts
        Account.objects.filter(code='3000').update(statement_line='')
        with mock.patch('apps.tenant.core.management.commands.setup_chart_of_accounts.setup_chart_of_accounts_data',
                        side_effect=RuntimeError('boom')), \
                self.assertLogs('apps.tenant.accounting.apps', level='ERROR') as logs:
            auto_populate_chart_of_accounts(sender=None)
        self.assertTrue(any('setup_chart_of_accounts failed' in line for line in logs.output))
        self.assertEqual(Account.objects.get(code='3000').statement_line, 'EQUITY')


class PartnerAccountsTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        make_invoice(cls.w, 'PURCHASE', lines=[(cls.w.product, 10, 5)], payment_type='CREDIT')
        cls.customer = make_partner('عميل الحساب الغلط', 'CUSTOMER')
        make_invoice(cls.w, lines=[(cls.w.product, 3, 10)], payment_type='CREDIT', partner=cls.customer)
        cls.customer.refresh_from_db()
        # an old chart: the customer's account under 1210 (fixed assets) — moved there by the data, not the screen
        acc = cls.customer.receivable_account
        Account.objects.filter(pk=acc.pk).update(parent=Account.objects.get(code='1210'))
        Account.objects.rebuild()

    def setUp(self):
        login(self.client, self.w.admin)

    def section_ids(self, data, key):
        return {l['account_id'] for l in data['lines'] if l.get('section') == key and l['kind'] == 'account'}

    def test_found_shown_and_moved_under_the_receivables_account(self):
        acc = Account.objects.get(pk=self.customer.receivable_account_id)
        self.assertEqual([m['account'] for m in misplaced()], [acc])
        self.assertIn(acc.pk, self.section_ids(st.statement_balance(TODAY), 'NON_CURRENT_ASSET'))
        self.assertContains(self.client.get(reverse('accounting:accounting_dashboard')),
                            'حسابات عملاء / موردين تحت حساب غلط')

        out = io.StringIO()
        call_command('fix_partner_accounts', '--dry-run', stdout=out)
        self.assertIn('هيتنقل تحت 1130', out.getvalue())
        self.assertEqual(Account.objects.get(pk=acc.pk).parent.code, '1210')         # a dry run moves nothing

        before = list(JournalItem.objects.filter(account=acc).values_list('id', 'debit', 'credit'))
        call_command('fix_partner_accounts', '--apply', stdout=io.StringIO())
        acc.refresh_from_db()
        self.assertEqual(acc.parent.code, '1130')
        self.assertEqual(misplaced(), [])
        self.assertEqual(list(JournalItem.objects.filter(account=acc).values_list('id', 'debit', 'credit')), before)
        balance = st.statement_balance(TODAY)
        self.assertIn(acc.pk, self.section_ids(balance, 'CURRENT_ASSET'))
        self.assertEqual(balance['balanced'], [True])


class ChartSetupKeepsGoingTests(TestCase):
    """An old line posted on a parent account (1100) refuses a new child under it: that one account is logged and
    skipped, the rest of the chart setup still runs."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_one_refused_account_never_stops_the_rest(self):
        from apps.tenant.core.management.commands.setup_chart_of_accounts import setup_chart_of_accounts_data
        e = JournalEntry.objects.create(date=TODAY, reference='OLD-ON-PARENT', description='قديم')
        JournalItem.objects.create(entry=e, account=Account.objects.get(code='1100'), debit=0, credit=D('64'))
        JournalItem.objects.create(entry=e, account=account('3100'), debit=D('64'), credit=0)
        JournalEntry.objects.filter(pk=e.pk).update(status='POSTED')       # as an old version posted it
        Account.objects.filter(code__in=('1146', '5306')).delete()
        with self.assertLogs('apps.tenant.core.management.commands.setup_chart_of_accounts', 'WARNING') as logs:
            setup_chart_of_accounts_data()
        self.assertTrue(any('1146' in line and 'عليه حركات' in line for line in logs.output))
        self.assertFalse(Account.objects.filter(code='1146').exists())
        self.assertTrue(Account.objects.filter(code='5306', parent__code='5300').exists())   # after it: made
