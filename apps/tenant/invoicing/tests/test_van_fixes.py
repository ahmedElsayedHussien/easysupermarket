"""Van-sales fixes: damaged goods on unloading, the count shortage, commission before tax, stock held by an
open unloading request. Every test that moves stock ends with assertInventoryMatchesLedger."""
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import (test_reason, assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_user, make_warehouse)
from apps.tenant.invoicing import van_services as van
from apps.tenant.invoicing.models import SalesRep, UnloadingOrder


def to_damaged(rep, product, qty, user):
    """Put ``qty`` of the van into the rep's «توالف العربية» (what «سجّله تالف» does) — damaged goods are
    unloaded from there."""
    from apps.tenant.inventory.transfer_services import post_van_transfer as post_transfer  # a van move, like van_services
    post_transfer(rep.van_warehouse, rep.van_damaged_warehouse,
                  [{'product': product, 'uom': None, 'factor': D('1'), 'qty': D(str(qty)), 'base_qty': D(str(qty))}],
                  user=user)


class VanBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.rep_user = make_user('van_rep_fix', role='SALES_REP', branch=cls.w.branch,
                                 perms=('invoicing.use_rep_app',))
        cls.rep = SalesRep.objects.create(employee=cls.rep_user.employee_profile, source_warehouse=cls.w.warehouse)
        van.ensure_rep_setup(cls.rep, create_van=True, create_treasury=True)
        cls.rep.refresh_from_db()
        cls.damaged_wh = make_warehouse(cls.w.branch, 'مخزن التوالف', is_damaged=True)

    def load(self, qty, product=None, cost=4):
        product = product or self.w.product
        # a real purchase (entry on 1140), so the stock always matches the ledger
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(product, qty, cost)], payment_type='CREDIT')
        order = van.create_loading_request(self.rep, [{'product_id': product.id, 'qty': qty}], self.rep_user)
        van.approve_loading(order, {l.id: l.requested_qty for l in order.lines.all()}, self.w.admin)
        return van.issue_loading(order, self.w.admin)

    def to_damaged(self, qty, product=None):
        to_damaged(self.rep, product or self.w.product, qty, self.w.admin)

    def in_van(self, product=None):
        return van.van_stock(self.rep.van_warehouse).get((product or self.w.product).id) or D('0')

    def in_wh(self, warehouse, product=None):
        return van.van_stock(warehouse).get((product or self.w.product).id) or D('0')


class DamagedGoodsNeedTheirWarehouseTests(VanBase):
    def test_damaged_never_merges_with_sound(self):
        self.load(13)
        self.to_damaged(3)
        order = van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'sound': 10, 'damaged': 3}],
                                             self.rep_user)
        with self.assertRaisesMessage(ValidationError, 'مخزن التوالف'):
            van.receive_unloading(order, {}, self.w.admin)                               # no damaged warehouse
        with self.assertRaisesMessage(ValidationError, 'غير المخزن اللي السليم'):
            van.receive_unloading(order, {}, self.w.admin, damaged_warehouse=self.w.warehouse)
        order.refresh_from_db()
        self.assertEqual(order.status, UnloadingOrder.PENDING)
        self.assertEqual(self.in_van() + self.in_wh(self.rep.van_damaged_warehouse), D('13'))   # nothing moved
        van.receive_unloading(order, {}, self.w.admin, damaged_warehouse=self.damaged_wh)
        self.assertEqual((self.in_wh(self.w.warehouse), self.in_wh(self.damaged_wh), self.in_van(),
                          self.in_wh(self.rep.van_damaged_warehouse)), (D('10'), D('3'), D('0'), D('0')))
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
        self.to_damaged(3)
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


