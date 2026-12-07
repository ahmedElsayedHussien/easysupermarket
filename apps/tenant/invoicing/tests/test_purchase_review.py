"""مراجعة المشتريات: خزنة/بنك/محفظة الشراء من غير «أول واحدة» ومتأكد منها، الفلوس اللي بتخرج ما تقلّش الصندوق
عن صفر (الشراء، وإلغاء البيع ومرتجع الشراء)، مفيش شراء على عربية مندوب، وأمر الشراء (الوحدات والربط والإلغاء)."""
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import (build_world, login, make_bank_account, make_branch, make_invoice,
                                              make_treasury, make_user, stock_in)
from apps.tenant.invoicing.models import Invoice, POSSession, PurchaseOrder
from apps.tenant.invoicing.tests.test_shift_drawer import put_cash


class Base(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        login(self.client, self.w.admin)

    def buy(self, **extra):
        data = {'invoice_type': 'PURCHASE', 'supplier_id': self.w.supplier.id, 'warehouse_id': self.w.warehouse.id,
                'branch_id': self.w.branch.id, 'payment_type': 'CASH', 'product_id[]': [self.w.product.id],
                'quantity[]': ['2'], 'price[]': ['10'], 'uom_id[]': [''], 'expiry_date[]': ['']}
        data.update(extra)
        return self.client.post(reverse('invoicing:purchase_invoice'), data, follow=True)

    def purchases(self):
        return Invoice.objects.filter(invoice_type=Invoice.PURCHASE, status=Invoice.POSTED)


class PurchaseBoxTests(Base):
    """1) + 2) the box: chosen or the branch default, checked — never «any first»."""

    def test_no_treasury_chosen_and_no_default_is_refused(self):
        make_bank_account('بنك عشوائي')
        r = self.buy(payment_type='CARD')
        self.assertContains(r, 'حدد حساب البنك')
        self.assertFalse(self.purchases().exists())

    def test_a_treasury_of_another_branch_a_rep_box_or_another_cashiers_drawer_is_refused(self):
        from apps.tenant.invoicing.models import SalesRep
        far = make_treasury(make_branch('فرع بعيد', code='FAR'), 'خزنة بعيدة')
        self.assertContains(self.buy(treasury_id=far.id), 'فرع تاني')
        rep_box = make_treasury(self.w.branch, 'خزنة المندوب')
        SalesRep.objects.create(employee=make_user(role='SALES_REP', branch=self.w.branch).employee_profile,
                                treasury=rep_box)
        self.assertContains(self.buy(treasury_id=rep_box.id), 'خزنة مندوب')
        put_cash(self.w.treasury, D('500'))
        POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.cashier)
        self.assertContains(self.buy(treasury_id=self.w.treasury.id), 'وردية مفتوحة')
        self.assertFalse(self.purchases().exists())

    def test_the_chosen_treasury_with_money_buys(self):
        put_cash(self.w.treasury, D('500'))
        self.buy(treasury_id=self.w.treasury.id)
        self.assertEqual(self.purchases().get().treasury_id, self.w.treasury.id)


class MoneyOutTests(Base):
    """3) a purchase paid / a sale cancelled never takes the box below zero."""

    def test_a_cash_purchase_bigger_than_the_treasury_is_refused(self):
        put_cash(self.w.treasury, D('10'))
        r = self.buy(treasury_id=self.w.treasury.id)                        # 20 out of 10
        self.assertContains(r, 'مش مكفي')
        self.assertFalse(self.purchases().exists())

    def test_cancelling_a_cash_sale_whose_cash_was_spent_is_refused(self):
        from apps.tenant.services.invoice_service import cancel_invoice
        stock_in(self.w.product, self.w.warehouse, 10, '4')
        sale = make_invoice(self.w, lines=[(self.w.product, 2, 10)], payment_type='CASH')   # 20 in
        spend = make_treasury(self.w.branch, 'وسيط')
        from apps.tenant.accounting.models import InternalTransfer
        InternalTransfer.objects.create(amount=D('20'), from_account_type='TREASURY', from_treasury=self.w.treasury,
                                        to_account_type='TREASURY', to_treasury=spend).confirm_transfer(user=self.w.admin)
        with self.assertRaisesMessage(ValidationError, 'مش مكفي'):
            cancel_invoice(sale.id, user=self.w.admin)
        self.assertEqual(Invoice.objects.get(pk=sale.pk).status, Invoice.POSTED)


