"""«تالف» in the return from an invoice (POS / ordinary sales): a damaged line goes to the branch's damaged-goods
warehouse (is_damaged), never silently back into the sellable warehouse; no damaged warehouse -> refused."""
import json
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_warehouse)
from apps.tenant.invoicing.models import Invoice


class _ReturnBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        for p in (self.w.product, self.w.product2):
            make_invoice(self.w, invoice_type='PURCHASE', lines=[(p, 10, 4)], payment_type='CREDIT')
        self.sale = make_invoice(self.w, lines=[(self.w.product, 5, 10), (self.w.product2, 5, 50)],
                                 payment_type='CREDIT')
        self.lines = {l.product_id: l for l in self.sale.lines.all()}
        login(self.client, self.w.admin)

    def give_back(self, items):
        return self.client.post(reverse('invoicing:process_invoice_return', args=[self.sale.id]),
                                data=json.dumps({'items': items, 'payment_type': 'CREDIT'}),
                                content_type='application/json').json()

    def stock(self, product, warehouse):
        return product.get_stock(warehouse)


class PosDamagedReturnTests(_ReturnBase):

    def test_sound_back_to_sell_damaged_to_the_branch_damaged_warehouse(self):
        dmg = make_warehouse(self.w.branch, 'توالف الفرع', is_damaged=True)
        data = self.give_back([
            {'line_id': self.lines[self.w.product.id].id, 'quantity': 3, 'condition': 'SOUND'},
            {'line_id': self.lines[self.w.product2.id].id, 'quantity': 2, 'condition': 'DAMAGED'}])
        self.assertEqual(data.get('status'), 'success', data)
        ret = Invoice.objects.get(invoice_type=Invoice.RETURN_SALE)
        self.assertEqual({l.product_id: l.return_condition for l in ret.lines.all()},
                         {self.w.product.id: 'SOUND', self.w.product2.id: 'DAMAGED'})
        self.assertEqual(self.stock(self.w.product, self.w.warehouse), D('8'))           # 5 left + 3 sound
        self.assertEqual(self.stock(self.w.product2, self.w.warehouse), D('5'))          # damaged NOT back here
        self.assertEqual(self.stock(self.w.product2, dmg), D('2'))
        self.assertEqual(self.w.product2.get_stock(), D('5'))                            # never available stock
        assertInventoryMatchesLedger(self)

    def test_refused_when_the_branch_has_no_damaged_warehouse(self):
        data = self.give_back([{'line_id': self.lines[self.w.product2.id].id, 'quantity': 2, 'condition': 'DAMAGED'}])
        self.assertEqual(data.get('status'), 'error')
        self.assertIn('مالوش مخزن توالف', data['message'])
        self.assertFalse(Invoice.objects.filter(invoice_type=Invoice.RETURN_SALE).exists())
        self.assertEqual(self.lines[self.w.product2.id].__class__.objects.get(
            pk=self.lines[self.w.product2.id].pk).returned_quantity, D('0'))
        assertInventoryMatchesLedger(self)

    def test_cancel_takes_it_out_of_the_damaged_warehouse(self):
        from apps.tenant.services.invoice_service import cancel_invoice
        dmg = make_warehouse(self.w.branch, 'توالف الفرع', is_damaged=True)
        self.give_back([{'line_id': self.lines[self.w.product2.id].id, 'quantity': 2, 'condition': 'DAMAGED'}])
        ret = Invoice.objects.get(invoice_type=Invoice.RETURN_SALE)
        cancel_invoice(ret.id, user=self.w.admin)
        self.assertEqual(self.stock(self.w.product2, dmg), D('0'))
        self.assertEqual(self.stock(self.w.product2, self.w.warehouse), D('5'))
        assertInventoryMatchesLedger(self)

    def test_the_window_offers_the_choice(self):
        r = self.client.get(reverse('invoicing:invoice_detail', args=[self.sale.id]))
        self.assertContains(r, 'return-condition')
        self.assertContains(r, 'تالف — لمخزن التوالف')


class BranchDefaultDamagedWarehouseTests(_ReturnBase):
    """Several damaged warehouses in a branch: the default (Branch.damaged_warehouse) decides — never the oldest."""

    def test_two_damaged_warehouses_need_a_default(self):
        first = make_warehouse(self.w.branch, 'توالف 1', is_damaged=True)
        second = make_warehouse(self.w.branch, 'توالف 2', is_damaged=True)
        line = {'line_id': self.lines[self.w.product2.id].id, 'quantity': 2, 'condition': 'DAMAGED'}
        data = self.give_back([line])
        self.assertEqual(data.get('status'), 'error')
        self.assertIn('حدد مخزن التوالف الافتراضي للفرع', data['message'])
        self.assertFalse(Invoice.objects.filter(invoice_type=Invoice.RETURN_SALE).exists())
        self.w.branch.damaged_warehouse = second
        self.w.branch.save(update_fields=['damaged_warehouse'])
        self.assertEqual(self.give_back([line]).get('status'), 'success')
        self.assertEqual((self.w.product2.get_stock(second), self.w.product2.get_stock(first)), (D('2'), D('0')))
        assertInventoryMatchesLedger(self)

    def test_the_branch_screen_offers_only_its_damaged_warehouses(self):
        from apps.tenant.core.forms import BranchForm
        own = make_warehouse(self.w.branch, 'توالف الفرع', is_damaged=True)
        from apps.tenant.core.tests.factories import make_branch
        other_branch = make_branch('فرع تاني')
        make_warehouse(other_branch, 'توالف فرع تاني', is_damaged=True)
        choices = list(BranchForm(instance=self.w.branch).fields['damaged_warehouse'].queryset)
        self.assertEqual(choices, [own])                     # not the sound one, not another branch's


