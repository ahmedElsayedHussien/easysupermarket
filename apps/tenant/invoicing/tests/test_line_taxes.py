"""المحرك المركزي للضرايب — المرحلة 3: كل شاشة بتحفظ سطور الضريبة من المحرك (InvoiceLineTax / QuotationLineTax)."""
import json
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from apps.tenant.accounting.models import TaxType
from apps.tenant.core.tests.factories import (build_world, login, make_invoice, make_partner, make_product, make_user,
                                              stock_in)
from apps.tenant.invoicing.models import Invoice, POSSession


def deduct(rate):
    return TaxType.objects.get(kind=TaxType.DEDUCT, rate=D(rate))


def taxes(inv):
    return sorted((t.kind, t.rate, t.amount, t.account_code) for l in inv.lines.all() for t in l.taxes.all())


class Base(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.taxable = make_partner('عميل خاضع', 'CUSTOMER', is_taxable=True, default_deduct_tax=deduct('1'))
        cls.plain = make_partner('عميل مش خاضع', 'CUSTOMER', is_taxable=False)
        cls.exempt = make_product(cls.w.category, 'صنف معفي', sale_price=D('10'), is_taxable=False)

    def setUp(self):
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 100, 4), (self.exempt, 100, 4)],
                     payment_type='CREDIT')


class PosTests(Base):

    def sell(self, partner, tax=14, product=None):
        if not POSSession.objects.filter(user=self.w.admin, status='OPEN').exists():
            POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.admin)
        login(self.client, self.w.admin)
        r = self.client.post(reverse('invoicing:complete_sale'), content_type='application/json', data=json.dumps({
            'cart': [{'product_id': (product or self.w.product).id, 'quantity': 1, 'unit_price': 10,
                      'discount_percent': 0, 'tax_rate': tax, 'wht_rate': 1}], 'payment_type': 'CASH',
            'warehouse_id': self.w.warehouse.id, 'branch_id': self.w.branch.id,
            'partner_id': partner.id if partner else None})).json()
        self.assertTrue(r['success'], r)
        return Invoice.objects.get(pk=r['invoice_id'])

    def test_the_walk_in_is_zero_even_with_the_switch_on(self):
        inv = self.sell(None, tax=14)
        self.assertEqual((taxes(inv), inv.tax_amount), ([], D('0')))

    def test_a_taxable_customer_gets_vat_no_withholding_and_the_cashier_may_take_it_off(self):
        inv = self.sell(self.taxable, tax=14)
        self.assertEqual(taxes(inv), [('ADD', D('14'), D('1.40'), '2130')])          # no «تُخصم» at the POS
        self.assertEqual(inv.tax_amount, D('1.40'))
        self.assertEqual(taxes(self.sell(self.taxable, tax=0)), [])

    def test_a_product_not_taxable_is_zero(self):
        self.assertEqual(taxes(self.sell(self.taxable, tax=14, product=self.exempt)), [])


class OfficeTests(Base):

    def setUp(self):
        super().setUp()
        self.user = make_user(role='ACCOUNTANT', branch=self.w.branch, perms=('invoicing.add_office_sale',))

    def save(self, partner, invoice=None, **extra):
        from apps.tenant.invoicing.office_sale import save_office_sale
        data = {'partner_id': partner.pk, 'warehouse_id': self.w.warehouse.pk, 'payment': 'CREDIT',
                'lines': [{'product_id': self.w.product.pk, 'qty': '10'}], **extra}
        return save_office_sale(data, self.user, invoice=invoice)

    def test_the_customers_default_withholding_then_changed_or_removed(self):
        inv = self.save(self.taxable)
        self.assertEqual(taxes(inv), [('ADD', D('14'), D('14.00'), '2130'), ('DEDUCT', D('1'), D('1.00'), '1155')])
        self.assertEqual((inv.deduct_tax, inv.total_amount), (deduct('1'), D('113.00')))
        TaxType.objects.filter(pk=deduct('3').pk).update(is_active=True)
        inv = self.save(self.taxable, invoice=inv, deduct_tax_id=str(deduct('3').pk))
        self.assertEqual(taxes(inv)[-1][:2], ('DEDUCT', D('3')))
        inv = self.save(self.taxable, invoice=inv, deduct_tax_id='')
        self.assertEqual([t[0] for t in taxes(inv)], ['ADD'])

    def test_changing_the_draft_customer_to_one_not_taxable_drops_the_taxes(self):
        inv = self.save(self.taxable)
        inv = self.save(self.plain, invoice=inv)
        self.assertEqual((taxes(inv), inv.tax_amount, inv.wht_amount), ([], D('0'), D('0')))

    def test_the_quote_shows_the_engines_figures_and_a_note(self):
        from apps.tenant.invoicing.office_sale import quote_office_sale
        q = quote_office_sale({'partner_id': self.plain.pk, 'warehouse_id': self.w.warehouse.pk, 'payment': 'CREDIT',
                               'lines': [{'product_id': self.w.product.pk, 'qty': '1'}]}, self.user)
        self.assertEqual(q['tax'], D('0'))
        self.assertIn('مش خاضع', q['tax_note'])


