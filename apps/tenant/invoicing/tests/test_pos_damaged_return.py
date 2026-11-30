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
