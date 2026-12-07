"""المحرك المركزي للضرايب — المرحلة 1: أنواع الضرايب، والصنف والعميل «خاضع للضريبة»."""
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from apps.tenant.accounting.models import TaxType
from apps.tenant.core.tests.factories import build_world, login, make_product, make_user


class TaxTypeSeedTests(TestCase):

    def test_the_two_taxes_are_seeded_at_the_programs_rates(self):
        vat, wht = TaxType.objects.get(code='VAT'), TaxType.objects.get(code='WHT')
        self.assertEqual((vat.kind, vat.rate, vat.sales_account_code, vat.purchase_account_code, vat.eta_type),
                         (TaxType.ADD, D('14'), '2130', '1190', 'T1'))
        self.assertEqual((wht.kind, wht.rate, wht.sales_account_code, wht.purchase_account_code, wht.eta_type),
                         (TaxType.DEDUCT, D('1'), '1155', '2120', 'T4'))

    def test_the_withholding_sub_type_comes_from_the_e_invoice_settings(self):
        from apps.tenant.einvoicing.models import TaxIntegrationSettings
        wht = TaxType.objects.get(code='WHT')
        self.assertEqual(wht.effective_eta_subtype, 'W010')                  # the settings' default
        TaxIntegrationSettings.objects.update_or_create(id=1, defaults=dict(
            client_id='cid', client_secret='sec', company_id='123456789', taxpayer_activity_code='4711',
            wht_subtype='W002'))
        self.assertEqual(wht.effective_eta_subtype, 'W002')


class ProductTaxTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_a_taxable_product_reads_the_settings_rates(self):
        p = make_product(self.w.category, 'خاضع', is_taxable=True)
        self.assertEqual((p.tax_rate, p.withholding_tax_rate, p.eta_tax_subtype), (D('14'), D('1'), 'V009'))

    def test_a_product_not_taxable_is_zero_and_v003(self):
        p = make_product(self.w.category, 'معفي', is_taxable=False)
        self.assertEqual((p.tax_rate, p.withholding_tax_rate, p.eta_tax_subtype), (D('0'), D('0'), 'V003'))

    def test_an_inactive_type_counts_zero(self):
        TaxType.objects.filter(code='WHT').update(is_active=False)
        self.assertEqual(make_product(self.w.category, 'خاضع 2').withholding_tax_rate, D('0'))

    def test_a_new_rate_applies_to_new_invoices_only(self):
        from apps.tenant.core.tests.factories import make_invoice
        from apps.tenant.invoicing.office_sale import save_office_sale
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 10, 4)], payment_type='CREDIT')
        user = make_user(role='ACCOUNTANT', branch=self.w.branch, perms=('invoicing.add_office_sale',))
        data = {'partner_id': self.w.customer.pk, 'warehouse_id': self.w.warehouse.pk, 'payment': 'CREDIT',
                'lines': [{'product_id': self.w.product.pk, 'qty': '1'}]}
        old = save_office_sale(data, user)
        self.assertEqual(old.lines.get().tax_rate, D('14'))
        TaxType.objects.filter(code='VAT').update(rate=D('10'))
        new = save_office_sale(data, user)
        self.assertEqual(new.lines.get().tax_rate, D('10'))                   # the new rate on the new invoice
        self.assertEqual(old.lines.get().tax_rate, D('14'))                   # the old one keeps its saved rate


class TaxTypesScreenTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def post(self, rate='12'):
        vat, wht = TaxType.objects.get(code='VAT'), TaxType.objects.get(code='WHT')
        return self.client.post(reverse('accounting:tax_types'), {
            f'active_{vat.pk}': 'on', f'rate_{vat.pk}': rate, f'sales_{vat.pk}': '2130', f'purchase_{vat.pk}': '1190',
            f'active_{wht.pk}': 'on', f'rate_{wht.pk}': '1', f'sales_{wht.pk}': '1155', f'purchase_{wht.pk}': '2120',
        }, follow=True)

    def test_the_manager_edits_it_and_it_is_logged(self):
        from apps.tenant.core.models import AuditLog
        manager = make_user(role='MANAGER', branch=self.w.branch, perms=('accounting.manage_taxes',))
        login(self.client, manager)
        self.assertContains(self.client.get(reverse('accounting:tax_types')), 'أنواع الضرايب')
        self.post('12')
        vat = TaxType.objects.get(code='VAT')
        self.assertEqual(vat.rate, D('12'))
        self.assertTrue(AuditLog.objects.filter(object_id=str(vat.pk), action='UPDATE',
                                                content_type__model='taxtype').exists())
        r = self.post('150')
        self.assertContains(r, 'بين 0 و 100')
        self.assertEqual(TaxType.objects.get(code='VAT').rate, D('12'))

    def test_without_the_permission_no_access(self):
        login(self.client, make_user(role='ACCOUNTANT', branch=self.w.branch))
        self.post('5')
        self.assertEqual(TaxType.objects.get(code='VAT').rate, D('14'))

    def test_the_permission_is_the_managers(self):
        from apps.tenant.core.permission_catalog import ALL_PERMS, ROLE_DEFAULTS
        self.assertIn('accounting.manage_taxes', ALL_PERMS)
        self.assertIn('accounting.manage_taxes', ROLE_DEFAULTS['MANAGER'])
        self.assertNotIn('accounting.manage_taxes', ROLE_DEFAULTS['ACCOUNTANT'])


class TaxableCardsTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_the_product_form_has_the_switch(self):
        from apps.tenant.inventory.forms import ProductForm
        fields = ProductForm().fields
        self.assertIn('is_taxable', fields)
        self.assertNotIn('tax_rate', fields)
