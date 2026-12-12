"""«إيقاف» by hand: a suspended customer gets no sale from any path (office, POS, rep app, quotation conversion), a
suspended supplier no purchase — receipts and returns go on; unsuspended → it sells again; the permission and a
reason are needed; the walk-in cash customer is never suspended; lateness alone never blocks."""
import json
import uuid
from decimal import Decimal as D

from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse

from apps.tenant.core.tests.factories import (add_perms, assertInventoryMatchesLedger, login, make_invoice,
                                              make_partner, make_user)
from apps.tenant.invoicing.models import Invoice
from apps.tenant.invoicing.office_sale import convert_quotation, post_office_sale
from apps.tenant.invoicing.tests.test_office_sale import OfficeSaleBase
from apps.tenant.invoicing.tests.test_van_fixes import VanBase
from apps.tenant.partners.suspension import suspend, unsuspend

MSG = 'العميل موقوف: مشاكل في التحصيل — إلغاء الإيقاف من كارت العميل'


class SuspensionTests(OfficeSaleBase):
    def setUp(self):
        self.boss = make_user(role='MANAGER', branch=self.w.branch, perms=('partners.suspend_partner',))
        suspend(self.w.customer, self.boss, 'مشاكل في التحصيل')

    def test_office_sale_is_refused_with_the_reason(self):
        with self.assertRaisesMessage(ValidationError, MSG):
            post_office_sale(self.save(), self.user)
        with self.assertRaisesMessage(ValidationError, MSG):
            post_office_sale(self.save(payment='CASH'), self.user)               # cash too
        assertInventoryMatchesLedger(self)

    def test_the_pos_is_refused(self):
        from apps.tenant.invoicing.models import POSSession
        POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.admin)
        login(self.client, self.w.admin)
        r = self.client.post(reverse('invoicing:complete_sale'), content_type='application/json', data=json.dumps({
            'idempotency_key': str(uuid.uuid4()), 'cart': [{'product_id': self.w.product.id, 'quantity': 1}],
            'payment_type': 'CREDIT', 'warehouse_id': self.w.warehouse.id, 'branch_id': self.w.branch.id,
            'invoice_type': 'SALE', 'discount_percentage': 0, 'partner_id': self.w.customer.pk}))
        self.assertFalse(r.json()['success'])
        self.assertIn(MSG, r.json()['error'])
        self.assertFalse(Invoice.objects.filter(source=Invoice.SOURCE_POS, status=Invoice.POSTED).exists())
        page = self.client.get(reverse('invoicing:pos'))
        self.assertContains(page, 'data-suspended="مشاكل في التحصيل"')
        assertInventoryMatchesLedger(self)

    def test_the_quotation_conversion_is_refused(self):
        from apps.tenant.invoicing.line_taxes import apply_quotation_taxes
        from apps.tenant.invoicing.models import Quotation, QuotationLine
        q = Quotation.objects.create(partner=self.w.customer, branch=self.w.branch, warehouse=self.w.warehouse,
                                     status=Quotation.POSTED)
        QuotationLine.objects.create(quotation=q, product=self.w.product, quantity=D('2'), unit_price=D('9'))
        apply_quotation_taxes(q)
        add_perms(self.user, 'invoicing.change_quotation')
        with self.assertRaisesMessage(ValidationError, MSG):
            convert_quotation(q, type(self.user).objects.get(pk=self.user.pk))
        self.assertFalse(Invoice.objects.filter(status=Invoice.POSTED, partner=self.w.customer,
                                                invoice_type=Invoice.SALE).exists())
        assertInventoryMatchesLedger(self)

    def test_receipts_and_returns_go_on(self):
        from apps.tenant.accounting.models import Voucher
        unsuspend(self.w.customer, self.boss)
        sale = make_invoice(self.w, lines=[(self.w.product, 2, 10)], payment_type='CREDIT')
        suspend(self.w.customer, self.boss, 'مشاكل في التحصيل')
        v = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D('5'), partner=self.w.customer,
                                   account=self.w.customer.receivable_account, payment_method=Voucher.CASH,
                                   treasury=self.w.treasury, branch=self.w.branch, description='تحصيل')
        v.confirm_voucher()
        self.assertEqual(Voucher.objects.get(pk=v.pk).status, Voucher.POSTED)
        r = make_invoice(self.w, invoice_type='RETURN_SALE', lines=[(self.w.product, 1, 10)], payment_type='CREDIT',
                         parent_invoice=sale)
        self.assertEqual(r.status, Invoice.POSTED)
        assertInventoryMatchesLedger(self)

    def test_unsuspended_it_sells_again(self):
        unsuspend(self.w.customer, self.boss)
        self.assertEqual(post_office_sale(self.save(), self.user).status, Invoice.POSTED)
        assertInventoryMatchesLedger(self)

    def test_the_permission_and_the_reason_are_needed_and_it_is_logged(self):
        from apps.tenant.core.models import AuditLog
        clerk = make_user(branch=self.w.branch)
        with self.assertRaises(PermissionDenied):
            unsuspend(self.w.customer, clerk)
        other = make_partner('عميل تاني')
        with self.assertRaises(ValidationError):
            suspend(other, self.boss, '  ')
        self.assertTrue(AuditLog.objects.filter(object_id=str(self.w.customer.pk), changes__has_key='إيقاف').exists())
        login(self.client, clerk)
        self.client.post(reverse('partners:partner_suspension', args=[self.w.customer.pk]), {'action': 'unsuspend'})
        self.w.customer.refresh_from_db()
        self.assertTrue(self.w.customer.is_suspended)                          # no permission: unchanged
        login(self.client, self.boss)
        self.client.post(reverse('partners:partner_suspension', args=[self.w.customer.pk]), {'action': 'unsuspend'})
        self.w.customer.refresh_from_db()
        self.assertFalse(self.w.customer.is_suspended)

    def test_the_cash_customer_is_never_suspended(self):
        from apps.tenant.invoicing.van_services import _cash_customer
        with self.assertRaises(ValidationError):
            suspend(_cash_customer(), self.boss, 'سبب')

    def test_a_suspended_supplier_gets_no_purchase(self):
        suspend(self.w.supplier, self.boss, 'جودة')
        with self.assertRaisesMessage(ValidationError, 'المورد موقوف: جودة — إلغاء الإيقاف من كارت المورد'):
            make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 1, 4)], payment_type='CREDIT')
        unsuspend(self.w.supplier, self.boss)
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 1, 4)], payment_type='CREDIT')
        assertInventoryMatchesLedger(self)


class SuspensionFromTheVanTests(VanBase):
    def test_the_rep_is_refused(self):
        from apps.tenant.invoicing import van_services as van
        boss = make_user(role='MANAGER', branch=self.w.branch, perms=('partners.suspend_partner',))
        customer = make_partner('عميل المندوب الموقوف')
        self.load(5)
        suspend(customer, boss, 'مشاكل في التحصيل')
        with self.assertRaisesMessage(ValidationError, MSG):
            van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 1}], partner=customer,
                         payment='CASH')
        unsuspend(customer, boss)
        self.assertEqual(van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 1}],
                                      partner=customer, payment='CASH').status, Invoice.POSTED)
        assertInventoryMatchesLedger(self)
