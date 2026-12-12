"""System accounts come from the mapping (ربط الحسابات), never from a fixed code; a missing one is made from the
default chart's own definition (setup_chart_of_accounts.CHART) — one place."""
import io
import re
from decimal import Decimal as D
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase

from apps.tenant.accounting.account_mapping import set_mapping
from apps.tenant.accounting.models import Account, JournalEntry, JournalItem
from apps.tenant.core.management.commands.setup_chart_of_accounts import CHART, chart_entry, ensure_system_account
from apps.tenant.core.tests.factories import assertInventoryMatchesLedger, build_world, make_invoice
from apps.tenant.inventory.stock_value import inventory_ledger_balance, stock_on_hand_value

APPS = Path(__file__).resolve().parents[2]
# where a lookup by a literal code belongs: the chart's own setup, the mapping, the demo data
ALLOWED = ('setup_chart_of_accounts.py', 'account_mapping.py', 'demo_data.py')
BY_CODE = re.compile(r"Account\.objects\.(filter|get)\(code='")


class NoLookupByCodeTests(TestCase):
    def test_no_system_account_by_its_literal_code(self):
        offenders = []
        for path in APPS.rglob('*.py'):
            parts = path.parts
            if 'tests' in parts or 'migrations' in parts or path.name.startswith('test_') or path.name in ALLOWED:
                continue
            for n, line in enumerate(path.read_text(encoding='utf-8').splitlines(), start=1):
                if BY_CODE.search(line):
                    offenders.append(f'{path.relative_to(APPS)}:{n}')
        self.assertEqual(offenders, [], 'use journal_service.find_system_account / _get_system_account '
                                         '(the mapping first) or ensure_system_account')


class EnsureSystemAccountTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_a_missing_account_is_made_from_the_chart(self):
        from apps.tenant.accounting.models import Cheque
        Account.objects.filter(code='1185').delete()
        acc = Cheque.get_under_collection_account()
        code, name, account_type, parent, *_ = chart_entry('1185')
        self.assertEqual((acc.code, acc.name, acc.account_type, acc.parent.code), (code, name, account_type, parent))

    def test_a_mapped_operation_never_makes_its_default(self):
        target = Account.objects.create(code='1186', name='شيكات تحت التحصيل - بنك', account_type=Account.ASSET,
                                        parent=Account.objects.get(code='1100'))
        Account.objects.filter(code='1185').delete()
        set_mapping('1185', target)
        self.assertEqual(ensure_system_account('1185'), target)
        self.assertFalse(Account.objects.filter(code='1185').exists())

    def test_an_inactive_one_is_reactivated_and_unknown_codes_refused(self):
        Account.objects.filter(code='4240').update(is_active=False)
        self.assertTrue(ensure_system_account('4240').is_active)
        with self.assertRaises(ValueError):
            ensure_system_account('9999')

    def test_every_chart_row_has_its_parent_in_the_chart(self):
        codes = {row[0] for row in CHART}
        self.assertTrue(all(row[3] is None or row[3] in codes for row in CHART))


class InventoryMappedTests(TestCase):
    """The inventory operation mapped to another account: sales and purchases post to it, and the ledger checks
    compare the stock with it."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.store = Account.objects.create(code='1141', name='مخزون البضاعة - مربوط', account_type=Account.ASSET,
                                           parent=Account.objects.get(code='1100'))
        set_mapping('1140', cls.store)

    def test_postings_and_checks_follow_the_mapping(self):
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 10, 4)], payment_type='CREDIT')
        make_invoice(self.w, 'SALE', lines=[(self.w.product, 3, 10)], payment_type='CREDIT')
        posted = JournalItem.objects.filter(entry__status=JournalEntry.POSTED)
        moved = posted.filter(account=self.store)
        self.assertEqual(sum((i.debit - i.credit for i in moved), D('0')), D('28'))        # 40 in, 12 out
        self.assertFalse(posted.filter(account__code='1140').exists())
        self.assertEqual(inventory_ledger_balance(), stock_on_hand_value())
        out = io.StringIO()
        call_command('inventory_ledger_check', stdout=out)
        self.assertIn('0.00', out.getvalue().split('الفارق الإجمالي:')[1].splitlines()[0])
        from apps.tenant.accounting.periods import inventory_gap
        self.assertEqual(inventory_gap()[2], D('0'))
        assertInventoryMatchesLedger(self)
