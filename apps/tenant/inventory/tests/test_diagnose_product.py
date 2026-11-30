"""manage.py diagnose_product: read-only; shows where an item's stock and opening balances sit."""
import io
from decimal import Decimal as D

from django.core.management import call_command
from django.test import TestCase

from apps.tenant.core.tests.factories import build_world, make_invoice, make_warehouse
from apps.tenant.inventory.models import InventoryBatch, Product


class DiagnoseProductTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def run_cmd(self, *args):
        out = io.StringIO()
        call_command('diagnose_product', *args, stdout=out)
        return out.getvalue()

    def test_stock_per_warehouse_with_its_flags_and_history(self):
        from apps.tenant.services.opening_stock_service import update_or_create_product_opening_stock
        dmg = make_warehouse(self.w.branch, 'توالف الفرع', is_damaged=True)
        update_or_create_product_opening_stock(self.w.product, self.w.warehouse, D('5'), D('4'), user=self.w.admin)
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 3, 4)], payment_type='CREDIT',
                     warehouse=dmg)
        before = InventoryBatch.objects.count()
        out = self.run_cmd('--q', self.w.product.name)
        self.assertIn(f'#{self.w.product.pk} {self.w.product.name}', out)
        self.assertIn('مخزن توالف', out)                                         # the damaged warehouse flagged
        self.assertIn('دفعات رصيد أول المدة', out)
        self.assertIn(self.w.warehouse.name, out)
        self.assertEqual(InventoryBatch.objects.count(), before)                  # read only

    def test_suspects_without_a_name(self):
        hidden = Product.objects.get(pk=self.w.product2.pk)
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(hidden, 2, 30)], payment_type='CREDIT')
        Product.objects.filter(pk=hidden.pk).update(is_active=False)
        out = self.run_cmd('--suspects')
        self.assertIn('أصناف مش نشطة وعليها رصيد (1)', out)
        self.assertIn(hidden.name, out)

    def test_unknown_name(self):
        self.assertIn('مفيش صنف', self.run_cmd('--q', 'مفيش حاجة بالاسم ده'))
