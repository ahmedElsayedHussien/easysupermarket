"""التقارير المتقدمة — المرحلة 2 (الجزء الأول): المشتريات والمخزون. المطابقة مع الدفاتر وكارت الصنف والدفعات،
الكرتونة بالقطعة، الصلاحيات ونطاق الفرع، وعدد استعلامات ثابت."""
import datetime
from decimal import Decimal as D

from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.tenant.advanced_reports.engine.definition import Selection
from apps.tenant.advanced_reports.engine.query import run
from apps.tenant.advanced_reports.engine.registry import PRESETS
from apps.tenant.advanced_reports.views import screen_url
from apps.tenant.core.tests.factories import (test_reason, assertInventoryMatchesLedger, build_world, login, make_branch,
                                              make_invoice, make_product, make_user, make_warehouse)

TODAY = timezone.localdate()


def balance(code):
    from django.db.models import Sum
    from apps.tenant.accounting.models import JournalItem
    agg = JournalItem.objects.filter(account__code=code, entry__status='POSTED').aggregate(d=Sum('debit'),
                                                                                          c=Sum('credit'))
    return (agg['d'] or D('0')) - (agg['c'] or D('0'))


def with_units(w, invoice_type, lines, **kw):
    """An invoice of [(product, qty, price, ProductUoM|None)], confirmed."""
    from apps.tenant.invoicing.models import InvoiceLine
    from apps.tenant.services.invoice_service import confirm_invoice
    inv = make_invoice(w, invoice_type, lines=[(p, q, price) for p, q, price, _ in lines], confirm=False,
                       payment_type='CREDIT', **kw)
    for line, (_, _, _, uom) in zip(InvoiceLine.objects.filter(invoice=inv).order_by('id'), lines):
        if uom is not None:
            line.uom = uom
            line.save()
    inv.recalculate_totals()
    inv.paid_credit = inv.total_amount
    inv.save(update_fields=['paid_credit'])
    confirm_invoice(inv.id)
    inv.refresh_from_db()
    return inv


class Base(TestCase):

    @classmethod
    def setUpTestData(cls):
        from apps.tenant.inventory.models import ProductUoM, UnitOfMeasure
        cls.w = build_world()
        cls.juice = make_product(cls.w.category, 'عصير علبة', sale_price=D('11'), is_taxable=False)
        cls.carton = ProductUoM.objects.create(product=cls.juice, conversion_factor=D('12'),
                                               uom=UnitOfMeasure.objects.get_or_create(name='كرتونة')[0])

    def setUp(self):
        login(self.client, self.w.admin)

    def engine(self, dataset, d1, measures, user=None, d2='', **choices):
        request = RequestFactory().get('/')
        request.user = user or self.w.admin
        sel = Selection(dataset, d1=d1, d2=d2, measures=list(measures), **choices)
        return run(sel, request)

    def balance_on(self, day, product=None, user=None, measures=('qty', 'value')):
        filters = {'product': [str(product.pk)]} if product else {}
        period = {'period': 'today'} if day == TODAY else {'period': 'custom', 'date_to': day.isoformat()}
        return self.engine('stock_balance', 'product', measures, user=user, filters=filters, **period).totals