class VanWarehouseTests(Base):
    """4) never bought into a rep's van."""

    def test_a_van_is_neither_listed_nor_accepted(self):
        from apps.tenant.inventory.models import Warehouse
        from apps.tenant.invoicing.models import SalesRep
        van = Warehouse.objects.create(name='عربية', branch=self.w.branch)
        SalesRep.objects.create(employee=make_user(role='SALES_REP', branch=self.w.branch).employee_profile,
                                van_warehouse=van)
        r = self.client.get(reverse('invoicing:purchase_invoice'))
        self.assertNotIn(van, list(r.context['warehouses']))
        put_cash(self.w.treasury, D('500'))
        self.assertContains(self.buy(warehouse_id=van.id, treasury_id=self.w.treasury.id), 'عربية مندوب')
        self.assertFalse(self.purchases().exists())


class PurchaseOrderReviewTests(Base):
    """5) the order: received in the line's unit, the link checked, over-receipt a warning, cancel takes it back."""

    def setUp(self):
        super().setUp()
        from apps.tenant.inventory.models import ProductUoM, UnitOfMeasure
        self.carton = ProductUoM.objects.create(product=self.w.product, uom=UnitOfMeasure.objects.create(name='كرتونة'),
                                                conversion_factor=D('20'))

    def order(self, qty='100', **kw):
        from apps.tenant.invoicing.purchase_orders import create_order
        return create_order(kw.get('supplier', self.w.supplier), self.w.warehouse, [(self.w.product, qty, '1', None)])

    def test_cartons_received_against_pieces(self):
        o = self.order()
        self.buy(payment_type='CREDIT', po_id=o.id, **{'quantity[]': ['5'], 'uom_id[]': [str(self.carton.id)],
                                                       'price[]': ['20']})
        o.refresh_from_db()
        self.assertEqual((o.lines.get().received_quantity, o.status), (D('100'), PurchaseOrder.RECEIVED))

    def test_the_link_is_checked(self):
        from apps.tenant.core.tests.factories import make_partner
        other = self.order(supplier=make_partner('مورد تاني', 'SUPPLIER'))
        self.assertContains(self.buy(payment_type='CREDIT', po_id=other.id), 'لمورد تاني')
        o = self.order()
        PurchaseOrder.objects.filter(pk=o.pk).update(status=PurchaseOrder.CANCELLED)
        self.assertContains(self.buy(payment_type='CREDIT', po_id=o.id), 'مينفعش يتربط')
        self.assertFalse(self.purchases().exists())

    def test_over_receipt_is_a_warning_and_logged(self):
        from apps.tenant.core.models import AuditLog
        o = self.order(qty='10')
        r = self.buy(payment_type='CREDIT', po_id=o.id, **{'quantity[]': ['12']})
        self.assertContains(r, 'الباقي في أمر الشراء')
        o.refresh_from_db()
        self.assertEqual(o.lines.get().received_quantity, D('12'))
        self.assertTrue(AuditLog.objects.filter(object_id=str(o.pk), changes__has_key='استلام أكتر من الباقي').exists())

    def test_cancelling_the_invoice_takes_the_quantities_back(self):
        from apps.tenant.services.invoice_service import cancel_invoice
        o = self.order()
        self.buy(payment_type='CREDIT', po_id=o.id, **{'quantity[]': ['2'], 'uom_id[]': [str(self.carton.id)],
                                                       'price[]': ['20']})
        o.refresh_from_db()
        self.assertEqual((o.lines.get().received_quantity, o.status), (D('40'), PurchaseOrder.PARTIAL))
        cancel_invoice(self.purchases().get().id, user=self.w.admin)
        o.refresh_from_db()
        self.assertEqual(o.lines.get().received_quantity, D('0'))
        self.assertNotIn(o.status, (PurchaseOrder.PARTIAL, PurchaseOrder.RECEIVED))