class QuotationTests(Base):

    def test_the_quotation_lines_carry_the_engines_taxes_and_it_converts(self):
        from apps.tenant.invoicing.line_taxes import apply_quotation_taxes
        from apps.tenant.invoicing.models import Quotation, QuotationLine
        from apps.tenant.invoicing.office_sale import convert_quotation
        q = Quotation.objects.create(partner=self.taxable, branch=self.w.branch, warehouse=self.w.warehouse,
                                     status=Quotation.POSTED)
        QuotationLine.objects.create(quotation=q, product=self.w.product, quantity=D('3'), unit_price=D('10'))
        apply_quotation_taxes(q)
        q.refresh_from_db()
        self.assertEqual(sorted((t.kind, t.rate) for t in q.lines.get().taxes.all()),
                         [('ADD', D('14')), ('DEDUCT', D('1'))])
        user = make_user(role='ACCOUNTANT', branch=self.w.branch, perms=('invoicing.add_office_sale',))
        inv = convert_quotation(q, user)
        self.assertEqual((inv.total_amount, inv.deduct_tax), (q.total_amount, deduct('1')))


class PurchaseAndReturnTests(Base):

    def test_the_purchase_uses_the_purchase_accounts(self):
        supplier = make_partner('مورد خاضع', 'SUPPLIER', is_taxable=True, default_deduct_tax=deduct('1'))
        login(self.client, self.w.admin)
        self.client.post(reverse('invoicing:purchase_invoice'), {
            'invoice_type': 'PURCHASE', 'supplier_id': supplier.id, 'warehouse_id': self.w.warehouse.id,
            'branch_id': self.w.branch.id, 'payment_type': 'CREDIT', 'product_id[]': [self.w.product.id],
            'quantity[]': ['10'], 'price[]': ['10'], 'uom_id[]': [''], 'expiry_date[]': ['']})
        inv = Invoice.objects.get(invoice_type=Invoice.PURCHASE, partner=supplier)
        self.assertEqual(taxes(inv), [('ADD', D('14'), D('14.00'), '1190'), ('DEDUCT', D('1'), D('1.00'), '2120')])

    def test_a_return_takes_the_original_rates_after_a_rate_change(self):
        from apps.tenant.invoicing.office_sale import post_office_sale, save_office_sale
        user = make_user(role='ACCOUNTANT', branch=self.w.branch, perms=('invoicing.add_office_sale',))
        sale = post_office_sale(save_office_sale({'partner_id': self.taxable.pk, 'warehouse_id': self.w.warehouse.pk,
                                                  'payment': 'CREDIT',
                                                  'lines': [{'product_id': self.w.product.pk, 'qty': '10'}]}, user), user)
        TaxType.objects.filter(code='VAT').update(rate=D('10'))
        login(self.client, self.w.admin)
        line = sale.lines.get()
        r = self.client.post(reverse('invoicing:process_invoice_return', args=[sale.id]), content_type='application/json',
                             data=json.dumps({'items': [{'line_id': line.id, 'quantity': '5'}], 'payment_type': 'CREDIT'})
                             ).json()
        self.assertEqual(r['status'], 'success', r)
        ret = Invoice.objects.get(pk=r['invoice_id'])
        self.assertEqual(taxes(ret), [('ADD', D('14'), D('7.00'), '2130'), ('DEDUCT', D('1'), D('0.50'), '1155')])