class CommissionBeforeTaxTests(VanBase):
    def test_sales_and_returns_counted_before_tax(self):
        import datetime
        from apps.tenant.invoicing.models import RepCommission
        from apps.tenant.invoicing.rep_services import approve_commission, month_performance
        SalesRep.objects.filter(pk=self.rep.pk).update(commission_rate=D('2'))
        self.rep.refresh_from_db()
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 20, 4)], payment_type='CREDIT')
        today = datetime.date.today()
        sale = make_invoice(self.w, lines=[(self.w.product, 10, 10, 14)], payment_type='CREDIT', sales_rep=self.rep)
        make_invoice(self.w, invoice_type='RETURN_SALE', lines=[(self.w.product, 2, 10, 14)], payment_type='CREDIT',
                     sales_rep=self.rep, parent_invoice=sale)
        self.assertEqual(sale.total_amount, D('114.00'))                         # the tax is on the invoice...
        perf = month_performance([self.rep], today.year, today.month)[self.rep.id]
        self.assertEqual((perf['sales'], perf['returns'], perf['net']), (D('100.00'), D('20.00'), D('80.00')))
        self.assertEqual(perf['commission'], D('1.60'))                         # ...but never in the commission
        c = approve_commission(self.rep, today.year, today.month, self.w.admin)
        self.assertEqual((c.net_sales, c.amount), (D('80.00'), D('1.60')))
        assertInventoryMatchesLedger(self)

    def test_an_already_approved_commission_keeps_its_figures(self):
        import datetime
        from apps.tenant.invoicing.models import RepCommission
        from apps.tenant.invoicing.rep_services import month_performance
        last = datetime.date.today().replace(day=1) - datetime.timedelta(days=1)
        old = RepCommission.objects.create(rep=self.rep, year=last.year, month=last.month, net_sales=D('91.20'),
                                           rate=D('2'), amount=D('1.82'))
        perf = month_performance([self.rep], last.year, last.month)[self.rep.id]
        old.refresh_from_db()
        self.assertEqual((old.net_sales, old.amount), (D('91.20'), D('1.82')))
        self.assertEqual(perf['approved'], old)

    def test_screen_says_before_tax(self):
        login(self.client, self.w.admin)
        self.assertContains(self.client.get(reverse('invoicing:rep_list')), 'صافي المبيعات قبل الضريبة')


class StockHeldByOpenUnloadingTests(VanBase):
    def sell(self, qty):
        return van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': qty}])

    def test_goods_promised_to_the_warehouse_cannot_be_sold(self):
        self.load(10)
        order = van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'sound': 6}], self.rep_user)
        self.assertEqual(van.sellable_van_stock(self.rep)[self.w.product.id], D('4'))
        with self.assertRaisesMessage(ValidationError, 'محجوز في طلبات تفريغ'):
            self.sell(5)
        self.sell(4)
        self.assertEqual(van.sellable_van_stock(self.rep).get(self.w.product.id), None)     # nothing left free
        with self.assertRaisesMessage(ValidationError, 'محجوز في طلبات تفريغ'):         # no double reservation
            van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'sound': 5}], self.rep_user)
        assertInventoryMatchesLedger(self)

    def test_cancelling_the_request_frees_the_goods(self):
        self.load(10)
        order = van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'sound': 6}], self.rep_user)
        with self.assertRaises(ValidationError):
            self.sell(5)
        van.cancel_unloading(order)
        self.sell(5)
        self.assertEqual(self.in_van(), D('5'))
        assertInventoryMatchesLedger(self)

    def test_screens_show_what_can_be_sold(self):
        self.load(10)
        van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'sound': 6}], self.rep_user)
        login(self.client, self.rep_user)
        stock = {p['id']: p['qty'] for p in self.client.get(reverse('invoicing:rep_app_stock')).context['products']}
        self.assertEqual(stock[self.w.product.id], '4')                                   # «العربية»
        sell = {p['id']: p['qty'] for p in self.client.get(reverse('invoicing:rep_app_sell')).context['products_json']}
        self.assertEqual(sell[self.w.product.id], '4')                                    # the sell screen
        unload = {p['id']: p['qty'] for p in self.client.get(reverse('invoicing:rep_app_unloading')).context['products']}
        self.assertEqual(unload[self.w.product.id], '4')                                  # not 10: 6 already held

    def test_receive_still_checks_the_real_stock(self):
        self.load(10)
        order = van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'sound': 6}], self.rep_user)
        van.receive_unloading(order, {}, self.w.admin)                                     # held ≠ blocked for itself
        self.assertEqual((self.in_van(), self.in_wh(self.w.warehouse)), (D('4'), D('6')))
        self.sell(4)
        assertInventoryMatchesLedger(self)


