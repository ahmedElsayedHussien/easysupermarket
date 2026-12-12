"""قاعدة المخزون من مكان واحد (inventory.availability): «البيع بالسالب» and the sellable quantity are the same on the
office screen, the rep's van, the point of sale and the invoice."""
import datetime
from decimal import Decimal as D

from django.test import TestCase

from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_user, system_settings)
from apps.tenant.inventory.availability import available_qty, negative_allowed
from apps.tenant.inventory.models import InventoryBatch
from apps.tenant.invoicing import van_services as van
from apps.tenant.invoicing.models import Invoice, SalesRep
from apps.tenant.invoicing.office_sale import post_office_sale, quote_office_sale, save_office_sale

PAST = datetime.date.today() - datetime.timedelta(days=5)


def expire_latest(warehouse, product):
    batch = InventoryBatch.objects.filter(warehouse=warehouse, product=product).latest('id')
    InventoryBatch.objects.filter(pk=batch.pk).update(expiry_date=PAST)


class AvailabilityBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.w.product.barcode = '6221000000017'
        cls.w.product.save()
        cls.user = make_user('office_avail', role='ACCOUNTANT', branch=cls.w.branch,
                             perms=('invoicing.add_office_sale',))

    def office(self, qty):
        data = {'partner_id': self.w.customer.pk, 'warehouse_id': self.w.warehouse.pk, 'payment': 'CREDIT',
                'treasury_id': None, 'lines': [{'product_id': self.w.product.pk, 'qty': str(qty)}]}
        return data


class TenWithThreeExpiredTests(AvailabilityBase):
    """10 on hand, 3 of them expired → 7 everywhere a sale is made."""

    def setUp(self):
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 7, 4)], payment_type='CREDIT')
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 3, 4)], payment_type='CREDIT')
        expire_latest(self.w.warehouse, self.w.product)

    def test_the_rule_itself(self):
        self.assertEqual(available_qty(self.w.product, self.w.warehouse), D('7'))
        self.assertEqual(available_qty(self.w.product, self.w.warehouse, exclude_expired=False), D('10'))
        assertInventoryMatchesLedger(self)

    def test_the_office_screen(self):
        row = quote_office_sale(self.office(8), self.user)['rows'][0]
        self.assertEqual(row['stock'], D('7'))
        self.assertTrue(row['short'])
        self.assertFalse(quote_office_sale(self.office(7), self.user)['rows'][0]['short'])
        assertInventoryMatchesLedger(self)

    def test_the_point_of_sale(self):
        login(self.client, self.w.admin)
        r = self.client.get('/invoicing/api/product/barcode/', {'barcode': self.w.product.barcode,
                                                                 'warehouse_id': self.w.warehouse.pk})
        self.assertEqual(D(r.json()['product']['available_stock']), D('7'))
        listed = self.client.get('/inventory/api/products/', {'warehouse_id': self.w.warehouse.pk, 'for_sale': '1'})
        row = next(p for p in listed.json()['products'] if p['id'] == self.w.product.pk)
        self.assertEqual(D(str(row['available_stock'])), D('7'))
        assertInventoryMatchesLedger(self)

    def test_the_rep_van(self):
        rep_user = make_user('avail_rep', role='SALES_REP', branch=self.w.branch, perms=('invoicing.use_rep_app',))
        rep = SalesRep.objects.create(employee=rep_user.employee_profile, source_warehouse=self.w.warehouse)
        van.ensure_rep_setup(rep, create_van=True, create_treasury=True)
        rep.refresh_from_db()
        for qty in (7, 3):
            make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, qty, 4)], payment_type='CREDIT')
            order = van.create_loading_request(rep, [{'product_id': self.w.product.id, 'qty': qty}], rep_user)
            van.approve_loading(order, {l.id: l.requested_qty for l in order.lines.all()}, self.w.admin)
            van.issue_loading(order, self.w.admin)
        expire_latest(rep.van_warehouse, self.w.product)
        self.assertEqual(van.sellable_van_stock(rep)[self.w.product.id], D('7'))
        self.assertEqual(available_qty(self.w.product, rep.van_warehouse, minus_reserved=True), D('7'))
        assertInventoryMatchesLedger(self)


class CompanyAllowsNegativeTests(AvailabilityBase):
    def test_the_office_never_marks_it_short_and_the_invoice_posts(self):
        system_settings(allow_negative_stock=True)
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 2, 4)], payment_type='CREDIT')
        self.assertTrue(negative_allowed(self.w.product))
        row = quote_office_sale(self.office(5), self.user)['rows'][0]
        self.assertEqual(row['stock'], D('2'))
        self.assertFalse(row['short'])
        inv = post_office_sale(save_office_sale(self.office(5), self.user), self.user)
        self.assertEqual(inv.status, Invoice.POSTED)
        assertInventoryMatchesLedger(self)

    def test_without_it_the_product_is_short(self):
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 2, 4)], payment_type='CREDIT')
        self.assertFalse(negative_allowed(self.w.product))
        self.assertTrue(quote_office_sale(self.office(5), self.user)['rows'][0]['short'])
        assertInventoryMatchesLedger(self)
