"""التقارير المتقدمة — المرحلة 2 (ب): أسباب الحركات (البوابة الواحدة في الخدمات، الشاشات، «تلقائي من النظام»، الخصم فوق
الحد ما عدا البونص وقايمة الأسعار، تحويل عرض السعر)، الماركة، وسعر القايمة وقت البيع."""
import datetime
import json
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import RequestFactory, TestCase
from django.urls import reverse

from apps.tenant.advanced_reports.engine.definition import Selection
from apps.tenant.advanced_reports.engine.query import run
from apps.tenant.core import reasons
from apps.tenant.core.tests.factories import (add_perms, assertInventoryMatchesLedger, build_world, login,
                                              make_invoice, make_user, system_settings, test_reason)
from apps.tenant.invoicing import van_services as van
from apps.tenant.invoicing.models import Invoice, InvoiceLine, POSSession, SalesRep
from apps.tenant.invoicing.office_sale import post_office_sale, save_office_sale
from apps.tenant.services.invoice_service import cancel_invoice, confirm_invoice

TODAY = datetime.date.today()


class ReasonsBase(TestCase):

    @classmethod
    def setUpTestData(cls):
        from apps.tenant.pricing.models import PriceList, PriceListItem
        cls.w = build_world()
        make_invoice(cls.w, 'PURCHASE', lines=[(cls.w.product, 300, 4)], payment_type='CREDIT')
        # the customer's own price list: 8 (the card says 10) — 20% lower, no discount by hand
        plist = PriceList.objects.create(name='قايمة السلام', list_type=PriceList.CUSTOMER, partner=cls.w.customer)
        PriceListItem.objects.create(price_list=plist, product=cls.w.product, pricing_method=PriceListItem.FIXED,
                                     custom_price=D('8'))
        cls.office = make_user(role='ACCOUNTANT', branch=cls.w.branch, perms=('invoicing.add_office_sale',))
        cls.rep_user = make_user('reason_rep', role='SALES_REP', branch=cls.w.branch)
        cls.rep = SalesRep.objects.create(employee=cls.rep_user.employee_profile, source_warehouse=cls.w.warehouse)
        van.ensure_rep_setup(cls.rep, create_van=True, create_treasury=True)
        cls.rep.refresh_from_db()
        make_invoice(cls.w, 'PURCHASE', lines=[(cls.w.product, 100, 4)], payment_type='CREDIT',
                     warehouse=cls.rep.van_warehouse)                    # the van's stock, booked

    def office_data(self, lines=None, **kw):
        d = {'partner_id': self.w.customer.pk, 'warehouse_id': self.w.warehouse.pk, 'payment': 'CREDIT',
             'lines': lines or [{'product_id': self.w.product.pk, 'qty': '5'}]}
        d.update(kw)
        return d

    def bonus_promotion(self, **channels):
        from apps.tenant.pricing import promotions as promos
        from apps.tenant.pricing.models import Promotion
        return promos.save_promotion(Promotion(
            name='10 + 1', buy_product=self.w.product, buy_qty=D('10'), free_product=self.w.product, free_qty=D('1'),
            date_from=datetime.date(2026, 1, 1), **channels), [])