class SellableIsTheSmallerOfGoodAndFreeTests(VanBase):
    def test_expired_goods_held_as_damaged_do_not_cut_the_sellable_ones(self):
        import datetime
        from apps.tenant.inventory.models import InventoryBatch
        self.load(6)
        self.load(4)
        expired = InventoryBatch.objects.filter(warehouse=self.rep.van_warehouse).latest('id')
        self.assertEqual(expired.quantity_remaining, D('4'))
        InventoryBatch.objects.filter(pk=expired.pk).update(expiry_date=datetime.date.today() - datetime.timedelta(days=3))
        van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'sound': 4}], self.rep_user)
        self.assertEqual(van.sellable_van_stock(self.rep)[self.w.product.id], D('6'))   # min(6 good, 10 − 4 held)
        with self.assertRaisesMessage(ValidationError, 'محجوز في طلبات تفريغ'):
            van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 7}])
        van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 6}])
        assertInventoryMatchesLedger(self)


class DamagedWarehouseIsNotStockTests(VanBase):
    """A damaged-goods warehouse (is_damaged) never counts as available stock, never feeds a purchase
    suggestion or a shortage alert, and is never offered to sell or transfer from."""

    def test_ten_sound_and_five_damaged_count_as_ten(self):
        from apps.tenant.invoicing.purchase_orders import reorder_suggestions
        from apps.tenant.inventory.models import Product
        Product.objects.filter(pk=self.w.product.pk).update(min_stock_level=D('12'))
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 15, 4)], payment_type='CREDIT')
        from apps.tenant.inventory.transfer_services import post_transfer
        post_transfer(self.w.warehouse, self.damaged_wh, [{'product': self.w.product, 'uom': None, 'factor': D('1'),
                                                           'qty': D('5'), 'base_qty': D('5')}], user=self.w.admin)
        product = Product.objects.get(pk=self.w.product.pk)
        self.assertEqual(product.get_stock(), D('10'))                                  # not 15
        self.assertEqual(product.get_stock(self.damaged_wh), D('5'))                   # still on record there
        suggestion = {s['product'].id: s for s in reorder_suggestions(self.w.warehouse)}[product.id]
        self.assertEqual(suggestion['stock'], D('10'))
        with self.assertRaisesMessage(ValidationError, 'مالوش اقتراحات'):
            reorder_suggestions(self.damaged_wh)
        assertInventoryMatchesLedger(self)                                               # its value stays in 1140

    def test_never_offered_to_sell_or_buy_but_may_be_transferred_from(self):
        from apps.tenant.invoicing.models import POSSession
        POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.admin)   # POS needs a shift
        login(self.client, self.w.admin)
        self.assertNotIn(self.damaged_wh, list(self.client.get(reverse('invoicing:pos')).context['warehouses']))
        self.assertNotIn(self.damaged_wh, list(self.client.get(reverse('invoicing:purchase_invoice')).context['warehouses']))
        r = self.client.get(reverse('inventory:transfer_stock'))
        self.assertIn(self.damaged_wh, list(r.context['sources']))      # «رجوع للسليم»: Dr 1140 / Cr 1141
        from apps.tenant.invoicing.forms import QuotationForm
        self.assertNotIn(self.damaged_wh, list(QuotationForm().fields['warehouse'].queryset))

    def test_a_sale_from_a_damaged_warehouse_is_refused(self):
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 5, 4)], payment_type='CREDIT',
                     warehouse=self.damaged_wh)
        with self.assertRaisesMessage(ValidationError, 'مخزن التوالف'):
            make_invoice(self.w, lines=[(self.w.product, 1, 10)], warehouse=self.damaged_wh)

    def test_unloading_accepts_only_a_damaged_goods_warehouse(self):
        other = make_warehouse(self.w.branch, 'مخزن عادي')
        self.load(3)
        self.to_damaged(3)
        order = van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'damaged': 3}], self.rep_user)
        with self.assertRaisesMessage(ValidationError, 'مش مخزن توالف'):
            van.receive_unloading(order, {}, self.w.admin, damaged_warehouse=other)
        login(self.client, self.w.admin)
        r = self.client.get(reverse('invoicing:unloading_detail', args=[order.pk]))
        self.assertEqual(r.context['damaged_warehouses'], [self.damaged_wh])


