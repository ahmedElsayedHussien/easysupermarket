"""المحرك المركزي للضرايب — المرحلة 1: قايمة أنواع الضرايب المفتوحة، والصنف والطرف «خاضع للضريبة»، والخصم والإضافة
الافتراضي للطرف (وفاتورة الشراء بتبدأ بيه)."""
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from apps.tenant.accounting.models import TaxType
from apps.tenant.core.tests.factories import build_world, login, make_partner, make_product, make_user


def vat():
    return TaxType.objects.get(code='VAT')


def wht(rate):
    return TaxType.objects.get(kind=TaxType.DEDUCT, rate=D(rate))


class SeedTests(TestCase):

    def setUp(self):
        from apps.tenant.accounting.taxes import ensure_default_tax_types
        ensure_default_tax_types()                       # the migration's seed (a truncated test db may lack it)

    def test_the_list_is_seeded(self):
        self.assertEqual((vat().name, vat().kind, vat().rate, vat().is_active, vat().eta_subtype),
                         ('قيمة مضافة 14%', TaxType.ADD, D('14'), True, 'V009'))
        self.assertEqual([(t.rate, t.is_active, t.eta_subtype) for t in
                          TaxType.objects.filter(kind=TaxType.DEDUCT).order_by('sequence')],
                         [(D('1'), True, 'W002'), (D('3'), False, 'W004'), (D('5'), False, 'W010')])
        self.assertIn('توريدات', wht('1').name)

    def test_the_migration_fixes_only_the_old_wrong_codes(self):
        import importlib
        from django.apps import apps
        fix = importlib.import_module('apps.tenant.accounting.migrations.0057_fix_wht_subtypes').fix
        TaxType.objects.filter(pk=wht('1').pk).update(eta_subtype='W010')        # the old wrong seed
        TaxType.objects.filter(pk=wht('3').pk).update(eta_subtype='W002')
        TaxType.objects.filter(pk=wht('5').pk).update(eta_subtype='W006')        # changed by hand: left alone
        fix(apps, None)
        self.assertEqual([wht(r).eta_subtype for r in ('1', '3', '5')], ['W002', 'W004', 'W006'])
        TaxType.objects.filter(pk=wht('5').pk).update(eta_subtype='W003')
        fix(apps, None)                                                           # twice: no harm
        self.assertEqual([wht(r).eta_subtype for r in ('1', '3', '5')], ['W002', 'W004', 'W010'])
        self.assertEqual(vat().eta_subtype, 'V009')

    def test_a_blank_sub_type_comes_from_the_e_invoice_settings(self):
        from apps.tenant.einvoicing.models import TaxIntegrationSettings
        t = wht('1')
        t.eta_subtype = ''
        self.assertEqual(t.effective_eta_subtype, 'W010')
        TaxIntegrationSettings.objects.update_or_create(id=1, defaults=dict(
            client_id='cid', client_secret='sec', company_id='123456789', taxpayer_activity_code='4711',
            wht_subtype='W002'))
        self.assertEqual(t.effective_eta_subtype, 'W002')


class ProductTaxTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_a_taxable_product_shows_the_active_added_taxes(self):
        from apps.tenant.accounting.taxes import product_vat_subtype
        p = make_product(self.w.category, 'خاضع', is_taxable=True)
        self.assertEqual((p.add_rate, product_vat_subtype(p)), (D('14'), 'V009'))
        TaxType.objects.create(name='جدول 5%', kind=TaxType.ADD, rate=D('5'), sales_account_code='2130',
                               purchase_account_code='1190', eta_type='T1', eta_subtype='V001', sequence=5)
        self.assertEqual(p.add_rate, D('19'))                          # every active «تُضاف» on the same base

    def test_a_product_not_taxable_is_zero_and_v003(self):
        from apps.tenant.accounting.taxes import product_vat_subtype
        p = make_product(self.w.category, 'معفي', is_taxable=False)
        self.assertEqual((p.add_rate, product_vat_subtype(p)), (D('0'), 'V003'))

    def test_a_new_rate_applies_to_new_invoices_only(self):
        from apps.tenant.core.tests.factories import make_invoice
        from apps.tenant.invoicing.office_sale import save_office_sale
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 10, 4)], payment_type='CREDIT')
        user = make_user(role='ACCOUNTANT', branch=self.w.branch, perms=('invoicing.add_office_sale',))
        data = {'partner_id': self.w.customer.pk, 'warehouse_id': self.w.warehouse.pk, 'payment': 'CREDIT',
                'lines': [{'product_id': self.w.product.pk, 'qty': '1'}]}
        old = save_office_sale(data, user)
        self.assertEqual(old.lines.get().add_rate, D('14'))
        TaxType.objects.filter(pk=vat().pk).update(rate=D('10'))
        new = save_office_sale(data, user)
        self.assertEqual(new.lines.get().add_rate, D('10'))
        self.assertEqual(old.lines.get().add_rate, D('14'))


class TaxTypesScreenTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        self.manager = make_user(role='MANAGER', branch=self.w.branch, perms=('accounting.manage_taxes',))
        login(self.client, self.manager)

    def save(self, **data):
        base = {'action': 'save', 'kind': TaxType.DEDUCT, 'rate': '2', 'sales_account_code': '1155',
                'purchase_account_code': '2120', 'eta_type': 'T4', 'eta_subtype': 'W004'}
        return self.client.post(reverse('accounting:tax_types'), {**base, **data}, follow=True)

    def test_add_then_it_is_a_choice_stop_it_and_it_is_not_old_invoices_unchanged(self):
        from apps.tenant.accounting.taxes import active_types
        from apps.tenant.core.models import AuditLog
        self.save(name='خصم وإضافة - نقل 2%')
        t = TaxType.objects.get(name='خصم وإضافة - نقل 2%')
        self.assertTrue(AuditLog.objects.filter(object_id=str(t.pk), action='CREATE', content_type__model='taxtype').exists())
        self.assertIn(t, active_types(TaxType.DEDUCT))
        from apps.tenant.invoicing.models import Invoice
        login(self.client, self.w.admin)                                     # the purchase screen
        r = self.client.get(reverse('invoicing:purchase_invoice'))
        self.assertIn(t, list(r.context['deduct_taxes']))
        self.client.post(reverse('invoicing:purchase_invoice'), {
            'invoice_type': 'PURCHASE', 'supplier_id': self.w.supplier.id, 'warehouse_id': self.w.warehouse.id,
            'branch_id': self.w.branch.id, 'payment_type': 'CREDIT', 'deduct_tax_id': str(t.pk),
            'product_id[]': [self.w.product.id], 'quantity[]': ['10'], 'price[]': ['10'], 'uom_id[]': [''],
            'expiry_date[]': ['']})
        old = Invoice.objects.get(invoice_type=Invoice.PURCHASE)
        self.assertEqual(old.lines.get().deduct_rate, D('2'))
        login(self.client, self.manager)
        self.client.post(reverse('accounting:tax_types'), {'action': 'toggle', 'pk': t.pk})
        self.assertFalse(TaxType.objects.get(pk=t.pk).is_active)
        self.assertNotIn(t, active_types(TaxType.DEDUCT))
        login(self.client, self.w.admin)
        r = self.client.get(reverse('invoicing:purchase_invoice'))
        self.assertNotIn(t, list(r.context['deduct_taxes']))
        self.assertEqual(old.lines.get().deduct_rate, D('2'))                    # the old invoice as it was

    def test_an_added_tax_must_be_t1_a_deducted_t4_with_a_sub_type(self):
        from django.core.exceptions import ValidationError
        self.save(name='جدول 5%', kind=TaxType.ADD, rate='5', sales_account_code='2130', purchase_account_code='1190',
                  eta_type='T2', eta_subtype='Tbl01')
        self.assertFalse(TaxType.objects.filter(name='جدول 5%').exists())          # refused on the screen
        self.save(name='خصم بلا كود', eta_subtype='')
        self.assertFalse(TaxType.objects.filter(name='خصم بلا كود').exists())      # the sub-type is required
        self.save(name='خصم T1', eta_type='T1')
        self.assertFalse(TaxType.objects.filter(name='خصم T1').exists())           # a deducted tax is T4
        with self.assertRaises(ValidationError):                                    # and on the model itself
            TaxType.objects.create(name='جدول', kind=TaxType.ADD, rate=D('5'), sales_account_code='2130',
                                   purchase_account_code='1190', eta_type='T2', eta_subtype='Tbl01')
        self.save(name='خصم بكود غلط', eta_subtype='V009')
        self.assertFalse(TaxType.objects.filter(name='خصم بكود غلط').exists())     # a T4 sub-type is W..
        r = self.save(name='مضافة بكود خصم', kind=TaxType.ADD, rate='2', sales_account_code='2130',
                      purchase_account_code='1190', eta_type='T1', eta_subtype='W001')
        self.assertContains(r, 'مش من أكواد T1')
        self.assertFalse(TaxType.objects.filter(name='مضافة بكود خصم').exists())
        with self.assertRaises(ValidationError):
            TaxType.objects.create(name='مضافة W001', kind=TaxType.ADD, rate=D('2'), sales_account_code='2130',
                                   purchase_account_code='1190', eta_type='T1', eta_subtype='W001')
        r = self.client.get(reverse('accounting:tax_types'))
        self.assertContains(r, 'data-eta="T4"')
        self.assertContains(r, 'W016')
        self.save(name='رسم 2%', kind=TaxType.ADD, rate='2', sales_account_code='2130', purchase_account_code='1190',
                  eta_type='T1', eta_subtype='V001')
        self.assertTrue(TaxType.objects.filter(name='رسم 2%', eta_type='T1').exists())

    def test_a_bad_rate_is_refused_and_a_used_type_is_not_deleted(self):
        r = self.save(name='غلط', rate='150')
        self.assertContains(r, 'بين 0 و 100')
        self.assertFalse(TaxType.objects.filter(name='غلط').exists())
        make_partner('مورد', 'SUPPLIER', default_deduct_tax=wht('1'))
        r = self.client.post(reverse('accounting:tax_types'), {'action': 'delete', 'pk': wht('1').pk}, follow=True)
        self.assertContains(r, 'مستخدمة')
        self.assertTrue(TaxType.objects.filter(pk=wht('1').pk).exists())
        r = self.client.post(reverse('accounting:tax_types'), {'action': 'delete', 'pk': wht('5').pk}, follow=True)
        self.assertFalse(TaxType.objects.filter(rate=D('5'), kind=TaxType.DEDUCT).exists())     # never used: deleted

    def test_without_the_permission_no_access_and_it_is_the_managers(self):
        from apps.tenant.core.permission_catalog import ALL_PERMS, ROLE_DEFAULTS
        login(self.client, make_user(role='ACCOUNTANT', branch=self.w.branch))
        self.save(name='من غير صلاحية')
        self.assertFalse(TaxType.objects.filter(name='من غير صلاحية').exists())
        self.assertIn('accounting.manage_taxes', ALL_PERMS)
        self.assertIn('accounting.manage_taxes', ROLE_DEFAULTS['MANAGER'])
        self.assertNotIn('accounting.manage_taxes', ROLE_DEFAULTS['ACCOUNTANT'])


