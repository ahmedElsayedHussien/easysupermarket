"""مراجعة المخزون: فرق الجرد على لقطة وقت العد، مخازن العربيات، صلاحية الفرع، وإدخال التسوية."""
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_branch,
                                              make_invoice, make_user, make_warehouse)
from apps.tenant.inventory.models import StockAdjustment, StockTransfer

TODAY = timezone.localdate()
PERMS = ('inventory.view_stockadjustment', 'inventory.add_stockadjustment', 'inventory.change_stockadjustment',
         'inventory.perform_stocktake', 'inventory.view_stocktransfer', 'inventory.add_stocktransfer')


class Base(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.keeper = make_user(role='INVENTORY', branch=cls.w.branch, perms=PERMS)
        make_invoice(cls.w, invoice_type='PURCHASE', lines=[(cls.w.product, 100, 4)], payment_type='CREDIT')

    def stock(self):
        return self.w.product.get_stock(warehouse=self.w.warehouse)

    def count(self, physical, warehouse=None, user=None):
        login(self.client, user or self.keeper)
        self.client.post(reverse('inventory:stocktake'), {
            'warehouse': (warehouse or self.w.warehouse).pk, 'reason': 'جرد', 'date': TODAY.isoformat(),
            'action': 'save', 'product_id[]': [self.w.product.pk], 'physical_qty[]': [str(physical)],
            'unit_cost[]': ['']})
        return StockAdjustment.objects.filter(adjustment_type='STOCKTAKE').order_by('-pk').first()

    def confirm(self, adj, user=None):
        login(self.client, user or self.keeper)
        return self.client.post(reverse('inventory:adjustment_confirm', args=[adj.pk]))


class StocktakeSnapshotTests(Base):
    """1) the variance is the count against the book quantity when it was counted, not at confirmation."""

    def test_a_sale_after_the_count_is_no_false_gain(self):
        adj = self.count(100)                                       # book 100, counted 100
        self.assertIsNotNone(adj.counted_at)
        make_invoice(self.w, lines=[(self.w.product, 5, 10)])        # 5 sold before confirming
        page = self.client.get(reverse('inventory:adjustment_detail', args=[adj.pk]))
        self.assertEqual(page.context['moved_since'], 1)
        self.confirm(adj)
        self.assertEqual(StockAdjustment.objects.get(pk=adj.pk).status, 'POSTED')
        self.assertEqual(self.stock(), D('95'))
        assertInventoryMatchesLedger(self)

    def test_a_receipt_after_the_count_is_no_false_shortage(self):
        adj = self.count(100)
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 10, 4)], payment_type='CREDIT')
        self.confirm(adj)
        self.assertEqual(self.stock(), D('110'))
        assertInventoryMatchesLedger(self)

    def test_a_real_shortage_still_applies_to_today_s_stock(self):
        adj = self.count(90)                                        # 10 missing at the count
        make_invoice(self.w, lines=[(self.w.product, 5, 10)])
        self.confirm(adj)
        self.assertEqual(self.stock(), D('85'))                     # 100 − 5 sold − 10 missing
        assertInventoryMatchesLedger(self)


