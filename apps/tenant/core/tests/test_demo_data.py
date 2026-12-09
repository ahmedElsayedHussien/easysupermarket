"""reset_demo / demo_data: the guards refuse before any backup or drop; the demo data with three months of movements
passes the five checks (the balance sheet balances, the stock = 1140, the tax report = the books, every account with
postings classified, no stock value alert)."""
import io
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase, override_settings

from apps.tenant.core import demo_data
from apps.tenant.core.management.commands.reset_demo import Command

DEV = {'DEBUG': True, 'ALLOW_DEMO_RESET': True}


class ResetDemoGuardsTests(TestCase):
    """Every refusal comes before the backup and the drop."""

    def run_it(self, schema=None, answer=None, yes=True, **settings):
        schema = schema or connection.schema_name
        with override_settings(**{**DEV, **settings}), \
                mock.patch.object(Command, '_backup') as backup, mock.patch.object(Command, '_recreate') as drop, \
                mock.patch('builtins.input', return_value=answer or ''):
            with self.assertRaises(CommandError) as refused:
                call_command('reset_demo', schema=schema, yes=yes, stdout=io.StringIO())
        self.assertFalse(backup.called)
        self.assertFalse(drop.called)
        return str(refused.exception)

    def test_refused_without_debug(self):
        self.assertIn('DEBUG', self.run_it(DEBUG=False))

    def test_refused_without_the_setting(self):
        self.assertIn('ALLOW_DEMO_RESET', self.run_it(ALLOW_DEMO_RESET=False))

    def test_refused_on_public(self):
        self.assertIn('public', self.run_it(schema='public'))

    def test_refused_for_a_schema_without_a_company(self):
        self.assertIn('مفيش شركة', self.run_it(schema='no_such_company'))

    def test_refused_when_the_confirmation_does_not_match(self):
        self.assertIn('التأكيد', self.run_it(answer='wrong', yes=False))


class DemoDataTests(TestCase):

    def test_the_demo_with_transactions_passes_the_five_checks(self):
        lines = []
        summary = demo_data.setup_demo_data(with_transactions=True, log=lines.append)
        checks = demo_data.run_checks()
        failed = [c for c in checks if not c['ok']]
        self.assertEqual(failed, [], checks)
        self.assertEqual(len(checks), 5)
        counts = summary['counts']
        for label in ('فواتير شراء', 'فواتير بيع مكتب', 'فواتير نقطة بيع', 'ورديات', 'فواتير المندوب', 'مرتجعات بيع',
                      'مرتجعات شراء', 'فواتير ملغية', 'سندات', 'شيكات', 'مصروفات', 'تحويلات مخزنية', 'جرد',
                      'تسويات تالف', 'تذاكر صيانة', 'عقود إيجار', 'مرتبات', 'فواتير إلكترونية في المحاكاة'):
            self.assertGreater(counts.get(label, 0), 0, label)
        self.assertEqual(summary['users'], ['accountant', 'admin', 'cashier1', 'cashier2', 'manager', 'rep1'])
