"""قائمة التدفقات النقدية من تصنيف الحسابات وربطها — never fixed code lists."""
import datetime
from decimal import Decimal as D

from django.test import TestCase

from apps.tenant.accounting.account_mapping import set_mapping
from apps.tenant.accounting.cash_flow import CUSTOMERS, PAYROLL, cash_flow
from apps.tenant.accounting.models import Account, JournalEntry, JournalItem
from apps.tenant.core.tests.factories import account, assertInventoryMatchesLedger, build_world

D0, D1 = datetime.date(2026, 1, 1), datetime.date(2026, 2, 10)
FEB = (datetime.date(2026, 2, 1), datetime.date(2026, 2, 28))


def entry(day, *lines):
    e = JournalEntry.objects.create(date=day, reference=f'CFL-{JournalEntry.objects.count()}', description='اختبار')
    for acc, dr, cr in lines:
        JournalItem.objects.create(entry=e, account=acc, debit=D(dr), credit=D(cr))
    e.post()
    return e


def groups(result):
    return {(s['key'], g['label']): g['net'] for s in result['sections'] for g in s['groups']}


class CashFlowByClassificationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.cash = cls.w.treasury.ensure_account()
        entry(D0, (cls.cash, '10000', '0'), (account('3100'), '0', '10000'))           # capital before the period

    def test_a_new_account_under_fixed_assets_is_investing_alone(self):
        vehicles = Account.objects.create(code='1240', name='سيارات نقل', account_type=Account.ASSET,
                                          parent=Account.objects.get(code='1200'))
        entry(D1, (vehicles, '3000', '0'), (self.cash, '0', '3000'))
        entry(D1, (self.cash, '500', '0'), (account('4100'), '0', '500'))
        r = cash_flow(*FEB)
        nets = {s['key']: s['net'] for s in r['sections']}
        self.assertEqual(nets, {'operating': D('500'), 'investing': D('-3000'), 'financing': D('0')})
        investing = next(s for s in r['sections'] if s['key'] == 'investing')
        self.assertEqual([a['code'] for g in investing['groups'] for a in g['accounts']], ['1240'])
        self.assertEqual((r['opening'], r['change'], r['closing']), (D('10000'), D('-2500'), D('7500')))
        self.assertTrue(r['balanced'])
        assertInventoryMatchesLedger(self)

    def test_a_new_long_term_liability_and_equity_are_financing(self):
        lease = Account.objects.create(code='2220', name='التزامات تأجير تمويلي', account_type=Account.LIABILITY,
                                       parent=Account.objects.get(code='2200'))
        entry(D1, (self.cash, '2000', '0'), (lease, '0', '2000'))
        entry(D1, (account('3410'), '300', '0'), (self.cash, '0', '300'))
        r = cash_flow(*FEB)
        self.assertEqual({s['key']: s['net'] for s in r['sections']}['financing'], D('1700'))
        self.assertTrue(r['balanced'])
        assertInventoryMatchesLedger(self)

    def test_the_operating_groups_follow_the_mapping(self):
        """Salaries mapped to a new expense account: still «المرتبات»; a customer's own account: the customers."""
        wages = Account.objects.create(code='5216', name='أجور يومية', account_type=Account.EXPENSE,
                                       parent=Account.objects.get(code='5200'))
        set_mapping('5210', wages)
        entry(D1, (wages, '800', '0'), (self.cash, '0', '800'))
        receivable = self.w.customer.receivable_account
        entry(D1, (self.cash, '450', '0'), (receivable, '0', '450'))
        g = groups(cash_flow(*FEB))
        self.assertEqual(g[('operating', PAYROLL)], D('-800'))
        self.assertEqual(g[('operating', CUSTOMERS)], D('450'))
        assertInventoryMatchesLedger(self)