class PurchaseLinesTests(Base):

    def test_purchases_match_the_inventory_and_tax_accounts(self):
        a = make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 10, 5, 14)], payment_type='CREDIT')
        with_units(self.w, 'PURCHASE', [(self.juice, 1, 120, self.carton), (self.juice, 6, 11, None)])
        make_invoice(self.w, 'RETURN_PURCHASE', lines=[(self.w.product, 2, 6, 14)], payment_type='CREDIT',
                     parent_invoice=a)                                   # returned at 6, it cost 5
        t = self.engine('purchase_lines', 'invoice_type', ['qty', 'net_purchases', 'tax', 'invoices',
                                                           'return_invoices', 'returns_value', 'lines'],
                        period='today').totals
        self.assertEqual(t['net_purchases'], D('224'))                    # 50 + 120 + 66 − 12
        self.assertEqual(t['qty'], D('26'))                               # 10 + 12 + 6 − 2, in pieces
        self.assertEqual((t['invoices'], t['return_invoices'], t['returns_value'], t['lines']), (2, 1, D('12'), 4))
        # the return leaves stock at its batch cost (2 × 5): the 2 above it go to 5110 «مردودات المشتريات»
        self.assertEqual(balance('1140'), D('226'))
        self.assertEqual(balance('5110'), D('-2'))
        self.assertEqual(t['net_purchases'], balance('1140') + balance('5110'))
        self.assertEqual(t['tax'], balance('1190'))                       # 7 − 1.68
        self.assertEqual(t['tax'], D('5.32'))
        assertInventoryMatchesLedger(self)

    def test_a_return_at_cost_matches_1140_alone(self):
        a = make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 10, 5)], payment_type='CREDIT')
        make_invoice(self.w, 'RETURN_PURCHASE', lines=[(self.w.product, 4, 5)], payment_type='CREDIT',
                     parent_invoice=a)
        t = self.engine('purchase_lines', 'supplier', ['net_purchases'], period='today').totals
        self.assertEqual(t['net_purchases'], balance('1140'))
        self.assertEqual(t['net_purchases'], D('30'))
        assertInventoryMatchesLedger(self)

    def test_a_carton_and_pieces_are_counted_in_pieces_with_the_piece_price(self):
        with_units(self.w, 'PURCHASE', [(self.juice, 1, 120, self.carton), (self.juice, 6, 11, None)])
        row = self.engine('purchase_lines', 'product', ['qty', 'net_purchases', 'avg_unit_cost'],
                          period='today').rows[0]
        self.assertEqual((row['values']['qty'], row['values']['net_purchases']), (D('18'), D('186')))
        self.assertEqual(round(row['values']['avg_unit_cost'], 4), D('10.3333'))
        assertInventoryMatchesLedger(self)

    def test_the_unit_price_only_when_the_product_groups_the_rows(self):
        """A unit price mixes units without the product: «—» and the hint, in purchases and in sales."""
        with_units(self.w, 'PURCHASE', [(self.juice, 1, 120, self.carton), (self.juice, 6, 11, None)])
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 10, 5)], payment_type='CREDIT')
        hint = 'اختار الصنف كبُعد'
        for dataset, ratio, extra in (('purchase_lines', 'avg_unit_cost', 'net_purchases'),
                                      ('sales_lines', 'avg_unit_price', 'net_sales')):
            if dataset == 'sales_lines':
                make_invoice(self.w, lines=[(self.juice, 4, 11), (self.w.product, 2, 7)], payment_type='CASH')
            by_product = self.engine(dataset, 'product', ['qty', extra, ratio], period='today')
            self.assertTrue(all(r['values'][ratio] is not None for r in by_product.rows), dataset)
            self.assertIsNone(by_product.totals[ratio])                        # the total mixes the products
            self.assertEqual(by_product.columns[-1].hint, '')
            juice = next(r for r in by_product.rows if r['keys'][0][1] == self.juice.pk)
            self.assertEqual(juice['values'][ratio], juice['values'][extra] / juice['values']['qty'])

            for d1 in ('category', 'month'):
                mixed = self.engine(dataset, d1, ['qty', extra, ratio], period='today')
                self.assertTrue(all(r['values'][ratio] is None for r in mixed.rows), (dataset, d1))
                self.assertEqual(mixed.columns[-1].hint, hint)

            two = self.engine(dataset, 'month', ['qty', extra, ratio], d2='product', period='today')
            self.assertTrue(all(r['values'][ratio] is not None for r in two.rows))
            self.assertTrue(all(r['values'][ratio] is None for r in two.group_totals))     # the month alone

            r = self.client.get(screen_url(Selection(dataset, d1='category', measures=['qty', extra, ratio],
                                                     period='today')))
            self.assertContains(r, hint)
        assertInventoryMatchesLedger(self)

    def test_every_purchase_preset_opens(self):
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 10, 5)], payment_type='CREDIT')
        for key, p in PRESETS.items():
            if p.selection.dataset == 'purchase_lines':
                r = self.client.get(screen_url(p.selection))
                self.assertEqual(r.status_code, 200, key)
        assertInventoryMatchesLedger(self)

    def test_the_query_count_does_not_grow_with_the_rows(self):
        products = [make_product(self.w.category, f'خامة {i:03d}') for i in range(60)]
        make_invoice(self.w, 'PURCHASE', lines=[(p, 1, 5) for p in products[:5]], payment_type='CREDIT',
                     date=TODAY - datetime.timedelta(days=1))
        make_invoice(self.w, 'PURCHASE', lines=[(p, 1, 5) for p in products], payment_type='CREDIT')
        self.client.get(screen_url(PRESETS['purchases_by_product'].selection))
        counts = []
        for day in (TODAY - datetime.timedelta(days=1), TODAY):
            sel = PRESETS['purchases_by_product'].selection.replace(period='custom', date_from=day.isoformat(),
                                                                    date_to=day.isoformat())
            with CaptureQueriesContext(connection) as ctx:
                r = self.client.get(screen_url(sel))
            counts.append(len(ctx.captured_queries))
        self.assertEqual(len(r.context['result'].rows), 60)
        self.assertEqual(counts[0], counts[1])
        assertInventoryMatchesLedger(self)


