"""المحرك المركزي للضرايب — المرحلة 4: القيود والفاتورة الإلكترونية والتقرير والإقفال كلها من سطور الضريبة."""
import json
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.accounting.models import Account, TaxType
from apps.tenant.core.tests.factories import (account, account_net, assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_partner, make_product, make_user)
from apps.tenant.invoicing.models import Invoice


def deduct(rate):
    return TaxType.objects.get(kind=TaxType.DEDUCT, rate=D(rate))


def copy_account(code, new_code, name):
    a = Account.objects.get(code=code)
    return Account.objects.create(code=new_code, name=name, account_type=a.account_type, parent=a.parent)


class Base(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.customer = make_partner('عميل خاضع', 'CUSTOMER', is_taxable=True, default_deduct_tax=deduct('1'))
        cls.supplier = make_partner('مورد خاضع', 'SUPPLIER', is_taxable=True, default_deduct_tax=deduct('1'))
        cls.user = make_user(role='ACCOUNTANT', branch=cls.w.branch, perms=('invoicing.add_office_sale',))

    def setUp(self):
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 500, 4)], payment_type='CREDIT')

    def sell(self, qty='100', partner=None, product=None, extra_lines=()):
        from apps.tenant.invoicing.office_sale import post_office_sale, save_office_sale
        lines = [{'product_id': (product or self.w.product).pk, 'qty': qty}, *extra_lines]
        inv = save_office_sale({'partner_id': (partner or self.customer).pk, 'warehouse_id': self.w.warehouse.pk,
                                'payment': 'CREDIT', 'lines': lines}, self.user)
        return post_office_sale(inv, self.user)

    def return_of(self, inv, qty):
        login(self.client, self.w.admin)
        r = self.client.post(reverse('invoicing:process_invoice_return', args=[inv.id]), content_type='application/json',
                             data=json.dumps({'items': [{'line_id': inv.lines.order_by('id').first().id,
                                                         'quantity': qty}], 'payment_type': 'CREDIT'})).json()
        self.assertEqual(r['status'], 'success', r)
        return Invoice.objects.get(pk=r['invoice_id'])

    def buy(self, qty='10', price='10'):
        from apps.tenant.services.invoice_service import confirm_invoice
        login(self.client, self.w.admin)
        self.client.post(reverse('invoicing:purchase_invoice'), {
            'invoice_type': 'PURCHASE', 'supplier_id': self.supplier.id, 'warehouse_id': self.w.warehouse.id,
            'branch_id': self.w.branch.id, 'payment_type': 'CREDIT', 'product_id[]': [self.w.product.id],
            'quantity[]': [qty], 'price[]': [price], 'uom_id[]': [''], 'expiry_date[]': ['']})
        inv = Invoice.objects.filter(invoice_type=Invoice.PURCHASE, partner=self.supplier).latest('id')
        if inv.status != Invoice.POSTED:
            confirm_invoice(inv.id)
            inv.refresh_from_db()
        return inv


class DueAmountTests(Base):

    def test_1000_plus_14_minus_1_on_credit_is_1130_everywhere_and_1130_closes_it(self):
        from apps.tenant.accounting.allocation_services import open_invoices
        from apps.tenant.accounting.models import Voucher
        from apps.tenant.invoicing.return_rules import credit_part
        inv = self.sell('100')                                       # 100 × 10 = 1000
        self.assertEqual((inv.subtotal, inv.tax_amount, inv.wht_amount), (D('1000'), D('140'), D('10')))
        self.assertEqual((inv.total_amount, inv.total_due, credit_part(inv)), (D('1130'),) * 3)
        self.assertEqual(account_net(inv.journal_entry, self.customer.receivable_account.code), D('1130'))
        rows = open_invoices([self.customer], 'SALE')[self.customer.pk]
        self.assertEqual((rows['open_total'], rows['rows'][0]['outstanding']), (D('1130'), D('1130')))
        v = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D('1130'), partner=self.customer,
                                   account=self.customer.receivable_account, payment_method=Voucher.CASH,
                                   treasury=self.w.treasury)
        v.confirm_voucher()
        from apps.tenant.accounting.allocation_services import allocate
        allocate(v, {inv.pk: D('1130')}, self.w.admin)                 # settled on the invoice: 1130 closes it
        self.assertEqual(open_invoices([self.customer], 'SALE')[self.customer.pk]['open_total'], D('0'))