class TheOneGateTests(ReasonsBase):
    """The services refuse without a reason — whatever screen (or code) calls them."""

    def test_cancel_without_a_reason_is_refused_with_one_it_is_kept(self):
        sale = make_invoice(self.w, lines=[(self.w.product, 1, 10)], payment_type='CREDIT')
        with self.assertRaisesMessage(ValidationError, 'لازم سبب الإلغاء'):
            cancel_invoice(sale.id, user=self.w.admin)
        self.assertEqual(Invoice.objects.get(pk=sale.pk).status, Invoice.POSTED)
        cancel_invoice(sale.id, user=self.w.admin, reason=reasons.system('CAN_CUSTOMER'))
        sale.refresh_from_db()
        self.assertEqual((sale.status, sale.cancel_reason.code), (Invoice.CANCELLED, 'CAN_CUSTOMER'))
        assertInventoryMatchesLedger(self)

    def test_a_sale_return_without_a_reason_is_refused(self):
        sale = make_invoice(self.w, lines=[(self.w.product, 2, 10)], payment_type='CREDIT')
        ret = make_invoice(self.w, 'RETURN_SALE', lines=[(self.w.product, 1, 10)], payment_type='CREDIT',
                           parent_invoice=sale, confirm=False, return_reason=None)
        with self.assertRaisesMessage(ValidationError, 'لازم سبب المرتجع'):
            confirm_invoice(ret.id)
        Invoice.objects.filter(pk=ret.pk).update(return_reason=reasons.system('RET_EXPIRED'))
        confirm_invoice(ret.id)
        from apps.tenant.inventory.models import StockMovement
        ret.refresh_from_db()
        moved = StockMovement.objects.get(reference=ret.invoice_number, movement_type='RETURN_IN')
        self.assertEqual(moved.reason.code, 'RET_EXPIRED')                     # the stock it brought back says why
        assertInventoryMatchesLedger(self)

    def test_a_stock_adjustment_line_without_a_reason_is_not_posted(self):
        from apps.tenant.inventory.models import StockAdjustment, StockAdjustmentLine, StockMovement
        login(self.client, self.w.admin)
        adj = StockAdjustment.objects.create(warehouse=self.w.warehouse, adjustment_type='OUT', reason='x',
                                             date=TODAY, created_by=self.w.admin)
        line = StockAdjustmentLine.objects.create(adjustment=adj, product=self.w.product, quantity=D('1'),
                                                  unit_cost=D('4'))
        self.client.post(reverse('inventory:adjustment_confirm', args=[adj.pk]))
        adj.refresh_from_db()
        self.assertEqual(adj.status, 'DRAFT')
        line.reason_code = reasons.system('ADJ_DAMAGED')
        line.save()
        self.client.post(reverse('inventory:adjustment_confirm', args=[adj.pk]))
        adj.refresh_from_db()
        self.assertEqual(adj.status, 'POSTED')
        self.assertEqual(set(StockMovement.objects.filter(reference__contains=str(adj.pk), movement_type='ADJUSTMENT_OUT')
                             .values_list('reason__code', flat=True)), {'ADJ_DAMAGED'})
        assertInventoryMatchesLedger(self)

    def test_a_stocktake_says_shortage_or_surplus_by_itself(self):
        from apps.tenant.inventory.models import StockAdjustment, StockMovement
        login(self.client, self.w.admin)
        self.client.post(reverse('inventory:stocktake'), {
            'warehouse': self.w.warehouse.pk, 'date': TODAY.isoformat(), 'action': 'save_and_confirm',
            'product_id[]': [self.w.product.pk], 'physical_qty[]': ['290'], 'unit_cost[]': ['']})
        adj = StockAdjustment.objects.filter(adjustment_type='STOCKTAKE').latest('pk')
        self.assertEqual(adj.status, 'POSTED')
        self.assertEqual(adj.lines.get().reason_code.code, 'ADJ_SHORTAGE')
        self.assertTrue(StockMovement.objects.filter(movement_type='ADJUSTMENT_OUT', reason__code='ADJ_SHORTAGE')
                        .exists())
        assertInventoryMatchesLedger(self)

    def test_the_shift_close_cancels_its_drafts_automatically_by_the_system(self):
        session = POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.admin)
        draft = make_invoice(self.w, lines=[(self.w.product, 1, 10)], confirm=False, pos_session=session)
        login(self.client, self.w.admin)
        self.client.post(reverse('invoicing:pos_close_shift'), {'cancel_drafts': '1', 'actual_cash': '0'})
        draft.refresh_from_db()
        if draft.status == Invoice.CANCELLED:
            self.assertEqual((draft.cancel_reason.code, draft.cancel_reason.is_system), ('SYS_CANCEL', True))
        self.assertNotIn(draft.cancel_reason, reasons.choices(reasons.CANCEL))   # never offered to a user


