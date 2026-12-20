"""reset_demo / demo_data: the guards refuse before any backup or drop; the demo data with three months of movements
passes the five checks (the balance sheet balances, the stock = 1140, the tax report = the books, every account with
postings classified, no stock value alert)."""
import io
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase, override_settings

from apps.public.tenants.models import Tenant
from apps.tenant.core import demo_data
from apps.tenant.core.management.commands.reset_demo import Command

DEV = {'DEBUG': True, 'ALLOW_DEMO_RESET': True}


class ResetDemoGuardsTests(TestCase):
    """Every refusal comes before the backup and the drop."""

    def setUp(self):
        # the test company is marked as a demo, so each test reaches the guard it is about (rolled back after the test)
        Tenant.objects.filter(schema_name=connection.schema_name).update(is_demo=True)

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

    def test_refused_for_a_company_not_marked_as_a_demo(self):
        Tenant.objects.filter(schema_name=connection.schema_name).update(is_demo=False)
        self.assertIn('مش متعلّمة تجريبية', self.run_it())

    def test_mark_demo_marks_and_unmarks(self):
        schema = connection.schema_name
        call_command('mark_demo', schema=schema, off=True, stdout=io.StringIO())
        self.assertFalse(Tenant.objects.get(schema_name=schema).is_demo)
        call_command('mark_demo', schema=schema, stdout=io.StringIO())
        self.assertTrue(Tenant.objects.get(schema_name=schema).is_demo)
        with self.assertRaises(CommandError):
            call_command('mark_demo', schema='public', stdout=io.StringIO())

    def test_refused_when_the_confirmation_does_not_match(self):
        self.assertIn('التأكيد', self.run_it(answer='wrong', yes=False))


class DemoDataTests(TestCase):

    def test_the_demo_with_transactions_passes_the_five_checks(self):
        lines = []
        summary = demo_data.setup_demo_data(with_transactions=True, log=lines.append, activity='custom')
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

    def made(self, activity):
        summary = demo_data.setup_demo_data(with_transactions=True, log=lambda *a: None, activity=activity)
        failed = [c for c in demo_data.run_checks() if not c['ok']]
        self.assertEqual(failed, [], activity)
        return summary

    def test_the_default_activity_makes_the_data_of_its_modules_only(self):
        from apps.tenant.accounting.models import Cheque
        from apps.tenant.core.modules import company_state
        from apps.tenant.invoicing.models import SalesRep
        from apps.tenant.maintenance.models import MaintenanceTicket
        from apps.tenant.pricing.models import Promotion
        from apps.tenant.rentals.models import Rental
        summary = self.made('supermarket')
        self.assertEqual(company_state().activity, 'supermarket')
        self.assertGreater(summary['counts']['ورديات'], 0)
        self.assertGreater(Cheque.objects.count(), 0)
        for model in (SalesRep, MaintenanceTicket, Promotion, Rental):
            self.assertFalse(model.objects.exists(), model)
        self.assertNotIn('rep1', summary['users'])

    def test_an_activity_without_pos_reps_or_branches(self):
        from apps.tenant.core.models import Branch
        from apps.tenant.invoicing.models import POSSession
        from apps.tenant.rentals.models import Rental
        self.made('rental')
        self.assertEqual(Branch.objects.count(), 1)
        self.assertFalse(POSSession.objects.exists())
        self.assertTrue(Rental.objects.exists())