class BonusAndRepTests(Base):

    def test_a_bonus_line_has_its_taxes_at_zero(self):
        from apps.tenant.invoicing.bonus import make_bonus_line
        from apps.tenant.invoicing.line_taxes import apply_invoice_taxes
        from apps.tenant.pricing.models import Promotion
        promo = Promotion.objects.create(name='اشتري 2 خد 1', buy_product=self.w.product, buy_qty=D('2'),
                                         free_product=self.w.product, free_qty=D('1'))
        inv = make_invoice(self.w, lines=[(self.w.product, 2, 10)], payment_type='CREDIT', partner=self.taxable,
                           confirm=False)
        make_bonus_line(inv, promo, D('1'))
        apply_invoice_taxes(inv)
        bonus = inv.lines.get(is_bonus=True)
        self.assertEqual(sorted((t.kind, t.rate, t.amount) for t in bonus.taxes.all()),
                         [('ADD', D('14'), D('0.00')), ('DEDUCT', D('1'), D('0.00'))])

    def test_the_rep_app_follows_the_engine(self):
        from apps.tenant.inventory.models import Warehouse
        from apps.tenant.invoicing import van_services as van
        from apps.tenant.invoicing.models import SalesRep
        rep_user = make_user(role='SALES_REP', branch=self.w.branch)
        rep = SalesRep.objects.create(employee=rep_user.employee_profile,
                                      van_warehouse=Warehouse.objects.create(name='عربية', branch=self.w.branch))
        q = van.price_cart(rep, rep_user, [{'product_id': self.w.product.id, 'qty': '1'}], partner=self.taxable)
        self.assertEqual((q['lines'][0]['tax_rate'], q['lines'][0]['wht_rate']), (D('14'), D('1')))
        q = van.price_cart(rep, rep_user, [{'product_id': self.w.product.id, 'qty': '1'}])          # the walk-in
        self.assertEqual((q['tax'], q['wht']), (D('0'), D('0')))


class ServicesTests(Base):

    def ticket(self, customer):
        from apps.tenant.maintenance.models import MaintenanceTicket
        return MaintenanceTicket.objects.create(branch=self.w.branch, customer=customer, device_model='موبايل',
                                                issue_description='شاشة', labor_cost=D('100'))

    def test_a_taxable_customer_gets_vat_on_its_service_document_the_walk_in_none(self):
        from apps.tenant.einvoicing.models import TaxIntegrationSettings
        from apps.tenant.maintenance.models import MaintenanceTicket
        from apps.tenant.partners.models import Partner
        TaxIntegrationSettings.objects.update_or_create(id=1, defaults=dict(
            client_id='cid', client_secret='sec', company_id='123456789', taxpayer_activity_code='4711'))
        t = self.ticket(self.taxable)
        t.deliver(self.w.admin, payment_method=MaintenanceTicket.PAYMENT_CREDIT)
        t = MaintenanceTicket.objects.get(pk=t.pk)
        self.assertEqual((t.vat_amount, t.service_invoice.tax_amount), (D('14.00'), D('14.00')))
        self.assertEqual(taxes(t.service_invoice), [('ADD', D('14'), D('14.00'), '2130')])
        from apps.tenant.invoicing.tests.test_shift_drawer import put_cash
        put_cash(self.w.treasury, D('10'))
        w = self.ticket(Partner.cash_customer())
        w.deliver(self.w.admin, treasury=self.w.treasury)
        w = MaintenanceTicket.objects.get(pk=w.pk)
        self.assertEqual((w.vat_amount, w.service_invoice.tax_amount, w.service_invoice.total_amount),
                         (D('0'), D('0'), D('100')))