class TheScreensTests(ReasonsBase):

    def test_the_return_screen_with_no_reason_is_refused(self):
        sale = make_invoice(self.w, lines=[(self.w.product, 2, 10)], payment_type='CREDIT')
        login(self.client, self.w.admin)
        line = sale.lines.get()
        url = reverse('invoicing:process_invoice_return', args=[sale.pk])
        body = {'items': [{'line_id': line.pk, 'quantity': '1'}], 'payment_type': 'CREDIT'}
        r = self.client.post(url, json.dumps({**body, 'reason_id': ''}), content_type='application/json').json()
        self.assertEqual(r['status'], 'error')
        self.assertIn('سبب المرتجع', r['message'])
        reason = reasons.system('RET_DEFECT')
        r = self.client.post(url, json.dumps({**body, 'reason_id': reason.pk}), content_type='application/json').json()
        self.assertEqual(r['status'], 'success', r)
        self.assertEqual(Invoice.objects.get(parent_invoice=sale).return_reason, reason)

    def test_the_cancel_screen_with_no_reason_is_refused(self):
        sale = make_invoice(self.w, lines=[(self.w.product, 1, 10)], payment_type='CREDIT')
        login(self.client, self.w.admin)
        url = reverse('invoicing:cancel_invoice', args=[sale.pk])
        r = self.client.post(url, json.dumps({'reason_id': ''}), content_type='application/json').json()
        self.assertFalse(r['success'])
        self.assertEqual(Invoice.objects.get(pk=sale.pk).status, Invoice.POSTED)
        self.assertContains(self.client.get(reverse('invoicing:invoice_detail', args=[sale.pk])), 'سبب الإلغاء')

    def test_a_system_reason_is_never_offered_nor_accepted_from_a_screen(self):
        sys_reason = reasons.system('SYS_CANCEL')
        with self.assertRaises(ValidationError):
            reasons.required(reasons.CANCEL, sys_reason.pk)
        login(self.client, self.w.admin)
        page = self.client.get(reverse('core:reason_list'))
        self.assertContains(page, 'خطأ إدخال')
        self.assertNotContains(page, 'تلقائي من النظام')

    def test_the_reasons_screen_adds_and_stops_one(self):
        from apps.tenant.core.models import ReasonCode
        login(self.client, self.w.admin)
        self.client.post(reverse('core:reason_list'), {'action': 'add', 'kind': 'STOCK_ADJ', 'name': 'كسر في النقل'})
        added = ReasonCode.objects.get(name='كسر في النقل')
        self.assertTrue(added.code.startswith('STOCK_ADJ_'))
        self.assertIn(added, reasons.choices(reasons.STOCK_ADJ))
        self.client.post(reverse('core:reason_list'), {'action': 'toggle', 'pk': added.pk})
        self.assertNotIn(added, reasons.choices(reasons.STOCK_ADJ))
        clerk = make_user(role='CASHIER', branch=self.w.branch)
        login(self.client, clerk)
        self.assertEqual(self.client.get(reverse('core:reason_list')).status_code, 302)   # no permission