class VanDamagedWarehouseTests(VanBase):
    def test_every_van_gets_its_damaged_store(self):
        from apps.tenant.inventory.models import Warehouse
        dmg = self.rep.van_damaged_warehouse
        self.assertIsNotNone(dmg)
        self.assertTrue(dmg.is_damaged)
        self.assertEqual(dmg.branch_id, self.rep.van_warehouse.branch_id)
        self.assertIn('توالف عربية', dmg.name)
        count = Warehouse.objects.count()
        van.ensure_rep_setup(self.rep)                                  # once only
        self.assertEqual(Warehouse.objects.count(), count)
        self.assertNotEqual(van.default_source_warehouse(self.rep), dmg)
        from apps.tenant.invoicing.rep_views import _source_warehouses
        self.assertNotIn(dmg, list(_source_warehouses()))               # never loaded from

    def test_existing_reps_get_it_from_the_migration(self):
        import importlib
        from django.apps import apps
        from apps.tenant.invoicing.models import SalesRep
        other = make_user('old_rep', role='SALES_REP', branch=self.w.branch)
        rep = SalesRep.objects.create(employee=other.employee_profile)
        van.ensure_rep_setup(rep, create_van=True)
        SalesRep.objects.filter(pk=rep.pk).update(van_damaged_warehouse=None)     # as before the migration
        mig = importlib.import_module('apps.tenant.invoicing.migrations.0038_rep_van_damaged_warehouse')
        # with the HISTORICAL models, as migrate runs it (they have no methods: no get_full_name)
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        historical = MigrationExecutor(connection).loader.project_state(
            ('invoicing', '0038_rep_van_damaged_warehouse')).apps
        other.first_name, other.last_name = 'سعيد', 'علي'
        other.save()
        mig.create_van_damaged_warehouses(historical, None)
        rep.refresh_from_db()
        self.assertTrue(rep.van_damaged_warehouse.is_damaged)
        self.assertNotIn('__', rep.van_damaged_warehouse.name)
        self.assertEqual(rep.van_damaged_warehouse.name, 'توالف عربية سعيد علي')


class DamagedCustomerReturnTests(VanBase):
    """A rep's customer return: each line SOUND (back into the van, sold again) or DAMAGED (into the rep's
    «توالف العربية», never sold, until unloaded and written off). The money is the same either way."""

    def setUp(self):
        self.load(10)
        self.sale = van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 5}],
                                 partner=self.w.customer, payment='CREDIT')

    def give_back(self, sound, damaged):
        rows = []
        if sound:
            rows.append({'product_id': self.w.product.id, 'qty': sound, 'condition': 'SOUND'})
        if damaged:
            rows.append({'product_id': self.w.product.id, 'qty': damaged, 'condition': 'DAMAGED'})
        return van.rep_return(self.rep, self.rep_user, rows, self.w.customer, refund='CREDIT', invoice=self.sale,
                              reason=test_reason('RETURN'))

    def balance(self):
        from apps.tenant.partners.balances import ledger_balance_map
        return ledger_balance_map([self.w.customer])[self.w.customer.pk][0]

    def test_sound_is_sold_again_damaged_is_not(self):
        before = self.balance()
        ret = self.give_back(3, 2)
        lines = {l.return_condition: l for l in ret.lines.all()}
        self.assertEqual(set(lines), {'SOUND', 'DAMAGED'})
        dmg = self.rep.van_damaged_warehouse
        self.assertEqual((self.in_van(), self.in_wh(dmg)), (D('8'), D('2')))           # 5 left + 3 sound / 2 damaged
        self.assertEqual(van.sellable_van_stock(self.rep)[self.w.product.id], D('8'))  # the 2 damaged never count
        self.assertEqual(before - self.balance(), ret.total_amount)                     # credited all 5, either way
        from apps.tenant.inventory.models import InventoryBatch
        self.assertTrue(InventoryBatch.objects.filter(warehouse=dmg, batch_number=f'مرتجع تالف {ret.invoice_number}')
                        .exists())
        self.assertTrue(InventoryBatch.objects.filter(warehouse=self.rep.van_warehouse,
                                                      batch_number=f'مرتجع سليم {ret.invoice_number}').exists())
        van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 8}])   # the sound ones sell
        with self.assertRaisesMessage(ValidationError, 'مش كفاية'):
            van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 1}])  # damaged never
        assertInventoryMatchesLedger(self)

    def test_cancel_takes_each_line_out_of_its_own_store(self):
        from apps.tenant.core.tests.factories import cancel_invoice
        ret = self.give_back(3, 2)
        cancel_invoice(ret.id, user=self.w.admin)
        self.assertEqual((self.in_van(), self.in_wh(self.rep.van_damaged_warehouse)), (D('5'), D('0')))
        from apps.tenant.inventory.models import StockMovement
        self.assertTrue(StockMovement.objects.filter(movement_type='CANCEL_OUT',
                                                     warehouse=self.rep.van_damaged_warehouse).exists())
        assertInventoryMatchesLedger(self)

    def test_cancel_refused_once_the_damaged_goods_left_the_van_store(self):
        from apps.tenant.inventory.transfer_services import post_van_transfer as post_transfer  # a van move, like van_services
        from apps.tenant.core.tests.factories import cancel_invoice
        ret = self.give_back(0, 2)
        post_transfer(self.rep.van_damaged_warehouse, self.damaged_wh,
                      [{'product': self.w.product, 'uom': None, 'factor': D('1'), 'qty': D('2'), 'base_qty': D('2')}],
                      user=self.w.admin)
        with self.assertRaises((ValueError, ValidationError)):
            cancel_invoice(ret.id, user=self.w.admin)
        ret.refresh_from_db()
        self.assertEqual(ret.status, 'POSTED')
        assertInventoryMatchesLedger(self)

    def test_screen_offers_the_choice(self):
        login(self.client, self.rep_user)
        r = self.client.get(reverse('invoicing:rep_app_sell') + '?mode=return')
        self.assertContains(r, 'setCondition')
        self.assertContains(r, 'توالف العربية')