class PurchaseDeductTaxTests(TestCase):
    """A supplier whose default is 3%: the purchase screen starts with it; changed to 1% it is saved at 1%; a
    stopped / not «تُخصم» choice is refused."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        TaxType.objects.filter(pk=wht('3').pk).update(is_active=True)
        self.supplier = make_partner('مورد خدمات', 'SUPPLIER', default_deduct_tax=wht('3'))
        login(self.client, self.w.admin)

    def buy(self, deduct):
        return self.client.post(reverse('invoicing:purchase_invoice'), {
            'invoice_type': 'PURCHASE', 'supplier_id': self.supplier.id, 'warehouse_id': self.w.warehouse.id,
            'branch_id': self.w.branch.id, 'payment_type': 'CREDIT', 'deduct_tax_id': deduct,
            'product_id[]': [self.w.product.id], 'quantity[]': ['10'], 'price[]': ['10'], 'uom_id[]': [''],
            'expiry_date[]': ['']}, follow=True)

    def test_the_screen_starts_with_the_suppliers_default(self):
        r = self.client.get(reverse('invoicing:purchase_invoice'))
        self.assertContains(r, f'data-default-deduct="{wht("3").pk}"')

    def test_changed_to_one_percent_it_is_saved(self):
        from apps.tenant.invoicing.models import Invoice
        self.buy(str(wht('1').pk))
        inv = Invoice.objects.get(invoice_type=Invoice.PURCHASE, partner=self.supplier)
        self.assertEqual((inv.lines.get().deduct_rate, inv.wht_amount), (D('1'), D('1.00')))

    def test_a_stopped_or_added_tax_is_refused(self):
        from apps.tenant.invoicing.models import Invoice
        TaxType.objects.filter(pk=wht('5').pk).update(is_active=False)
        self.assertContains(self.buy(str(wht('5').pk)), 'مش ضريبة «تُخصم» مفعّلة')
        self.assertContains(self.buy(str(vat().pk)), 'مش ضريبة «تُخصم» مفعّلة')
        self.assertFalse(Invoice.objects.filter(invoice_type=Invoice.PURCHASE, partner=self.supplier).exists())


class CardsTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_the_product_form_has_the_switch(self):
        from apps.tenant.inventory.forms import ProductForm
        fields = ProductForm().fields
        self.assertIn('is_taxable', fields)
        self.assertNotIn('tax_rate', fields)

    def test_the_partner_card_offers_active_deduct_taxes_only(self):
        login(self.client, self.w.admin)
        r = self.client.get(reverse('partners:partner_edit', args=[self.w.supplier.pk]))
        self.assertIn(wht('1'), list(r.context['deduct_taxes']))
        self.assertNotIn(wht('5'), list(r.context['deduct_taxes']))
