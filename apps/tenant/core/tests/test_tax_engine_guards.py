"""المحرك المركزي للضرايب — المرحلة 5: حراس إن مفيش حساب ضريبة ولا كتابة لملخصها برّه المحرك."""
import pathlib
import re

from django.conf import settings
from django.test import SimpleTestCase

APPS = pathlib.Path(settings.BASE_DIR) / 'apps'


def source_files():
    for path in APPS.rglob('*.py'):
        rel = path.relative_to(APPS).as_posix()
        if '/migrations/' in rel or '/tests/' in rel or path.name.startswith('test') or path.name == 'tests.py':
            continue
        yield rel, path.read_text(encoding='utf-8')


class TaxEngineGuardTests(SimpleTestCase):

    def test_only_line_taxes_writes_the_tax_summary(self):
        """tax_amount / wht_amount of Invoice / InvoiceLine / Quotation / QuotationLine are written by
        line_taxes.write_summary only (other models' own fields — the payroll's — are not these)."""
        assign = re.compile(r'\b(tax_amount|wht_amount)\s*=(?!=)(?!\s*(MoneyField\(|models\.))')
        listed = re.compile(r"update_fields\s*=\s*\[[^\]]*'(tax_amount|wht_amount)'")
        allowed = {'tenant/invoicing/line_taxes.py',
                   'tenant/hr/payroll_payments.py'}            # the payroll payment's own tax_amount: another model
        found = []
        for rel, text in source_files():
            if rel in allowed:
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if assign.search(line) or listed.search(line):
                    found.append(f'{rel}:{n}: {line.strip()}')
        self.assertEqual(found, [], 'the tax summary written outside line_taxes.write_summary')

    def test_only_line_taxes_writes_the_vat_of_a_ticket_or_a_contract(self):
        """A maintenance ticket's / a rental contract's vat_amount is its service document's — written by
        line_taxes.write_service_summary only."""
        writes = re.compile(r'vat_amount\s*=(?!=)(?!\s*models\.)')
        found = [f'{rel}:{n}: {line.strip()}' for rel, text in source_files()
                 if rel.startswith(('tenant/maintenance/', 'tenant/rentals/'))
                 for n, line in enumerate(text.splitlines(), 1) if writes.search(line)]
        self.assertEqual(found, [], 'vat_amount written outside line_taxes.write_service_summary')

    def test_no_tax_is_computed_outside_the_engine(self):
        """A rate divided by 100 is the engine's (accounting.taxes.tax_at_rate) — or the ETA's own official formula,
        or not a tax at all (payroll, commission, depreciation)."""
        pattern = re.compile(r"rate[^\n]{0,30}/\s*(Decimal\(['\"]100|100)")
        allowed = {'tenant/accounting/taxes.py',              # the engine
                   'tenant/einvoicing/services.py',           # the ETA's q5 formula over the tax lines' rates
                   'tenant/einvoicing/simulator.py',          # checks a document by the ETA's own equations
                   'tenant/hr/payroll_tax.py', 'tenant/invoicing/rep_services.py',
                   'tenant/accounting/models.py'}             # income tax / insurance, commission, depreciation
        found = [f'{rel}:{n}: {line.strip()}' for rel, text in source_files() if rel not in allowed
                 for n, line in enumerate(text.splitlines(), 1) if pattern.search(line)]
        self.assertEqual(found, [], 'a tax computed outside the engine')

    def test_the_old_single_rate_fields_are_gone(self):
        from apps.tenant.core.models import SystemSetting
        from apps.tenant.inventory.models import Product
        from apps.tenant.invoicing.models import Invoice, InvoiceLine, Quotation, QuotationLine
        from apps.tenant.maintenance.models import MaintenanceTicket
        from apps.tenant.partners.models import Partner
        from apps.tenant.rentals.models import Rental
        gone = {Invoice: ('vat_percentage', 'wht_percentage'), Quotation: ('vat_percentage', 'wht_percentage'),
                InvoiceLine: ('tax_rate', 'wht_rate'), QuotationLine: ('tax_rate', 'wht_rate'),
                Partner: ('vat_rate', 'wht_rate', 'subject_to_vat', 'subject_to_withholding_tax'),
                MaintenanceTicket: ('vat_rate',), Rental: ('vat_rate',),
                SystemSetting: ('apply_vat_by_default', 'services_vat_rate'),
                Product: ('tax_rate', 'withholding_tax_rate', 'eta_tax_subtype')}
        for model, names in gone.items():
            for name in names:
                self.assertFalse(hasattr(model, name), f'{model.__name__}.{name}')