class StockTests(Base):

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.day = lambda n: TODAY - datetime.timedelta(days=n)

    def history(self):
        """Purchases, sales, a sales return and a purchase return over sixty days."""
        a = make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 100, 4)], payment_type='CREDIT',
                         date=self.day(60))
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 50, 5)], payment_type='CREDIT', date=self.day(40))
        sale = make_invoice(self.w, lines=[(self.w.product, 30, 10)], payment_type='CREDIT', date=self.day(35))
        make_invoice(self.w, lines=[(self.w.product, 90, 10)], payment_type='CREDIT', date=self.day(20))
        make_invoice(self.w, 'RETURN_SALE', lines=[(self.w.product, 5, 10)], payment_type='CREDIT',
                     parent_invoice=sale, date=self.day(10))
        make_invoice(self.w, 'RETURN_PURCHASE', lines=[(self.w.product, 7, 4)], payment_type='CREDIT',
                     parent_invoice=a, date=self.day(5))
        make_invoice(self.w, lines=[(self.w.product, 3, 10)], payment_type='CREDIT')

    def test_today_the_balance_is_the_batches_and_the_ledger(self):
        self.history()
        from apps.tenant.inventory.models import InventoryBatch
        from django.db.models import F, Sum
        t = self.balance_on(TODAY, measures=('qty', 'value', 'products'))
        batches = InventoryBatch.objects.aggregate(q=Sum('quantity_remaining'),
                                                   v=Sum(F('quantity_remaining') * F('unit_cost')))
        self.assertEqual((t['qty'], t['value']), (batches['q'], batches['v']))
        self.assertEqual(t['qty'], D('25'))                               # 150 − 30 − 90 + 5 − 7 − 3
        self.assertEqual(t['value'], balance('1140'))
        self.assertEqual(t['products'], 1)
        assertInventoryMatchesLedger(self)

    def test_an_earlier_date_is_the_item_cards_balance(self):
        self.history()
        for n in (61, 60, 36, 35, 20, 10, 5, 1):
            card = self.client.get(reverse('core:report_item_movement'),
                                   {'product_id': self.w.product.pk, 'date_to': self.day(n).isoformat()})
            self.assertEqual(self.balance_on(self.day(n), self.w.product)['qty'], card.context['closing_balance'],
                             f'{n} days ago')
        assertInventoryMatchesLedger(self)

    def test_the_movements_up_to_today_are_the_batches(self):
        """Today from the movements (an earlier date's way) = today from the batches: quantity and value."""
        self.history()
        from apps.tenant.advanced_reports.engine.registry import DATASETS
        from apps.tenant.advanced_reports.engine.query import _totals
        from apps.tenant.advanced_reports.sources.stock import FROM_MOVEMENTS
        from apps.tenant.inventory.models import StockMovement
        ds = DATASETS['stock_balance']
        request = RequestFactory().get('/')
        request.user = self.w.admin
        moved = _totals(ds, ds.movements_until(request, TODAY), ['qty', 'value'], [], FROM_MOVEMENTS)
        batches = self.balance_on(TODAY)
        self.assertEqual((moved['qty'], moved['value']), (batches['qty'], batches['value']))
        assertInventoryMatchesLedger(self)

    def test_negative_stock_settled_at_another_cost_is_a_cost_adjustment_movement(self):
        """Sold below zero at the estimated cost (4), covered later by a batch at 6: the 5 × 2 difference the
        ledger moves is a cost adjustment movement (quantity 0, value 10) — the movements' value = the batches =
        1140."""
        from apps.tenant.advanced_reports.engine.query import _totals
        from apps.tenant.advanced_reports.engine.registry import DATASETS
        from apps.tenant.advanced_reports.sources.stock import FROM_MOVEMENTS
        from apps.tenant.inventory.models import StockMovement
        from apps.tenant.core.tests.factories import system_settings
        system_settings(allow_negative_stock=True)
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 10, 4)], payment_type='CREDIT')
        make_invoice(self.w, lines=[(self.w.product, 15, 10)], payment_type='CREDIT')       # 5 below zero
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 20, 6)], payment_type='CREDIT')
        ds = DATASETS['stock_balance']
        request = RequestFactory().get('/')
        request.user = self.w.admin
        moved = _totals(ds, ds.movements_until(request, TODAY), ['qty', 'value'], [], FROM_MOVEMENTS)
        batches = self.balance_on(TODAY)
        self.assertEqual(moved['qty'], batches['qty'])
        self.assertEqual((batches['value'], balance('1140')), (D('90'), D('90')))
        self.assertEqual(moved['value'], batches['value'])
        adj = StockMovement.objects.get(movement_type='COST_ADJ_OUT')
        self.assertEqual((adj.quantity, adj.value, adj.product_id), (D('0'), D('10'), self.w.product.pk))
        assertInventoryMatchesLedger(self)

    def test_today_counts_the_serial_numbered_units_in_stock(self):
        """A serial-numbered unit has no batch: today's balance is the batches AND the units in a warehouse, each
        at its own cost — the figure 1140 holds; a sold one is not counted."""
        from apps.tenant.inventory.models import SerialItem
        from apps.tenant.invoicing.models import Invoice, InvoiceLine
        from apps.tenant.services.invoice_service import confirm_invoice
        phone = make_product(self.w.category, 'موبايل سيريال', barcode='6221000000949', product_type='SERIALIZED')
        units = [SerialItem.objects.create(product=phone, imei_1=imei, actual_cost=D('5000'))
                 for imei in ('356938035643809', '356938035643817')]
        bought = make_invoice(self.w, 'PURCHASE', lines=[], confirm=False, payment_type='CREDIT')
        for u in units:
            InvoiceLine.objects.create(invoice=bought, product=phone, quantity=D('1'), unit_price=D('5000'),
                                       serial_item=u)
        bought.recalculate_totals()
        confirm_invoice(bought.id)
        sale = make_invoice(self.w, lines=[], confirm=False, payment_type='CREDIT')
        InvoiceLine.objects.create(invoice=sale, product=phone, quantity=D('1'), unit_price=D('6000'),
                                   serial_item=units[0])
        sale.recalculate_totals()
        confirm_invoice(sale.id)
        self.assertEqual(Invoice.objects.filter(status=Invoice.POSTED).count(), 2)
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 10, 4)], payment_type='CREDIT')

        t = self.balance_on(TODAY, measures=('qty', 'value', 'products'))
        self.assertEqual((t['qty'], t['value'], t['products']), (D('11'), D('5040'), 2))
        self.assertEqual(t['value'], balance('1140'))
        rows = {r['keys'][0][1]: r['values'] for r in
                self.engine('stock_balance', 'product', ['qty', 'value'], period='today', sort='value').rows}
        self.assertEqual(rows[phone.pk], {'qty': D('1'), 'value': D('5000')})
        self.assertEqual(rows[self.w.product.pk], {'qty': D('10'), 'value': D('40')})
        r = self.engine('stock_balance', 'product', ['value'], period='today', sort='value')
        self.assertEqual([x['keys'][0][1] for x in r.rows], [phone.pk, self.w.product.pk])     # sorted across both
        by_wh = self.engine('stock_balance', 'warehouse', ['qty', 'value'], period='today').rows
        self.assertEqual([(x['keys'][0][1], x['values']['qty'], x['values']['value']) for x in by_wh],
                         [(self.w.warehouse.pk, D('11'), D('5040'))])
        pivot = self.engine('stock_balance', 'warehouse', ['value'], d2='product', period='today', view='pivot')
        self.assertEqual(pivot.totals['value'], D('5040'))
        self.assertEqual(sorted(x['values']['value'] for x in pivot.col_totals), [D('40'), D('5000')])
        only_phone = self.balance_on(TODAY, phone)
        self.assertEqual((only_phone['qty'], only_phone['value']), (D('1'), D('5000')))
        r = self.client.get(screen_url(Selection('stock_balance', d1='category', measures=['qty', 'value'],
                                                 period='today', compare='previous')))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context['result'].totals['value'], D('5040'))
        assertInventoryMatchesLedger(self)

    def test_net_movement_of_a_period_is_the_change_of_the_balance(self):
        self.history()
        for start, end in ((self.day(45), self.day(15)), (self.day(30), TODAY), (self.day(60), self.day(6))):
            moved = self.engine('stock_movements', 'product', ['net_qty', 'net_value'], period='custom',
                                date_from=start.isoformat(), date_to=end.isoformat(),
                                filters={'product': [str(self.w.product.pk)]}).totals
            before = self.balance_on(start - datetime.timedelta(days=1), self.w.product)
            after = self.balance_on(end, self.w.product)
            self.assertEqual(moved['net_qty'], after['qty'] - before['qty'], (start, end))
            self.assertEqual(moved['net_value'], after['value'] - before['value'], (start, end))
        assertInventoryMatchesLedger(self)

    def test_movement_types_transfers_damaged_and_stocktake(self):
        from apps.tenant.inventory.models import StockAdjustment, StockAdjustmentLine
        from apps.tenant.inventory.transfer_services import post_transfer
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 50, 4)], payment_type='CREDIT')
        damaged = make_warehouse(self.w.branch, 'توالف', is_damaged=True)
        post_transfer(self.w.warehouse, damaged, [{'product': self.w.product, 'uom': None, 'factor': D('1'),
                                                  'qty': D('3'), 'base_qty': D('3')}])      # Dr 1141 / Cr 1140
        for kind, qty in (('IN', D('5')), ('OUT', D('2'))):
            adj = StockAdjustment.objects.create(adjustment_type=kind, warehouse=self.w.warehouse, reason='جرد',
                                                 created_by=self.w.admin)
            StockAdjustmentLine.objects.create(reason_code=test_reason('STOCK_ADJ'), adjustment=adj, product=self.w.product, quantity=qty, unit_cost=D('4'))
            self.client.post(reverse('inventory:adjustment_confirm', args=[adj.pk]))
            adj.refresh_from_db()
            self.assertEqual(adj.status, 'POSTED')
        rows = {r['keys'][0][1]: r['values'] for r in
                self.engine('stock_movements', 'movement_type', ['qty_in', 'qty_out', 'net_qty'], period='today').rows}
        self.assertEqual({k: (v['qty_in'], v['qty_out']) for k, v in rows.items()},
                         {'IN': (D('50'), D('0')), 'TRANSFER_OUT': (D('0'), D('3')), 'TRANSFER_IN': (D('3'), D('0')),
                          'ADJUSTMENT_IN': (D('5'), D('0')), 'ADJUSTMENT_OUT': (D('0'), D('2'))})
        r = self.client.get(screen_url(PRESETS['shortage_by_warehouse'].selection))
        self.assertEqual([(x['keys'][0][1], x['values']['qty_out'], x['values']['value_out'])
                          for x in r.context['result'].rows], [(self.w.warehouse.pk, D('2'), D('8'))])
        r = self.client.get(screen_url(PRESETS['stocktake_results'].selection))
        self.assertEqual(r.context['result'].totals['net_value'], D('12'))      # +5 × 4 − 2 × 4
        r = self.client.get(screen_url(PRESETS['transfers_between_warehouses'].selection))
        self.assertEqual({x['keys'][0][1]: (x['values']['qty_in'], x['values']['qty_out'])
                          for x in r.context['result'].rows},
                         {self.w.warehouse.pk: (D('0'), D('3')), damaged.pk: (D('3'), D('0'))})
        for key, p in PRESETS.items():
            if p.selection.dataset in ('stock_movements', 'stock_balance'):
                self.assertEqual(self.client.get(screen_url(p.selection)).status_code, 200, key)
        assertInventoryMatchesLedger(self)

    def test_as_of_compares_with_the_end_of_last_month(self):
        end_last_month = TODAY.replace(day=1) - datetime.timedelta(days=1)
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 40, 4)], payment_type='CREDIT',
                     date=end_last_month - datetime.timedelta(days=3))
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 10, 4)], payment_type='CREDIT')
        r = self.client.get(screen_url(PRESETS['stock_vs_last_month'].selection))
        result = r.context['result']
        self.assertEqual((result.date_to, result.compare_to), (TODAY, end_last_month))
        self.assertEqual(result.totals['qty'], D('50'))
        self.assertEqual(result.compare_totals['qty']['prev'], D('40'))
        self.assertContains(r, 'الرصيد في')
        assertInventoryMatchesLedger(self)