class UnloadingDamagedFromVanStoreTests(VanBase):
    def test_damaged_come_from_the_van_store_and_never_hold_sellable_stock(self):
        self.load(7)
        self.to_damaged(2)                                                       # 5 in the van, 2 damaged
        order = van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'damaged': 2}],
                                             self.rep_user)
        self.assertEqual(order.damaged_from_warehouse, self.rep.van_damaged_warehouse)
        self.assertEqual(van.sellable_van_stock(self.rep)[self.w.product.id], D('5'))  # damaged never hold sellable
        with self.assertRaisesMessage(ValidationError, 'سجّله تالف'):                  # nothing damaged left to promise
            van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'damaged': 1}], self.rep_user)
        van.receive_unloading(order, {}, self.w.admin, damaged_warehouse=self.damaged_wh)
        self.assertEqual((self.in_van(), self.in_wh(self.rep.van_damaged_warehouse), self.in_wh(self.damaged_wh)),
                         (D('5'), D('0'), D('2')))
        assertInventoryMatchesLedger(self)

    def test_damaged_return_unloaded_then_cancel_is_refused(self):
        from apps.tenant.core.tests.factories import cancel_invoice
        self.load(10)
        sale = van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 4}],
                            partner=self.w.customer, payment='CREDIT')
        ret = van.rep_return(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 2,
                                                        'condition': 'DAMAGED'}], self.w.customer, refund='CREDIT',
                             invoice=sale, reason=test_reason('RETURN'))
        order = van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'damaged': 2}],
                                             self.rep_user)
        van.receive_unloading(order, {}, self.w.admin, damaged_warehouse=self.damaged_wh)
        with self.assertRaises((ValueError, ValidationError)):
            cancel_invoice(ret.id, user=self.w.admin)
        ret.refresh_from_db()
        self.assertEqual(ret.status, 'POSTED')
        self.assertEqual(self.in_wh(self.damaged_wh), D('2'))
        assertInventoryMatchesLedger(self)

    def test_open_requests_keep_the_old_behaviour_after_the_migration(self):
        import importlib
        from django.apps import apps
        self.load(4)
        order = van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'sound': 4}], self.rep_user)
        UnloadingOrder.objects.filter(pk=order.pk).update(damaged_from_warehouse=None)       # as before
        importlib.import_module('apps.tenant.invoicing.migrations.0040_unloading_damaged_from') \
            .pending_take_damaged_from_the_van(apps, None)
        order.refresh_from_db()
        self.assertEqual(order.damaged_from_warehouse_id, order.from_warehouse_id)

    def test_rep_screen_lists_sound_and_damaged_separately(self):
        self.load(6)
        self.to_damaged(2)
        login(self.client, self.rep_user)
        p = {x['id']: x for x in self.client.get(reverse('invoicing:rep_app_unloading')).context['products']}
        self.assertEqual((p[self.w.product.id]['qty_sound'], p[self.w.product.id]['qty_damaged']), ('4', '2'))