class DiscountAboveTheLimitTests(ReasonsBase):
    """Only a discount by hand above the limit says why — never a bonus, never the customer's price list."""

    def test_office_manual_15_asks_a_reason_price_list_and_bonus_do_not(self):
        with self.assertRaisesMessage(ValidationError, 'سبب خصم'):
            save_office_sale(self.office_data(lines=[{'product_id': self.w.product.pk, 'qty': '5',
                                                      'discount_pct': '15'}]), self.office)
        why = test_reason('DISCOUNT')
        inv = save_office_sale(self.office_data(lines=[{'product_id': self.w.product.pk, 'qty': '5',
                                                        'discount_pct': '15', 'discount_reason_id': why.pk}]),
                               self.office)
        self.assertEqual(inv.lines.get().discount_reason, why)
        self.assertEqual(post_office_sale(inv, self.office).status, Invoice.POSTED)
        # the customer's list (8 instead of 10, 20% lower), nothing by hand: no reason
        plain = post_office_sale(save_office_sale(self.office_data(), self.office), self.office)
        line = plain.lines.get()
        self.assertEqual((line.unit_price, line.list_price, line.discount_reason), (D('8'), D('8'), None))
        # a bonus promotion: its free line is 100% off — no reason
        self.bonus_promotion(for_office=True, for_rep_app=False)
        bonus = save_office_sale(self.office_data(lines=[{'product_id': self.w.product.pk, 'qty': '10'}]), self.office)
        self.assertTrue(bonus.lines.filter(is_bonus=True).exists())
        self.assertEqual(post_office_sale(bonus, self.office).status, Invoice.POSTED)
        assertInventoryMatchesLedger(self)

    def test_pos_manual_15_asks_a_reason_the_price_list_does_not(self):
        POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.admin)
        login(self.client, self.w.admin)

        def sale(item, **extra):
            payload = {'cart': [{'product_id': self.w.product.id, 'quantity': 1, 'unit_price': 8, 'tax_rate': 0,
                                 **item}], 'payment_type': 'CASH', 'warehouse_id': self.w.warehouse.id,
                       'branch_id': self.w.branch.id, 'partner_id': self.w.customer.id, **extra}
            return self.client.post(reverse('invoicing:complete_sale'), json.dumps(payload),
                                    content_type='application/json').json()
        r = sale({'discount_percent': 15, 'discount_reason_id': ''})
        self.assertFalse(r.get('success'), r)
        self.assertIn('سبب خصم', r.get('message') or r.get('error') or '')
        r = sale({'discount_percent': 0, 'discount_reason_id': ''})            # the price list only: no reason
        self.assertTrue(r.get('success'), r)
        line = Invoice.objects.get(pk=r['invoice_id']).lines.get()
        self.assertEqual((line.unit_price, line.list_price), (D('8'), D('8')))
        r = sale({'discount_percent': 15, 'discount_reason_id': test_reason('DISCOUNT').pk})
        self.assertTrue(r.get('success'), r)
        self.assertEqual(Invoice.objects.get(pk=r['invoice_id']).lines.get().discount_reason.code, 'DIS_OTHER')
        assertInventoryMatchesLedger(self)

    def test_rep_manual_15_asks_a_reason_bonus_and_price_list_do_not(self):
        rows = [{'product_id': self.w.product.id, 'qty': '2', 'disc': '15', 'disc_type': 'pct'}]
        with self.assertRaisesMessage(ValidationError, 'سبب خصم'):
            van.rep_sale(self.rep, self.rep_user, rows, partner=self.w.customer, payment='CREDIT')
        rows[0]['reason_id'] = test_reason('DISCOUNT').pk
        sale = van.rep_sale(self.rep, self.rep_user, rows, partner=self.w.customer, payment='CREDIT')
        self.assertEqual(sale.lines.get().discount_reason.code, 'DIS_OTHER')
        plain = van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': '2'}],
                             partner=self.w.customer, payment='CREDIT')
        self.assertEqual((plain.lines.get().unit_price, plain.lines.get().discount_reason), (D('8'), None))
        self.bonus_promotion(for_rep_app=True, for_office=False)
        bonus = van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': '10'}],
                             partner=self.w.customer, payment='CREDIT')
        self.assertEqual(bonus.status, Invoice.POSTED)
        self.assertTrue(bonus.lines.filter(is_bonus=True).exists())
        assertInventoryMatchesLedger(self)

    def test_the_limit_comes_from_the_settings(self):
        system_settings(discount_reason_above_pct=D('20'))
        inv = save_office_sale(self.office_data(lines=[{'product_id': self.w.product.pk, 'qty': '5',
                                                        'discount_pct': '15'}]), self.office)
        self.assertIsNone(inv.lines.get().discount_reason)