class StockPermissionTests(Base):

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.other = make_branch('فرع الإسكندرية', code='ALX')
        cls.other_wh = make_warehouse(cls.other, 'مخزن الإسكندرية', code='WH-ALX')
        make_invoice(cls.w, 'PURCHASE', lines=[(cls.w.product, 10, 4)], payment_type='CREDIT')
        make_invoice(cls.w, 'PURCHASE', lines=[(cls.w.product, 30, 4)], payment_type='CREDIT', branch=cls.other,
                     warehouse=cls.other_wh)

    def user(self, name, *perms):
        return make_user(name, role='CASHIER', branch=self.w.branch,
                         perms=('core.view_inventory_reports', 'core.view_purchases_reports', *perms))

    def test_value_needs_the_cost_permission_and_the_branch_is_the_users(self):
        viewer = self.user('stock_viewer')
        login(self.client, viewer)
        r = self.client.get(screen_url(PRESETS['stock_value_by_category'].selection))
        self.assertEqual([c.key for c in r.context['columns']], ['qty', 'products'])
        self.assertNotContains(r, 'data-measure="value"')
        self.assertEqual(r.context['result'].totals['qty'], D('10'))      # their branch only
        r = self.client.get(screen_url(PRESETS['movements_by_type'].selection))
        self.assertEqual([c.key for c in r.context['columns']], ['qty_in', 'qty_out', 'net_qty', 'movements'])
        self.assertEqual(r.context['result'].totals['qty_in'], D('10'))
        purchases = self.engine('purchase_lines', 'branch', ['net_purchases'], user=viewer, period='today').totals
        self.assertEqual(purchases['net_purchases'], D('40'))
        self.assertEqual(self.engine('stock_balance', 'branch', ['qty'], period='today').totals['qty'], D('40'))
        login(self.client, self.user('stock_costs', 'core.view_cost_figures'))
        r = self.client.get(screen_url(PRESETS['stock_value_by_category'].selection))
        self.assertEqual(r.context['result'].totals['value'], D('40'))
        assertInventoryMatchesLedger(self)

    def test_without_the_inventory_permission_the_stock_reports_are_refused(self):
        login(self.client, make_user('sales_only', role='CASHIER', branch=self.w.branch,
                                     perms=('core.view_sales_reports',)))
        r = self.client.get(screen_url(PRESETS['stock_value_by_category'].selection))
        self.assertEqual(r.status_code, 302)
        page = self.client.get(reverse('advanced_reports:index'))
        self.assertContains(page, 'المبيعات')
        self.assertNotContains(page, 'قيمة المخزون حسب الفئة')

    def test_the_section_page_is_split_by_source(self):
        r = self.client.get(reverse('advanced_reports:index'))
        self.assertEqual(list(r.context['sections']), ['المبيعات', 'المشتريات', 'المخزون', 'الحسابات',
                                                       'الخزن والشيكات', 'الديون والتسويات', 'تقارير مركّبة',
                                                       'القوائم المالية'])
        self.assertIn('قيمة المخزون حسب الفئة', [p['title'] for p in r.context['sections']['المخزون']['presets']])

    def test_the_balance_query_count_does_not_grow_with_the_rows(self):
        products = [make_product(self.w.category, f'خامة {i:03d}') for i in range(40)]
        make_invoice(self.w, 'PURCHASE', lines=[(p, 1, 5) for p in products[:4]], payment_type='CREDIT')
        sel = Selection('stock_balance', d1='product', measures=['qty', 'value', 'products'], period='today')
        self.client.get(screen_url(sel))
        counts = []
        for chosen in (products[:4], products):
            make_invoice(self.w, 'PURCHASE', lines=[(p, 1, 5) for p in chosen], payment_type='CREDIT')
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(screen_url(sel))
            counts.append(len(ctx.captured_queries))
        self.assertEqual(counts[0], counts[1])
        assertInventoryMatchesLedger(self)