class MarkDamagedAndRestoreTests(VanBase):
    def test_mark_damaged_moves_it_out_of_selling_with_a_reason(self):
        self.load(10)
        with self.assertRaisesMessage(ValidationError, 'السبب'):
            van.mark_damaged(self.rep, self.w.product.id, 3, '', self.rep_user)
        with self.assertRaisesMessage(ValidationError, 'مش كفاية'):
            van.mark_damaged(self.rep, self.w.product.id, 11, 'اتكسر', self.rep_user)
        c = van.mark_damaged(self.rep, self.w.product.id, 3, 'اتكسر في التحميل', self.rep_user)
        self.assertEqual((c.kind, c.status), ('MARK_DAMAGED', 'DONE'))
        self.assertEqual((self.in_van(), self.in_wh(self.rep.van_damaged_warehouse)), (D('7'), D('3')))
        self.assertEqual(van.sellable_van_stock(self.rep)[self.w.product.id], D('7'))
        login(self.client, self.rep_user)
        r = self.client.get(reverse('invoicing:rep_app_day'))
        self.assertEqual(list(r.context['condition_changes']), [c])                   # its own item in the day
        self.assertContains(r, 'اتكسر في التحميل')
        assertInventoryMatchesLedger(self)

    def test_restore_needs_the_supervisor(self):
        self.load(10)
        van.mark_damaged(self.rep, self.w.product.id, 3, 'اتكسر', self.rep_user)
        req = van.request_restore(self.rep, self.w.product.id, 2, 'طلع سليم', self.rep_user)
        self.assertEqual(req.status, 'PENDING')
        self.assertEqual(self.in_van(), D('7'))                                         # nothing moved yet
        with self.assertRaisesMessage(ValidationError, 'ينفع يرجع منه 1'):            # 2 of 3 already asked
            van.request_restore(self.rep, self.w.product.id, 2, 'تاني', self.rep_user)
        url = reverse('invoicing:van_condition_changes')
        login(self.client, self.rep_user)
        self.assertEqual(self.client.post(url, {'id': req.id, 'action': 'approve'}).status_code, 302)
        req.refresh_from_db()
        self.assertEqual(req.status, 'PENDING')                                         # the rep can't approve it
        supervisor = make_user('van_supervisor', role='ADMIN', branch=self.w.branch)
        login(self.client, supervisor)
        self.assertContains(self.client.get(url), 'طلع سليم')
        self.client.post(url, {'id': req.id, 'action': 'approve'})
        req.refresh_from_db()
        self.assertEqual(req.status, 'DONE')
        self.assertEqual((self.in_van(), self.in_wh(self.rep.van_damaged_warehouse)), (D('9'), D('1')))
        van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 9}])   # sold again
        assertInventoryMatchesLedger(self)

    def test_rejected_restore_moves_nothing(self):
        self.load(5)
        van.mark_damaged(self.rep, self.w.product.id, 2, 'اتكسر', self.rep_user)
        req = van.request_restore(self.rep, self.w.product.id, 2, 'يمكن سليم', self.rep_user)
        van.decide_restore(req, False, self.w.admin)
        req.refresh_from_db()
        self.assertEqual((req.status, req.transfer_id), ('REJECTED', None))
        self.assertEqual(self.in_wh(self.rep.van_damaged_warehouse), D('2'))
        with self.assertRaisesMessage(ValidationError, 'اتقرر'):
            van.decide_restore(req, True, self.w.admin)
        assertInventoryMatchesLedger(self)

    def test_the_permission_is_on_the_user_screen(self):
        from apps.tenant.core.permission_catalog import ALL_PERMS, catalog_permissions
        self.assertIn('invoicing.approve_vanconditionchange', ALL_PERMS)
        self.assertIn('invoicing.approve_vanconditionchange', catalog_permissions())
