"""A purchase invoice's SERVICE lines (transport, installation…) are an expense — the service product's own expense
account, else «مصروفات خدمات مشتراة» (5270, ربط الحسابات) — never the inventory account (1140): 1140 moves by the
goods only, the batch costs the goods only, and no cost adjustment movement is needed. A purchase return and a
cancellation reverse both on the same accounts."""
from decimal import Decimal as D

from django.db.models import Sum
from django.test import TestCase

from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, make_invoice, make_product)

COST_ADJ = ('COST_ADJ_IN', 'COST_ADJ_OUT')


def net(account):
    from apps.tenant.accounting.models import JournalItem
    agg = JournalItem.objects.filter(account=account, entry__status='POSTED').aggregate(d=Sum('debit'),
                                                                                       c=Sum('credit'))
    return (agg['d'] or D('0')) - (agg['c'] or D('0'))


class PurchaseServiceLinesTests(TestCase):
    def setUp(self):
        from apps.tenant.accounting.promotions_account import purchased_services_account
        from apps.tenant.services.journal_service import _get_system_account
        self.w = build_world()
        self.transport = make_product(self.w.category, 'نقل', barcode='6221000000771', product_type='SERVICE',
                                      is_taxable=False)
        self.inventory = _get_system_account('1140')
        self.services = purchased_services_account()

    def buy(self):
        return make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 10, 100), (self.transport, 1, 100)],
                            payment_type='CREDIT')

    def assert_no_cost_adjustment(self):
        from apps.tenant.inventory.models import StockMovement
        self.assertFalse(StockMovement.objects.filter(movement_type__in=COST_ADJ).exists())

    def test_goods_to_inventory_the_service_to_its_expense(self):
        from apps.tenant.inventory.models import InventoryBatch
        self.buy()
        self.assertEqual((net(self.inventory), net(self.services)), (D('1000'), D('100')))
        batch = InventoryBatch.objects.get(product=self.w.product)
        self.assertEqual(batch.unit_cost, D('100'))                           # 1000 ÷ 10
        self.assertFalse(InventoryBatch.objects.filter(product=self.transport).exists())
        self.assert_no_cost_adjustment()
        assertInventoryMatchesLedger(self)

    def test_a_service_with_its_own_expense_account(self):
        from apps.tenant.accounting.models import Account
        own = Account.objects.create(code='5299', name='مصاريف نقل', account_type=Account.EXPENSE,
                                     parent=Account.objects.get(code='5200'))
        self.transport.expense_account = own
        self.transport.save(update_fields=['expense_account'])
        self.buy()
        self.assertEqual((net(self.inventory), net(own), net(self.services)), (D('1000'), D('100'), D('0')))
        self.assert_no_cost_adjustment()
        assertInventoryMatchesLedger(self)

    def test_a_purchase_return_reverses_both(self):
        bought = self.buy()
        make_invoice(self.w, 'RETURN_PURCHASE', lines=[(self.w.product, 10, 100), (self.transport, 1, 100)],
                     payment_type='CREDIT', parent_invoice=bought)
        self.assertEqual((net(self.inventory), net(self.services)), (D('0'), D('0')))
        self.assert_no_cost_adjustment()
        assertInventoryMatchesLedger(self)

    def test_a_cancellation_reverses_both(self):
        from apps.tenant.services.invoice_service import cancel_invoice
        bought = self.buy()
        cancel_invoice(bought.id, user=self.w.admin)
        self.assertEqual((net(self.inventory), net(self.services)), (D('0'), D('0')))
        self.assert_no_cost_adjustment()
        assertInventoryMatchesLedger(self)

    def test_the_product_form_keeps_an_expense_account_for_a_service_only(self):
        from apps.tenant.inventory.forms import ProductForm
        form = ProductForm(instance=self.w.product)
        self.assertIn('expense_account', form.fields)
        self.assertTrue(all(a.account_type == 'EXPENSE' and a.is_leaf_node()
                            for a in form.fields['expense_account'].queryset))