class JournalDirectionTests(Base):

    def setUp(self):
        super().setUp()
        copy_account('2130', '2138', 'ضريبة الجدول - مبيعات')
        copy_account('1190', '1198', 'ضريبة الجدول - مشتريات')
        TaxType.objects.create(name='ضريبة جدول 5%', kind=TaxType.ADD, rate=D('5'), sales_account_code='2138',
                               purchase_account_code='1198', eta_type='T1', eta_subtype='V001', sequence=5)

    def test_a_sale_and_its_return(self):
        inv = self.sell('10')                                        # 100: +14 +5 −1
        e = inv.journal_entry
        self.assertEqual((account_net(e, '2130'), account_net(e, '2138'), account_net(e, '1155')),
                         (D('-14'), D('-5'), D('1')))                # «تُضاف» credit, «تُخصم» debit
        self.assertEqual(inv.total_amount, D('118'))
        ret = self.return_of(inv, '5')
        e = ret.journal_entry
        self.assertEqual((account_net(e, '2130'), account_net(e, '2138'), account_net(e, '1155')),
                         (D('7'), D('2.50'), D('-0.50')))            # mirrored
        assertInventoryMatchesLedger(self)

    def test_a_purchase_and_its_return(self):
        inv = self.buy('10', '10')                                   # 100: +14 +5 −1
        e = inv.journal_entry
        self.assertEqual((account_net(e, '1190'), account_net(e, '1198'), account_net(e, '2120')),
                         (D('14'), D('5'), D('-1')))                 # «تُضاف» debit, «تُخصم» credit
        self.assertEqual(account_net(e, self.supplier.payable_account.code), D('-118'))
        ret = self.return_of(inv, '4')
        e = ret.journal_entry
        self.assertEqual((account_net(e, '1190'), account_net(e, '1198'), account_net(e, '2120')),
                         (D('-5.60'), D('-2'), D('0.40')))
        assertInventoryMatchesLedger(self)

    def test_closing_two_added_taxes_matches_the_ledger(self):
        from apps.tenant.accounting.models import TaxSettlement
        from apps.tenant.accounting.tax_settlement import close_vat
        self.buy('10', '10')                                         # input 14 + 5
        self.sell('100')                                             # output 140 + 50
        t = close_vat(timezone.localdate(), self.w.admin)
        self.assertEqual(t.kind, TaxSettlement.VAT_CLOSE)
        by = {tuple(b['taxes']): b for b in t.breakdown}
        self.assertEqual(len(by), 2)
        self.assertEqual((t.output_vat, t.input_vat, t.amount), (D('190'), D('19'), D('171')))
        for code in ('2130', '2138', '1190', '1198'):
            self.assertEqual(Account.objects.get(code=code).current_balance, D('0'), code)
        self.assertEqual(account_net(t.journal_entry, '2135'), D('-171'))


class EInvoiceTests(Base):

    def test_t1_and_t4_and_v003_for_an_exempt_line(self):
        from apps.tenant.einvoicing.models import TaxIntegrationSettings
        from apps.tenant.einvoicing.services import build_invoice_json
        from apps.tenant.core.models import SystemSetting
        SystemSetting.objects.filter(pk=SystemSetting.get_settings().pk).update(store_name='سوبر ماركت النور')
        TaxIntegrationSettings.objects.update_or_create(id=1, defaults=dict(
            client_id='cid', client_secret='sec', company_id='123456789', taxpayer_activity_code='4711',
            enable_einvoicing=True, governate='القاهرة', region_city='المعادي', street='شارع 9',
            building_number='12', branch_code='0'))
        exempt = make_product(self.w.category, 'صنف معفي', sale_price=D('10'), is_taxable=False,
                              egs_code='EG-123456789-EXEMPT')
        self.w.product.egs_code = 'EG-123456789-RICE1KG'
        self.w.product.save()
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(exempt, 50, 4)], payment_type='CREDIT')
        inv = self.sell('10', extra_lines=[{'product_id': exempt.pk, 'qty': '5'}])
        doc = build_invoice_json(inv.id)
        taxed, free = doc['invoiceLines']
        self.assertEqual(sorted((t['taxType'], t['subType'], t['rate'], t['amount']) for t in taxed['taxableItems']),
                         [('T1', 'V009', 14.0, 14.0), ('T4', 'W002', 1.0, 1.0)])
        self.assertEqual([(t['taxType'], t['subType'], t['rate']) for t in free['taxableItems']], [('T1', 'V003', 0)])
        self.assertEqual([(t['taxType'], t['amount']) for t in doc['taxTotals']], [('T1', 14.0), ('T4', 1.0)])
        self.assertEqual(doc['totalAmount'], float(inv.total_amount))


class TaxReportTests(Base):

    def test_the_report_shows_each_withholding_rate_on_its_own(self):
        TaxType.objects.filter(pk=deduct('3').pk).update(is_active=True)
        other = make_partner('عميل خدمات', 'CUSTOMER', is_taxable=True, default_deduct_tax=deduct('3'))
        self.sell('100')                                             # 1000: VAT 140, 1% = 10
        self.sell('50', partner=other)                               # 500: VAT 70, 3% = 15
        login(self.client, self.w.admin)
        ctx = self.client.get(reverse('core:report_taxes')).context
        rows = {r['name']: r for r in ctx['by_type']}
        self.assertEqual(rows[deduct('1').name]['on_sales'], D('10'))
        self.assertEqual(rows[deduct('3').name]['on_sales'], D('15'))
        self.assertEqual(rows[TaxType.objects.get(code='VAT').name]['on_sales'], D('210'))
        self.assertEqual((ctx['sales_tax'], ctx['sales_wht'], ctx['net_sales_wht']), (D('210'), D('25'), D('25')))


class PartnerChangeGuardTests(Base):

    def test_changing_to_a_customer_with_other_taxes_is_refused(self):
        from apps.tenant.invoicing.office_sale import save_office_sale
        from apps.tenant.services.invoice_service import update_invoice_payment_method
        inv = save_office_sale({'partner_id': self.customer.pk, 'warehouse_id': self.w.warehouse.pk, 'payment': 'CREDIT',
                                'lines': [{'product_id': self.w.product.pk, 'qty': '10'}]}, self.user)   # a draft
        plain = make_partner('عميل مش خاضع', 'CUSTOMER', is_taxable=False)
        no_deduct = make_partner('عميل خاضع من غير خصم', 'CUSTOMER', is_taxable=True)
        for other in (plain, no_deduct):
            with self.assertRaisesMessage(ValueError, 'ضرايبه مختلفة'):
                update_invoice_payment_method(inv.id, 'CREDIT', partner_id=other.id, user=self.w.admin)
        same = make_partner('عميل زيه', 'CUSTOMER', is_taxable=True, default_deduct_tax=deduct('1'))
        update_invoice_payment_method(inv.id, 'CREDIT', partner_id=same.id, user=self.w.admin)
        inv.refresh_from_db()
        self.assertEqual(inv.partner_id, same.id)