class SerialDamagedReturnTests(TestCase):
    """A serial-numbered unit returned «تالف» goes to the branch's damaged-goods warehouse (like any damaged line),
    is never sellable from the shop, and cancelling the return takes it out of there."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        from apps.tenant.core.tests.factories import make_product
        from apps.tenant.inventory.models import SerialItem
        from apps.tenant.invoicing.models import InvoiceLine
        from apps.tenant.services.invoice_service import confirm_invoice
        self.phone = make_product(self.w.category, 'موبايل سيريال', barcode='6221000000932', product_type='SERIALIZED')
        self.serial = SerialItem.objects.create(product=self.phone, imei_1='356938035643828', actual_cost=D('5000'))
        for kind, price in (('PURCHASE', '5000'), ('SALE', '6000')):
            inv = make_invoice(self.w, invoice_type=kind, lines=[], confirm=False)
            InvoiceLine.objects.create(invoice=inv, product=self.phone, quantity=D('1'), unit_price=D(price),
                                       serial_item=self.serial)
            inv.recalculate_totals()
            Invoice.objects.filter(pk=inv.pk).update(paid_cash=inv.total_amount)
            if kind == 'PURCHASE':                         # a cash purchase never takes the treasury below zero
                from apps.tenant.core.tests.factories import _fund_for
                _fund_for(self.w.treasury, inv.total_amount)
            confirm_invoice(inv.id)
        self.sale = inv
        self.line = inv.lines.get()
        login(self.client, self.w.admin)

    def give_back(self, condition):
        return self.client.post(reverse('invoicing:process_invoice_return', args=[self.sale.id]),
                                data=json.dumps({'items': [{'line_id': self.line.id, 'quantity': 1,
                                                            'serial_id': self.serial.id, 'condition': condition}],
                                                 'payment_type': 'CREDIT'}),
                                content_type='application/json').json()

    def test_damaged_serial_goes_to_the_damaged_warehouse_and_cannot_be_sold_from_the_shop(self):
        from apps.tenant.invoicing.models import InvoiceLine
        from apps.tenant.services.invoice_service import confirm_invoice
        dmg = make_warehouse(self.w.branch, 'توالف الفرع', is_damaged=True)
        data = self.give_back('DAMAGED')
        self.assertEqual(data.get('status'), 'success', data)
        self.serial.refresh_from_db()
        self.assertEqual((self.serial.warehouse_id, self.serial.is_sold), (dmg.id, False))
        self.assertEqual(Invoice.objects.get(invoice_type=Invoice.RETURN_SALE).lines.get().return_condition, 'DAMAGED')
        assertInventoryMatchesLedger(self)
        resale = make_invoice(self.w, lines=[], confirm=False)                    # from the shop: not there
        InvoiceLine.objects.create(invoice=resale, product=self.phone, quantity=D('1'), unit_price=D('6000'),
                                   serial_item=self.serial)
        resale.recalculate_totals()
        with self.assertRaisesRegex(Exception, "المتاح: 0"):            # the shop does not count it at all
            confirm_invoice(resale.id)
        self.serial.refresh_from_db()
        self.assertEqual(self.serial.warehouse_id, dmg.id)

    def test_cancelling_the_damaged_return_takes_it_out_of_the_damaged_warehouse(self):
        from apps.tenant.inventory.models import StockMovement
        from apps.tenant.services.invoice_service import cancel_invoice
        dmg = make_warehouse(self.w.branch, 'توالف الفرع', is_damaged=True)
        self.give_back('DAMAGED')
        cancel_invoice(Invoice.objects.get(invoice_type=Invoice.RETURN_SALE).id, user=self.w.admin)
        self.serial.refresh_from_db()
        self.assertEqual((self.serial.warehouse_id, self.serial.is_sold), (None, True))
        self.assertTrue(StockMovement.objects.filter(product=self.phone, warehouse=dmg,
                                                     movement_type='CANCEL_OUT').exists())
        assertInventoryMatchesLedger(self)

    def test_sound_serial_goes_back_to_the_shop(self):
        make_warehouse(self.w.branch, 'توالف الفرع', is_damaged=True)
        self.assertEqual(self.give_back('SOUND').get('status'), 'success')
        self.serial.refresh_from_db()
        self.assertEqual((self.serial.warehouse_id, self.serial.is_sold), (self.w.warehouse.id, False))
        assertInventoryMatchesLedger(self)

    def test_the_returned_unit_comes_back_on_1140_at_its_cost(self):
        """The unit's cost goes back on the inventory account and off cost of sales — not left as a 5000
        «cost adjustment» (the serial has no batch, so the batches-vs-1140 check never saw it)."""
        from django.db.models import Sum
        from apps.tenant.accounting.models import JournalItem
        from apps.tenant.inventory.models import StockMovement
        from apps.tenant.inventory.stock_value import inventory_account_ids

        def net(**f):
            agg = JournalItem.objects.filter(entry__status='POSTED', **f).aggregate(d=Sum('debit'), c=Sum('credit'))
            return (agg['d'] or D('0')) - (agg['c'] or D('0'))
        self.assertEqual(self.give_back('SOUND').get('status'), 'success')
        ret = Invoice.objects.get(invoice_type=Invoice.RETURN_SALE)
        self.assertEqual(ret.lines.get().cogs_amount, D('5000'))
        self.assertEqual(net(account_id__in=inventory_account_ids()), D('5000'))   # bought, sold, back
        self.assertEqual(net(account__code='5100'), D('0'))                          # sold, then returned
        self.assertFalse(StockMovement.objects.filter(movement_type__in=('COST_ADJ_IN', 'COST_ADJ_OUT')).exists())
        assertInventoryMatchesLedger(self)

    def test_refused_without_a_damaged_warehouse(self):
        data = self.give_back('DAMAGED')
        self.assertEqual(data.get('status'), 'error')
        self.assertIn('مالوش مخزن توالف', data['message'])
        self.assertFalse(Invoice.objects.filter(invoice_type=Invoice.RETURN_SALE).exists())
        self.serial.refresh_from_db()
        self.assertTrue(self.serial.is_sold)
        assertInventoryMatchesLedger(self)

    def test_the_window_offers_the_choice_on_a_serial_line(self):
        r = self.client.get(reverse('invoicing:invoice_detail', args=[self.sale.id]))
        self.assertContains(r, 'return-toggle-btn')
        self.assertContains(r, 'تالف — لمخزن التوالف')

    def test_the_line_records_the_warehouse_the_unit_really_went_to(self):
        dmg = make_warehouse(self.w.branch, 'توالف الفرع', is_damaged=True)
        self.give_back('DAMAGED')
        self.line.refresh_from_db()
        self.assertEqual(self.line.stock_warehouse_id, self.w.warehouse.id)                 # the sale: from the shop
        ret_line = Invoice.objects.get(invoice_type=Invoice.RETURN_SALE).lines.get()
        self.assertEqual(ret_line.stock_warehouse_id, dmg.id)                               # the return: damaged

    def test_cancel_reads_the_line_and_an_old_line_falls_back_to_the_movement(self):
        from apps.tenant.invoicing.models import InvoiceLine
        from apps.tenant.services.invoice_service import cancel_invoice
        dmg = make_warehouse(self.w.branch, 'توالف الفرع', is_damaged=True)
        self.give_back('DAMAGED')
        ret = Invoice.objects.get(invoice_type=Invoice.RETURN_SALE)
        InvoiceLine.objects.filter(invoice=ret).update(stock_warehouse=None)               # as confirmed before
        other = make_warehouse(self.w.branch, 'توالف تاني', is_damaged=True)                # the default changes
        self.w.branch.damaged_warehouse = other
        self.w.branch.save(update_fields=['damaged_warehouse'])
        cancel_invoice(ret.id, user=self.w.admin)
        self.serial.refresh_from_db()
        self.assertEqual((self.serial.warehouse_id, self.serial.is_sold), (None, True))
        assertInventoryMatchesLedger(self)

    def test_the_pos_refuses_to_sell_a_damaged_serial(self):
        from apps.tenant.invoicing.models import POSSession
        dmg = make_warehouse(self.w.branch, 'توالف الفرع', is_damaged=True)
        self.give_back('DAMAGED')
        POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.admin)
        sales = Invoice.objects.filter(invoice_type=Invoice.SALE).count()
        for warehouse in (self.w.warehouse, dmg):                     # from the shop, or straight from damaged
            with self.subTest(warehouse=warehouse.name):
                r = self.client.post(reverse('invoicing:complete_sale'), content_type='application/json', data=json.dumps({
                    'idempotency_key': str(__import__('uuid').uuid4()),
                    'cart': [{'product_id': self.phone.id, 'quantity': 1, 'serial_item_id': self.serial.id}],
                    'payment_type': 'CASH', 'warehouse_id': warehouse.id, 'branch_id': self.w.branch.id,
                    'treasury_id': self.w.treasury.id, 'invoice_type': 'SALE', 'discount_percentage': 0}))
                self.assertFalse(r.json().get('success'), r.json())
        self.assertEqual(Invoice.objects.filter(invoice_type=Invoice.SALE, status=Invoice.POSTED).count(), sales)
        self.serial.refresh_from_db()
        self.assertEqual((self.serial.warehouse_id, self.serial.is_sold), (dmg.id, False))
        assertInventoryMatchesLedger(self)