class VanWarehouseTests(Base):
    """2) a rep's van: no adjustment, no stocktake, no ordinary transfer — only van_services."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from apps.tenant.invoicing.models import SalesRep
        cls.van = make_warehouse(cls.w.branch, 'عربية')
        SalesRep.objects.create(employee=make_user(role='SALES_REP', branch=cls.w.branch).employee_profile,
                                van_warehouse=cls.van)

    def test_no_adjustment_or_stocktake_on_a_van(self):
        login(self.client, self.keeper)
        r = self.client.post(reverse('inventory:adjustment_create'), {
            'warehouse': self.van.pk, 'reason': 'x', 'date': TODAY.isoformat(), 'adjustment_type': 'OUT',
            'product_id[]': [self.w.product.pk], 'uom_id[]': [''], 'quantity[]': ['1'], 'unit_cost[]': ['']},
            follow=True)
        self.assertContains(r, 'مخزن عربية المندوب')
        self.assertFalse(StockAdjustment.objects.filter(warehouse=self.van).exists())
        self.assertIsNone(self.count(5, warehouse=self.van))
        page = self.client.get(reverse('inventory:stocktake'))
        self.assertNotIn(self.van, list(page.context['warehouses']))

    def test_no_ordinary_transfer_to_or_from_a_van_van_services_may(self):
        from apps.tenant.inventory.transfer_services import post_transfer, post_van_transfer
        item = [{'product': self.w.product, 'uom': None, 'factor': D('1'), 'qty': D('2'), 'base_qty': D('2')}]
        with self.assertRaisesMessage(ValueError, 'مخزن عربية المندوب'):
            post_transfer(self.w.warehouse, self.van, item)
        login(self.client, self.keeper)
        self.client.post(reverse('inventory:transfer_stock'), {
            'from_warehouse': self.w.warehouse.pk, 'to_warehouse': self.van.pk,
            'product_id[]': [self.w.product.pk], 'uom_id[]': [''], 'quantity[]': ['2']})
        self.assertFalse(StockTransfer.objects.filter(to_warehouse=self.van).exists())
        post_van_transfer(self.w.warehouse, self.van, item)          # the loading path still moves it
        self.assertEqual(self.w.product.get_stock(warehouse=self.van), D('2'))
        assertInventoryMatchesLedger(self)


class BranchScopeTests(Base):
    """3) another branch's adjustment / stocktake: 404, never opened nor posted."""

    def test_another_branch_s_adjustment_and_warehouse(self):
        far_wh = make_warehouse(make_branch())
        adj = StockAdjustment.objects.create(warehouse=far_wh, adjustment_type='IN', reason='x', date=TODAY)
        login(self.client, self.keeper)
        self.assertEqual(self.client.get(reverse('inventory:adjustment_detail', args=[adj.pk])).status_code, 404)
        self.assertEqual(self.confirm(adj).status_code, 404)
        self.assertEqual(StockAdjustment.objects.get(pk=adj.pk).status, 'DRAFT')
        self.assertIsNone(self.count(5, warehouse=far_wh))
        r = self.client.get(reverse('inventory:stocktake'), {'ajax': '1', 'warehouse_id': far_wh.pk})
        self.assertEqual(r.status_code, 404)


class AdjustmentInputTests(Base):
    """4) a unit of another product is refused (never factor 1); a bad date is a message, never a 500."""

    def post(self, **kw):
        login(self.client, self.keeper)
        data = {'warehouse': self.w.warehouse.pk, 'reason': 'x', 'date': TODAY.isoformat(), 'adjustment_type': 'IN',
                'product_id[]': [self.w.product.pk], 'uom_id[]': [''], 'quantity[]': ['1'], 'unit_cost[]': ['5']}
        data.update(kw)
        return self.client.post(reverse('inventory:adjustment_create'), data, follow=True)

    def test_a_unit_of_another_product(self):
        other_uom = self.w.product2.uoms.first()
        r = self.post(**{'uom_id[]': [other_uom.pk]})
        self.assertContains(r, 'الوحدة مش وحدة الصنف')
        self.assertFalse(StockAdjustment.objects.filter(reason='x').exists())

    def test_a_bad_date(self):
        r = self.post(date='2026-13-45')
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'التاريخ غير صحيح')
        self.assertFalse(StockAdjustment.objects.filter(reason='x').exists())


class AdjustmentListTests(Base):
    """«تسويات المخزون»: the branch's adjustments only, with what they moved at cost, on the page and in its Excel."""

    def test_totals_branch_and_excel(self):
        import io
        import openpyxl
        self.confirm(self.count(90))                                # 10 missing at 4 = 40 out
        self.confirm(self.count(95))                                # 5 found at 4 = 20 in
        StockAdjustment.objects.create(warehouse=make_warehouse(make_branch()), adjustment_type='IN',
                                       reason='FAR-AWAY', date=TODAY)
        StockAdjustment.objects.create(warehouse=self.w.warehouse, adjustment_type='IN', reason='مسودة', date=TODAY)
        login(self.client, self.keeper)
        page = self.client.get(reverse('inventory:adjustment_list'))
        self.assertEqual(page.context['total_count'], 3)            # the two counts and the draft: not the far one
        self.assertNotContains(page, 'FAR-AWAY')
        totals = page.context['totals']
        self.assertEqual((totals['value_in'], totals['value_out'], totals['net']), (D('20'), D('40'), D('-20')))
        self.assertEqual(self.client.get(reverse('inventory:adjustment_list'), {'status': 'DRAFT'}).context['total_count'], 1)

        excel = self.client.get(reverse('inventory:adjustment_list'), {'export': 'excel'})
        book = openpyxl.load_workbook(io.BytesIO(b''.join(excel.streaming_content) if excel.streaming else excel.content))
        cells = [c for row in book.active.iter_rows(values_only=True) for c in row if c is not None]
        self.assertIn('مسودة', cells)
        self.assertNotIn('FAR-AWAY', cells)
        self.assertIn(D('40'), [D(str(c)) for c in cells if isinstance(c, (int, float))])
        assertInventoryMatchesLedger(self)
