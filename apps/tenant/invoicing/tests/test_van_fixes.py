"""Van-sales fixes: damaged goods on unloading, the count shortage, commission before tax, stock held by an
open unloading request. Every test that moves stock ends with assertInventoryMatchesLedger."""
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_user, make_warehouse)
from apps.tenant.invoicing import van_services as van
from apps.tenant.invoicing.models import SalesRep, UnloadingOrder


class VanBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.rep_user = make_user('van_rep_fix', role='SALES_REP', branch=cls.w.branch,
                                 perms=('invoicing.use_rep_app',))
        cls.rep = SalesRep.objects.create(employee=cls.rep_user.employee_profile, source_warehouse=cls.w.warehouse)
        van.ensure_rep_setup(cls.rep, create_van=True, create_treasury=True)
        cls.rep.refresh_from_db()
        cls.damaged_wh = make_warehouse(cls.w.branch, 'مخزن التوالف')

    def load(self, qty, product=None):
        product = product or self.w.product
        # a real purchase (entry on 1140), so the stock always matches the ledger
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(product, qty, 4)], payment_type='CREDIT')
        order = van.create_loading_request(self.rep, [{'product_id': product.id, 'qty': qty}], self.rep_user)
        van.approve_loading(order, {l.id: l.requested_qty for l in order.lines.all()}, self.w.admin)
        return van.issue_loading(order, self.w.admin)

    def in_van(self, product=None):
        return van.van_stock(self.rep.van_warehouse).get((product or self.w.product).id) or D('0')

    def in_wh(self, warehouse, product=None):
        return van.van_stock(warehouse).get((product or self.w.product).id) or D('0')


class DamagedGoodsNeedTheirWarehouseTests(VanBase):
    def test_damaged_never_merges_with_sound(self):
        self.load(13)
        order = van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'sound': 10, 'damaged': 3}],
                                             self.rep_user)
        with self.assertRaisesMessage(ValidationError, 'مخزن التوالف'):
            van.receive_unloading(order, {}, self.w.admin)                               # no damaged warehouse
        with self.assertRaisesMessage(ValidationError, 'غير المخزن اللي السليم'):
            van.receive_unloading(order, {}, self.w.admin, damaged_warehouse=self.w.warehouse)
        order.refresh_from_db()
        self.assertEqual(order.status, UnloadingOrder.PENDING)
        self.assertEqual(self.in_van(), D('13'))                                         # nothing moved
        van.receive_unloading(order, {}, self.w.admin, damaged_warehouse=self.damaged_wh)
        self.assertEqual((self.in_wh(self.w.warehouse), self.in_wh(self.damaged_wh), self.in_van()),
                         (D('10'), D('3'), D('0')))
        assertInventoryMatchesLedger(self)

    def test_sound_only_needs_no_damaged_warehouse(self):
        self.load(5)
        order = van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'sound': 5}], self.rep_user)
        van.receive_unloading(order, {}, self.w.admin)
        order.refresh_from_db()
        self.assertIsNone(order.damaged_warehouse)
        self.assertEqual(self.in_wh(self.w.warehouse), D('5'))
        assertInventoryMatchesLedger(self)

    def test_screen_asks_for_it_and_offers_the_last_one_used(self):
        self.load(8)
        first = van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'sound': 1, 'damaged': 1}],
                                             self.rep_user)
        van.receive_unloading(first, {}, self.w.admin, damaged_warehouse=self.damaged_wh)
        order = van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'sound': 4, 'damaged': 2}],
                                             self.rep_user)
        login(self.client, self.w.admin)
        url = reverse('invoicing:unloading_detail', args=[order.pk])
        r = self.client.get(url)
        self.assertEqual(r.context['last_damaged_warehouse_id'], self.damaged_wh.id)
        self.assertContains(r, f'<option value="{self.damaged_wh.id}" selected>')
        self.assertNotIn(self.w.warehouse, r.context['damaged_warehouses'])           # never the sound one
        self.client.post(url, {'action': 'receive', 'damaged_warehouse': ''})           # refused: still pending
        order.refresh_from_db()
        self.assertEqual(order.status, UnloadingOrder.PENDING)
        self.client.post(url, {'action': 'receive', 'damaged_warehouse': self.damaged_wh.id})
        order.refresh_from_db()
        self.assertEqual(order.status, UnloadingOrder.RECEIVED)
        assertInventoryMatchesLedger(self)


class UnloadingCountShortageTests(VanBase):
    def test_counted_less_stays_in_the_van(self):
        self.load(50)
        order = van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'sound': 50}], self.rep_user)
        line = order.lines.get()
        van.receive_unloading(order, {line.id: ('45', '0')}, self.w.admin)
        line.refresh_from_db()
        self.assertEqual(line.shortage_qty, D('5'))
        self.assertEqual((self.in_van(), self.in_wh(self.w.warehouse)), (D('5'), D('45')))   # nothing booked for 5
        from apps.tenant.accounting.models import JournalEntry
        self.assertFalse(JournalEntry.objects.filter(description__contains='فرق').exists())
        assertInventoryMatchesLedger(self)
        # shown on the order, in the orders list and in the rep's day
        login(self.client, self.w.admin)
        r = self.client.get(reverse('invoicing:unloading_detail', args=[order.pk]))
        self.assertContains(r, 'فرق العدّ')
        self.assertContains(r, 'لسه في العربية')
        r = self.client.get(reverse('invoicing:unloading_list') + '?status=ALL')
        self.assertEqual(next(o for o in r.context['orders'] if o.pk == order.pk).shortage, D('5'))
        login(self.client, self.rep_user)
        r = self.client.get(reverse('invoicing:rep_app_day'))
        self.assertEqual([l.shortage_qty for l in r.context['unload_short']], [D('5')])
        self.assertContains(r, 'فرق التفريغ')

    def test_counted_more_than_asked_is_refused(self):
        self.load(10)
        order = van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'sound': 6}], self.rep_user)
        line = order.lines.get()
        with self.assertRaisesMessage(ValidationError, 'أكتر من اللي المندوب'):
            van.receive_unloading(order, {line.id: ('6', '1')}, self.w.admin, damaged_warehouse=self.damaged_wh)
        self.assertEqual(self.in_van(), D('10'))
        assertInventoryMatchesLedger(self)
