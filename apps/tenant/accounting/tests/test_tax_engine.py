"""المحرك المركزي للضرايب — المرحلة 2: compute_line_taxes. قاعدة واحدة: ضرايب «تُضاف» = الصنف خاضع AND الطرف خاضع
(والـ POS: الكاشير يقدر يشيلها بس)، و«تُخصم» واحدة (افتراضي الطرف، أو المختارة، ومفيش في الـ POS إلا لو اتبعتت)."""
from decimal import Decimal as D

from django.test import TestCase

from apps.tenant.accounting.models import TaxType
from apps.tenant.accounting.taxes import compute_line_taxes, rates_of
from apps.tenant.core.tests.factories import build_world, make_partner, make_product


def deduct(rate):
    return TaxType.objects.get(kind=TaxType.DEDUCT, rate=D(rate))


class EngineTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.taxable = make_product(cls.w.category, 'خاضع', is_taxable=True)
        cls.exempt = make_product(cls.w.category, 'معفي', is_taxable=False)
        cls.client_ = make_partner('عميل خاضع', 'CUSTOMER', is_taxable=True)
        cls.plain = make_partner('عميل مش خاضع', 'CUSTOMER', is_taxable=False)
        cls.supplier = make_partner('مورد خاضع', 'SUPPLIER', is_taxable=True, default_deduct_tax=deduct('1'))

    def rows(self, product, partner, doc='SALE', net='100', **kw):
        return compute_line_taxes(product, partner, doc, D(net), **kw)

    def test_both_taxable_get_the_added_tax_with_its_amount_and_sales_account(self):
        [r] = self.rows(self.taxable, self.client_)
        self.assertEqual((r.kind, r.rate, r.base, r.amount, r.account_code, r.eta_type, r.eta_subtype),
                         ('ADD', D('14'), D('100.00'), D('14.00'), '2130', 'T1', 'V009'))

    def test_a_product_or_a_partner_not_taxable_gets_nothing(self):
        self.assertEqual(self.rows(self.exempt, self.client_), [])
        self.assertEqual(self.rows(self.taxable, self.plain), [])
        self.assertEqual(self.rows(self.exempt, self.client_, pos_vat_choice=True), [])

    def test_two_active_added_taxes_apply_together_a_stopped_one_not(self):
        extra = TaxType.objects.create(name='رسم تنمية 2%', kind=TaxType.ADD, rate=D('2'), sales_account_code='2130',
                                       purchase_account_code='1190', eta_type='T1', eta_subtype='V001', sequence=9)
        self.assertEqual(rates_of(self.rows(self.taxable, self.client_)), (D('16'), D('0')))
        TaxType.objects.filter(pk=extra.pk).update(is_active=False)
        self.assertEqual(rates_of(self.rows(self.taxable, self.client_)), (D('14'), D('0')))

    def test_the_deducted_tax_default_changed_or_removed_and_the_purchase_accounts(self):
        rows = self.rows(self.taxable, self.supplier, doc='PURCHASE')
        self.assertEqual([(r.kind, r.rate, r.account_code) for r in rows],
                         [('ADD', D('14'), '1190'), ('DEDUCT', D('1'), '2120')])
        TaxType.objects.filter(pk=deduct('3').pk).update(is_active=True)
        changed = self.rows(self.taxable, self.supplier, doc='PURCHASE', deduct_tax=deduct('3'))
        self.assertEqual(rates_of(changed), (D('14'), D('3')))
        self.assertEqual(rates_of(self.rows(self.taxable, self.supplier, doc='PURCHASE', deduct_tax=None)),
                         (D('14'), D('0')))
        self.assertEqual(self.rows(self.taxable, self.supplier, deduct_tax=deduct('5'))[-1].kind, 'ADD')  # stopped
        self.assertEqual([r.account_code for r in self.rows(self.taxable, self.supplier)], ['2130', '1155'])

    def test_two_added_taxes_share_the_same_base_no_tax_on_tax(self):
        TaxType.objects.create(name='رسم 2%', kind=TaxType.ADD, rate=D('2'), sales_account_code='2130',
                               purchase_account_code='1190', eta_type='T1', eta_subtype='V001', sequence=9)
        self.assertEqual([(r.base, r.amount) for r in self.rows(self.taxable, self.client_)],
                         [(D('100.00'), D('14.00')), (D('100.00'), D('2.00'))])

    def test_the_amount_is_rounded_per_line(self):
        [r] = self.rows(self.taxable, self.client_, net='10.33')
        self.assertEqual(r.amount, D('1.45'))                                      # 1.4462 → 1.45


class PosRuleTests(TestCase):
    """The POS: the cashier may take the added tax off, never put it on; no deducted tax unless one is sent."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.taxable = make_product(cls.w.category, 'خاضع', is_taxable=True)
        cls.exempt = make_product(cls.w.category, 'معفي', is_taxable=False)

    def test_the_walk_in_is_zero_even_when_the_cashier_sends_true(self):
        from apps.tenant.partners.models import Partner
        cash = Partner.cash_customer()
        self.assertFalse(cash.is_taxable)
        self.assertEqual(compute_line_taxes(self.taxable, cash, 'SALE', D('100'), pos_vat_choice=True), [])

    def test_a_taxable_customer_gets_it_and_the_cashier_may_take_it_off(self):
        c = make_partner('عميل خاضع', 'CUSTOMER', is_taxable=True, default_deduct_tax=deduct('1'))
        self.assertEqual(rates_of(compute_line_taxes(self.taxable, c, 'SALE', D('100'), pos_vat_choice=True)),
                         (D('14'), D('0')))                                     # no deducted tax at the POS
        self.assertEqual(compute_line_taxes(self.taxable, c, 'SALE', D('100'), pos_vat_choice=False), [])
        self.assertEqual(compute_line_taxes(self.exempt, c, 'SALE', D('100'), pos_vat_choice=True), [])

    def test_the_walk_in_can_never_be_marked_taxable(self):
        from apps.tenant.partners.models import Partner
        cash = Partner.cash_customer()
        cash.is_taxable = True
        cash.save()
        self.assertFalse(Partner.objects.get(pk=cash.pk).is_taxable)