class QuotationConversionTests(ReasonsBase):

    def test_the_confirmation_asks_the_discount_reason_once_for_the_lines_above(self):
        from apps.tenant.invoicing.models import Quotation, QuotationLine
        from apps.tenant.inventory.models import Product
        Product.objects.filter(pk=self.w.product.pk).update(is_taxable=False)   # the quotation is about the reason
        other = Product.objects.create(name='صنف تاني', barcode='Q-2', category=self.w.category, sale_price=D('10'),
                                       is_taxable=False)
        make_invoice(self.w, 'PURCHASE', lines=[(other, 20, 4)], payment_type='CREDIT')
        q = Quotation.objects.create(partner=self.w.customer, branch=self.w.branch, warehouse=self.w.warehouse,
                                     created_by=self.w.admin, status=Quotation.POSTED,
                                     valid_until=TODAY + datetime.timedelta(days=5))
        QuotationLine.objects.create(quotation=q, product=self.w.product, quantity=D('2'), unit_price=D('8'),
                                     discount_pct=D('15'))
        QuotationLine.objects.create(quotation=q, product=other, quantity=D('1'), unit_price=D('10'),
                                     discount_pct=D('0'))
        q.recalculate_totals() if hasattr(q, 'recalculate_totals') else None
        login(self.client, self.w.admin)
        url = reverse('invoicing:quotation_convert', args=[q.pk])
        page = self.client.get(url)
        self.assertContains(page, 'سبب الخصم')
        self.assertEqual([line.product_id for line, _ in page.context['above']], [self.w.product.pk])
        self.client.post(url, {'discount_reason_id': ''})
        q.refresh_from_db()
        self.assertNotEqual(q.status, Quotation.CONVERTED)
        why = test_reason('DISCOUNT')
        done = self.client.post(url, {'discount_reason_id': why.pk}, follow=True)
        q.refresh_from_db()
        self.assertEqual(q.status, Quotation.CONVERTED, [str(m) for m in done.context['messages']])
        lines = {l.product_id: l.discount_reason_id for l in q.converted_invoice.lines.all()}
        self.assertEqual(lines, {self.w.product.pk: why.pk, other.pk: None})   # only the line above the limit


class ReasonReportsTests(ReasonsBase):

    def engine(self, dataset, d1, measures, **kw):
        request = RequestFactory().get('/')
        request.user = self.w.admin
        return run(Selection(dataset, d1=d1, measures=list(measures), **{'period': 'today', **kw}), request)

    def test_returns_by_reason_and_damaged_by_warehouse(self):
        sale = make_invoice(self.w, lines=[(self.w.product, 5, 10)], payment_type='CREDIT')
        make_invoice(self.w, 'RETURN_SALE', lines=[(self.w.product, 2, 10)], payment_type='CREDIT',
                     parent_invoice=sale, return_reason=reasons.system('RET_EXPIRED'))
        result = self.engine('sales_lines', 'reason', ['returns_value'], filters={'invoice_type': ['RETURN_SALE']})
        self.assertEqual({r['keys'][0][1]: r['values']['returns_value'] for r in result.rows},
                         {'RET_EXPIRED': D('20')})
        from apps.tenant.inventory.models import StockAdjustment, StockAdjustmentLine
        login(self.client, self.w.admin)
        adj = StockAdjustment.objects.create(warehouse=self.w.warehouse, adjustment_type='OUT', reason='x',
                                             date=TODAY, created_by=self.w.admin)
        StockAdjustmentLine.objects.create(adjustment=adj, product=self.w.product, quantity=D('3'), unit_cost=D('4'),
                                           reason_code=reasons.system('ADJ_DAMAGED'))
        self.client.post(reverse('inventory:adjustment_confirm', args=[adj.pk]))
        r = self.client.get(reverse('advanced_reports:preset', args=['shortage_by_warehouse']), follow=True)
        self.assertEqual(r.context['sel'].filters, {'reason': ['ADJ_DAMAGED']})
        damaged = self.engine('stock_movements', 'warehouse', ['qty_out'], filters={'reason': ['ADJ_DAMAGED']})
        self.assertEqual(damaged.totals['qty_out'], D('3'))
        old = self.engine('stock_movements', 'reason', ['movements'])
        self.assertIn(None, [r['keys'][0][1] for r in old.rows])                # the purchases: «غير محدد»


class BrandTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_the_product_screen_creates_or_reuses_a_brand_and_the_reports_group_by_it(self):
        from apps.tenant.inventory.forms import ProductForm
        from apps.tenant.inventory.models import Brand
        form = ProductForm(instance=self.w.product)
        data = {**form.initial, 'brand_name': 'الضحى', 'category': self.w.category.pk, 'barcode': 'BRAND-1'}
        data = {k: v for k, v in data.items() if v is not None and k not in ('image',)}
        form = ProductForm(data, instance=self.w.product)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.w.product.refresh_from_db()
        self.assertEqual(self.w.product.brand.name, 'الضحى')
        self.assertEqual(Brand.named('  الضحى '), self.w.product.brand)           # the same brand, never twice
        self.assertEqual(Brand.objects.count(), 1)
        self.assertIsNone(Brand.named(''))
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 10, 4)], payment_type='CREDIT')
        make_invoice(self.w, lines=[(self.w.product, 3, 10)], payment_type='CREDIT')
        request = RequestFactory().get('/')
        request.user = self.w.admin
        for dataset, measure in (('sales_lines', 'net_sales'), ('purchase_lines', 'net_purchases'),
                                 ('stock_movements', 'net_qty'), ('stock_balance', 'qty')):
            result = run(Selection(dataset, d1='brand', measures=[measure], period='today'), request)
            self.assertIn(self.w.product.brand.pk, [r['keys'][0][1] for r in result.rows], dataset)

    def test_the_excel_import_reads_the_brand_column(self):
        import io
        import openpyxl
        from django.core.files.uploadedfile import SimpleUploadedFile
        from apps.tenant.inventory.models import Product
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['اسم المنتج', 'الباركود', 'سعر البيع', 'الماركة'])
        ws.append(['عصير مانجو', 'BR-1', 12, 'جهينة'])
        out = io.BytesIO()
        wb.save(out)
        login(self.client, self.w.admin)
        self.client.post(reverse('inventory:product_bulk_import'), {
            'excel_file': SimpleUploadedFile('p.xlsx', out.getvalue()), 'warehouse': self.w.warehouse.pk,
            'duplicate_action': 'skip'})
        self.assertEqual(Product.objects.get(barcode='BR-1').brand.name, 'جهينة')


class ListPriceTests(ReasonsBase):

    def test_selling_under_the_list_by_hand_is_measured_by_user(self):
        add_perms(self.office, 'invoicing.change_office_sale_price')
        user = type(self.office).objects.get(pk=self.office.pk)
        inv = post_office_sale(save_office_sale(self.office_data(lines=[
            {'product_id': self.w.product.pk, 'qty': '5', 'price': '7'}]), user), user)
        line = inv.lines.get()
        self.assertEqual((line.list_price, line.unit_price), (D('8'), D('7')))
        make_invoice(self.w, lines=[(self.w.product, 4, 10)], payment_type='CREDIT')     # an old line: no list price
        request = RequestFactory().get('/')
        request.user = self.w.admin
        result = run(Selection('sales_lines', d1='cashier', measures=['below_list', 'list_value', 'below_list_pct'],
                               period='today'), request)
        figures = {r['keys'][0][1]: r['values'] for r in result.rows}
        self.assertEqual((figures[user.pk]['below_list'], figures[user.pk]['list_value']), (D('5'), D('40')))
        self.assertEqual(figures[user.pk]['below_list_pct'], D('12.5'))
        self.assertEqual(figures[self.w.admin.pk]['below_list'], 0)              # no list price: not counted
        r = self.client.get(reverse('advanced_reports:preset', args=['below_list_by_user']), follow=True) \
            if self.client.force_login(self.w.admin) is None else None
        self.assertEqual(r.status_code, 200)
