"""التقارير المركّبة: كل رقم في الصف = رقم تقرير المصدر المفرد لنفس الفترة والفلاتر (الشركة كلها، فرع مختار، مستخدم فرع،
مخزن)؛ ديون العميل والمورد = جدول الاستحقاقات = open_invoices، ورصيده = الكشف؛ يكفي كام يوم والكمية المقترحة والراكد؛
حدود الفرع والصلاحيات؛ عدد استعلامات ثابت؛ الحفظ وExcel."""
import datetime
from decimal import Decimal as D

from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.tenant.accounting.allocation_services import allocate, open_invoices
from apps.tenant.accounting.models import Cheque, Voucher
from apps.tenant.advanced_reports.composite_views import SAVED_PREFIX
from apps.tenant.advanced_reports.engine.composite import COMPOSITES, run_composite
from apps.tenant.advanced_reports.engine.definition import Selection
from apps.tenant.advanced_reports.engine.query import run
from apps.tenant.advanced_reports.models import SavedReport
from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_bank_account,
                                              make_branch, make_invoice, make_partner, make_product, make_treasury,
                                              make_user, make_warehouse)
from apps.tenant.inventory.models import Warehouse
from apps.tenant.partners.services import get_partner_full_statement

TODAY = datetime.date.today()
START = TODAY - datetime.timedelta(days=29)                     # 30 days with today
BEFORE = TODAY - datetime.timedelta(days=60)
PERIOD = {'period': 'custom', 'date_from': START.isoformat(), 'date_to': TODAY.isoformat()}
REPORTS = ('core.view_sales_reports', 'core.view_purchases_reports', 'core.view_inventory_reports',
           'accounting.view_voucher', 'accounting.view_cheque', 'core.view_cost_figures')


class CompositeReportsTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        w = cls.w = build_world()
        cls.b2 = make_branch('فرع المعادي')
        cls.wh2 = make_warehouse(cls.b2, 'مخزن المعادي')
        cls.t2 = make_treasury(cls.b2, 'خزنة المعادي')
        cls.bank = make_bank_account('بنك الشركة', D('100000'))
        cls.wh_damaged = make_warehouse(w.branch, 'توالف')
        cls.only_b = make_product(w.category, 'صنف المعادي')
        cls.customer2, cls.supplier2 = make_partner('عميل المعادي'), make_partner('مورد المعادي', 'SUPPLIER')
        far = {'due_date': TODAY + datetime.timedelta(days=20)}

        def buy(product, qty, price, **kw):
            kw = {'date': BEFORE, 'payment_type': 'CREDIT', **kw}
            return make_invoice(w, 'PURCHASE', lines=[(product, qty, price)], **kw)

        def sell(product, qty, price, **kw):
            return make_invoice(w, lines=[(product, qty, price)], **{'payment_type': 'CREDIT', **kw})
        at_b2 = {'branch': cls.b2, 'warehouse': cls.wh2}
        # the product: 910 in, 610 out, 10 back, 10 sent back to the supplier: 300 left, 600 sold in the 30 days
        cls.bought = buy(w.product, 910, 5, due_date=TODAY - datetime.timedelta(days=5))
        buy(w.product, 70, 5, warehouse=cls.wh_damaged)
        Warehouse.objects.filter(pk=cls.wh_damaged.pk).update(is_damaged=True)     # 70 damaged: in no figure
        from apps.tenant.inventory.inventory_account import reclassify_damaged_stock
        reclassify_damaged_stock()                         # its value to 1141, as after the migrate (old damaged stock)
        cls.sale = sell(w.product, 410, 10, date=START, due_date=TODAY - datetime.timedelta(days=12))
        sell(w.product, 200, 10, date=TODAY, **far)
        make_invoice(w, 'RETURN_SALE', lines=[(w.product, 10, 10)], payment_type='CREDIT', parent_invoice=cls.sale)
        make_invoice(w, 'RETURN_PURCHASE', lines=[(w.product, 10, 5)], payment_type='CREDIT',
                     parent_invoice=cls.bought)
        # a product with stock and no sale in the period
        buy(w.product2, 8, 40, date=START)
        sell(w.product2, 1, 50, date=BEFORE, payment_type='CASH')
        # the other branch: its own product, customer and supplier; the first product and customer there too
        buy(cls.only_b, 50, 4, partner=cls.supplier2, date=TODAY, **far, **at_b2)
        buy(w.product, 30, 6, partner=cls.supplier2, **at_b2)
        sell(cls.only_b, 20, 9, partner=cls.customer2, **at_b2)
        sell(w.product, 3, 11, **at_b2)

        def voucher(kind, partner, amount, branch, treasury, confirm=True, date=TODAY):
            account = partner.receivable_account if kind == Voucher.RECEIPT else partner.payable_account
            v = Voucher.objects.create(voucher_type=kind, amount=D(amount), partner=partner, account=account,
                                       payment_method=Voucher.CASH, treasury=treasury, branch=branch, date=date,
                                       description='سند', created_by=w.admin)
            if confirm:
                v.confirm_voucher()
            return v
        cls.receipt = voucher(Voucher.RECEIPT, w.customer, '500', w.branch, w.treasury)
        allocate(cls.receipt, {cls.sale.pk: D('120')}, w.admin)                  # 380 on account
        voucher(Voucher.RECEIPT, w.customer, '77', w.branch, w.treasury, confirm=False)      # a draft: in no figure
        voucher(Voucher.RECEIPT, cls.customer2, '60', cls.b2, cls.t2)
        voucher(Voucher.PAYMENT, w.supplier, '130', w.branch, w.treasury)

        def cheque(kind, partner, amount, **kw):
            c = Cheque.objects.create(cheque_type=kind, cheque_number=f'C{Cheque.objects.count()}', amount=D(amount),
                                      received_date=TODAY, due_date=TODAY + datetime.timedelta(days=90),
                                      partner=partner, **kw)
            (c.action_receive if kind == 'RECEIVABLE' else c.action_issue)()
            return c
        cheque('RECEIVABLE', w.customer, '200', treasury=w.treasury, drawer_bank_name='بنك')
        cheque('RECEIVABLE', cls.customer2, '40', treasury=cls.t2, drawer_bank_name='بنك')
        cheque('PAYABLE', w.supplier, '90', bank_account=cls.bank)
        cls.user_b = make_user('manager_b', role='CASHIER', branch=cls.b2, perms=REPORTS)

    def tearDown(self):
        assertInventoryMatchesLedger(self)

    # --- helpers --------------------------------------------------------------------------------------------------
    def report(self, key, user=None, **params):
        request = RequestFactory().get('/')
        request.user = user or self.w.admin
        composite = COMPOSITES[key]
        ctx = composite.context(request, {**PERIOD, **{k: str(v) for k, v in params.items()}})
        return composite, ctx, run_composite(composite, ctx)

    def row(self, key, pk, user=None, **params):
        result = self.report(key, user, **params)[2]
        return next((r for r in result['rows'] if r.pk == pk), None)

    def assert_every_figure_is_its_source(self, key, user=None, **params):
        """Each figure of each row = the total of the single-source report it leads to; returns what was checked."""
        composite, ctx, result = self.report(key, user, **params)
        checked = set()
        self.assertTrue(result['rows'])
        for row in result['rows']:
            for c in result['columns']:
                target = c.link(row, ctx) if c.link else (
                    c.figures[0].selection(ctx, row.pk) if len(c.figures) == 1 else None)
                if not isinstance(target, Selection):
                    continue
                single = run(target, ctx['request']).totals[target.measures[0]]
                self.assertEqual(getattr(row, f'c_{c.key}'), single, (key, row.name, c.key, params))
                checked.add(c.key)
        return checked

    # --- the figures = their sources ------------------------------------------------------------------------------
    def test_every_product_figure_is_its_single_report(self):
        for user, params in ((None, {}), (None, {'branch': self.b2.pk}), (None, {'warehouse': self.w.warehouse.pk}),
                             (self.user_b, {}), (None, {'zero': 1})):
            checked = self.assert_every_figure_is_its_source('product_cover', user, **params)
            self.assertEqual(checked, {'sold_qty', 'sold_value', 'stock_qty', 'stock_value'})

    def test_every_partner_figure_is_its_single_report(self):
        for user, params in ((None, {}), (None, {'branch': self.b2.pk}), (self.user_b, {})):
            checked = self.assert_every_figure_is_its_source('customer_picture', user, **params)
            self.assertEqual(checked, {'net_sales', 'returns', 'overdue', 'not_due', 'on_account'})
            checked = self.assert_every_figure_is_its_source('supplier_picture', user, **params)
            self.assertEqual(checked, {'net_purchases', 'returns', 'overdue', 'not_due', 'on_account'})

    def test_the_debts_are_open_invoices_and_the_balance_is_the_statement(self):
        for key, kind, sign in (('customer_picture', 'SALE', 1), ('supplier_picture', 'PURCHASE', -1)):
            rows = self.report(key)[2]['rows']
            data = open_invoices(rows, kind)
            for row in rows:
                d = data[row.pk]
                self.assertEqual(row.c_overdue + row.c_not_due, d['open_total'], row.name)
                self.assertEqual(-row.c_on_account, d['on_account'], row.name)
                self.assertEqual(row.c_balance, d['balance'], row.name)
                self.assertEqual(row.c_balance, sign * D(str(get_partner_full_statement(row)['final_balance'])))
                late = max((r['days_overdue'] for r in d['rows']), default=0)
                self.assertEqual((TODAY - row.c_oldest).days if row.c_oldest else 0, late, row.name)
        customer = self.row('customer_picture', self.w.customer.pk)
        # 4100 − 100 back − 120 settled, 12 days late; the returns, the receipt and the cheque
        self.assertEqual((customer.c_overdue, customer.c_on_account), (D('3880'), D('-580')))
        self.assertEqual((TODAY - customer.c_oldest).days, 12)

    def test_the_collections_are_the_posted_vouchers_and_the_live_cheques_of_the_period(self):
        def single(kind, partner, request_user):
            request = RequestFactory().get('/')
            request.user = request_user
            vouchers = run(Selection('vouchers', d1='partner', measures=['amount'], filters={
                'voucher_type': [kind], 'partner': [str(partner.pk)]}, **PERIOD), request).totals['amount']
            cheques = run(Selection('cheques', d1='partner', measures=['amount'], period='custom',
                                    date_from='2000-01-01', date_to='2100-01-01', filters={
                                        'direction': ['RECEIVABLE' if kind == 'RECEIPT' else 'PAYABLE'],
                                        'partner': [str(partner.pk)]}), request).totals['amount']
            return vouchers + cheques
        customer = self.row('customer_picture', self.w.customer.pk)
        self.assertEqual(customer.c_collected, D('700'))
        self.assertEqual(customer.c_collected, single('RECEIPT', self.w.customer, self.w.admin))
        self.assertEqual(self.row('customer_picture', self.customer2.pk, self.user_b).c_collected, D('100'))
        supplier = self.row('supplier_picture', self.w.supplier.pk)
        self.assertEqual(supplier.c_paid, D('220'))
        self.assertEqual(supplier.c_paid, single('PAYMENT', self.w.supplier, self.w.admin))
        # a cheque that bounced was never collected
        Cheque.objects.filter(partner=self.w.customer).update(status='BOUNCED')
        self.assertEqual(self.row('customer_picture', self.w.customer.pk).c_collected, D('500'))

    # --- the cover ------------------------------------------------------------------------------------------------
    def test_days_of_cover_and_the_suggested_quantity(self):
        row = self.row('product_cover', self.w.product.pk, branch=self.w.branch.pk)
        self.assertEqual((row.c_stock_qty, row.c_sold_qty, row.c_daily), (D('300'), D('600'), D('20')))
        self.assertEqual((row.c_cover_days, row.c_suggested), (D('15'), D('300')))
        self.assertEqual(self.row('product_cover', self.w.product.pk, branch=self.w.branch.pk, cover=10).c_suggested,
                         D('0'))                                                 # 10 days need 200, there are 300
        composite, ctx, result = self.report('product_cover')
        state = next(c for c in result['columns'] if c.key == 'state')
        stale = next(r for r in result['rows'] if r.pk == self.w.product2.pk)
        self.assertEqual((stale.c_cover_days, stale.c_suggested, state.text(stale, ctx)), (None, D('0'), 'راكد'))
        self.assertEqual(result['rows'][-1].pk, stale.pk)                        # the fewest days first, none last
        days = [r.c_cover_days for r in result['rows'] if r.c_cover_days is not None]
        self.assertEqual(days, sorted(days))

    def test_the_product_filters(self):
        def names(**params):
            return {r.name for r in self.report('product_cover', **params)[2]['rows']}
        self.assertEqual(names(stale=1), {self.w.product2.name})
        self.assertEqual(names(below=16, branch=self.w.branch.pk), {self.w.product.name})
        self.assertEqual(names(below=15, branch=self.w.branch.pk), set())
        # the last one it was bought from: the first product too (30 of it, after the 910)
        self.assertEqual(names(supplier=self.supplier2.pk), {self.only_b.name, self.w.product.name})
        self.assertEqual(names(supplier=self.w.supplier.pk), {self.w.product2.name})
        self.w.product.primary_supplier = self.w.supplier                         # chosen on the card: it wins
        self.w.product.save()
        self.assertEqual(names(supplier=self.supplier2.pk), {self.only_b.name})
        self.assertEqual(names(supplier=self.w.supplier.pk), {self.w.product.name, self.w.product2.name})
        self.assertEqual(self.row('product_cover', self.w.product.pk).c_supplier, self.w.supplier.name)
        self.assertEqual(names(category=self.w.category.pk), names())
        unsold = make_product(self.w.category, 'من غير حركة')
        self.assertNotIn(unsold.name, names())
        self.assertIn(unsold.name, names(zero=1))
        self.assertEqual(names(q='المعادي'), {self.only_b.name})

    # --- the credit limit -----------------------------------------------------------------------------------------
    def test_the_credit_limit_and_the_customer_filters(self):
        def names(**params):
            return {r.name for r in self.report('customer_picture', **params)[2]['rows']}
        c = self.w.customer
        balance = self.row('customer_picture', c.pk).c_balance
        c.credit_limit = balance + 50
        c.save()
        self.assertEqual(self.row('customer_picture', c.pk).c_limit_left, D('50'))
        self.assertEqual(names(over=1), set())
        c.credit_limit = balance - 1
        c.save()
        self.assertEqual(self.row('customer_picture', c.pk).c_limit_left, D('0'))
        self.assertEqual(names(over=1), {c.name})
        self.assertIsNone(self.row('customer_picture', c.pk, branch=self.b2.pk).c_limit_left)
        self.assertIn(c.name, names(late=1))
        self.assertNotIn(make_partner('عميل جديد').name, names())

    def test_the_limit_is_judged_by_his_customer_account_as_the_sale_judges_it(self):
        """A partner who is also a supplier: what we owe him is in «الرصيد», never in his credit limit."""
        both = make_partner('عميل ومورد', 'BOTH')
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 60, 5)], partner=both, payment_type='CREDIT')
        make_invoice(self.w, lines=[(self.w.product, 10, 10)], partner=both, payment_type='CREDIT')
        for limit, left, over in ((150, 50, False), (90, 0, True)):
            both.credit_limit = D(limit)
            both.save()
            row = self.row('customer_picture', both.pk)
            self.assertEqual((row.c_balance, row.c_limit_left), (D('-200'), D(left)))
            self.assertEqual(row.customer_ledger, type(both).objects.get(pk=both.pk).customer_balance)
            self.assertEqual(self.row('customer_picture', both.pk, over=1) is not None, over)

    # --- the branch and the permissions ---------------------------------------------------------------------------
    def test_the_balance_of_one_branch_says_so(self):
        import io
        import openpyxl
        mine, note = 'رصيد فرعك', 'الرصيد الكامل لل{} في كشف الحساب'
        for key, who in (('customer_picture', 'عميل'), ('supplier_picture', 'مورد')):
            url = reverse('advanced_reports:composite', args=[key])
            for user, params, label, noted in ((self.user_b, {}, mine, True), (self.w.admin, {}, 'الرصيد', False),
                                               (self.w.admin, {'branch': self.b2.pk}, 'الرصيد', True)):
                login(self.client, user)
                session = self.client.session
                session['current_branch_id'] = 'all'                              # the admin: «كل الفروع»
                session.save()
                response = self.client.get(url, {**PERIOD, **params})
                self.assertIn(label, [h['label'] for h in response.context['heads']])
                self.assertEqual(mine in response.content.decode(), label == mine)
                self.assertEqual(note.format(who) in response.content.decode(), noted)
                book = openpyxl.load_workbook(io.BytesIO(self.client.get(response.context['export_url']).content))
                cells = [str(v) for sheet in book for r in sheet.iter_rows(values_only=True) for v in r if v]
                self.assertIn(label, cells)
                self.assertEqual(any(note.format(who) in v for v in cells), noted)

    def test_a_branch_user_sees_his_branch_only_whatever_the_url_says(self):
        for params in ({}, {'branch': self.w.branch.pk}, {'warehouse': self.w.warehouse.pk}):
            rows = {r.pk: r for r in self.report('product_cover', self.user_b, **params)[2]['rows']}
            self.assertNotIn(self.w.product2.pk, rows)
            if 'warehouse' not in params:
                mine = rows[self.w.product.pk]
                self.assertEqual((mine.c_sold_qty, mine.c_stock_qty), (D('3'), D('27')))
        self.assertEqual(self.report('product_cover', self.user_b, warehouse=self.w.warehouse.pk)[2]['count'], 0)
        customer = self.row('customer_picture', self.w.customer.pk, self.user_b)
        self.assertEqual((customer.c_net_sales, customer.c_balance, customer.c_overdue + customer.c_not_due,
                          customer.c_on_account, customer.c_collected),
                         (D('33'), D('33'), D('33'), D('0'), D('0')))
        self.assertIsNone(customer.c_limit_left)
        self.assertIsNone(self.row('supplier_picture', self.w.supplier.pk, self.user_b))
        nobody = make_user('no_branch', role='ACCOUNTANT', perms=REPORTS)
        for key in COMPOSITES:
            self.assertEqual(self.report(key, nobody)[2]['count'], 0)

    def test_a_figure_needs_the_permission_of_its_source(self):
        seller = make_user('seller', role='CASHIER', branch=self.w.branch,
                           perms=('core.view_sales_reports', 'core.view_inventory_reports'))
        keys = {c.key for c in self.report('product_cover', seller)[2]['columns']}
        self.assertNotIn('stock_value', keys)                                     # a cost
        self.assertIn('cover_days', keys)
        self.assertNotIn('collected', {c.key for c in self.report('customer_picture', seller)[2]['columns']})
        self.assertFalse(COMPOSITES['supplier_picture'].allowed(seller))
        login(self.client, seller)
        self.assertRedirects(self.client.get(reverse('advanced_reports:composite', args=['supplier_picture'])),
                             reverse('advanced_reports:index'))
        page = self.client.get(reverse('advanced_reports:index')).content.decode()
        self.assertIn('/c/product_cover/', page)
        self.assertNotIn('/c/supplier_picture/', page)

    # --- one query for the rows -----------------------------------------------------------------------------------
    def test_the_queries_do_not_grow_with_the_rows(self):
        def queries():
            counts = []
            for key in COMPOSITES:
                with CaptureQueriesContext(connection, ) as captured:
                    self.report(key)
                counts.append(len(captured))
            return counts
        self.report('product_cover')                                              # the user's cached permissions
        few = queries()
        for i in range(6):
            p, c = make_product(self.w.category, f'صنف {i}'), make_partner(f'عميل {i}')
            make_invoice(self.w, 'PURCHASE', lines=[(p, 5, 1)], payment_type='CREDIT',
                         partner=make_partner(f'مورد {i}', 'SUPPLIER'))
            make_invoice(self.w, lines=[(p, 2, 3)], payment_type='CREDIT', partner=c)
        self.assertEqual(queries(), few)

    # --- the screen -----------------------------------------------------------------------------------------------
    def test_the_screens_links_excel_and_saving(self):
        login(self.client, self.w.admin)
        for key in COMPOSITES:
            url = reverse('advanced_reports:composite', args=[key])
            response = self.client.get(url, PERIOD)
            self.assertEqual(response.status_code, 200)
            links = {cell['link'] for row in response.context['rows'] for cell in row if cell['link']}
            self.assertTrue(links)
            for link in links:
                self.assertEqual(self.client.get(link).status_code, 200, link)
            for head in response.context['heads']:
                if head['url']:
                    self.assertEqual(self.client.get(head['url']).status_code, 200, head['url'])
            excel = self.client.get(response.context['export_url'])
            self.assertIn('spreadsheet', excel['Content-Type'])
            self.assertEqual(self.client.get(url + '?branch=x&warehouse=9999999&sort=nope&below=-1&page=zz&cover=0')
                             .status_code, 200)
        self.assertEqual(self.client.get(reverse('advanced_reports:composite', args=['nothing'])).status_code, 404)

    def test_a_saved_composite_report(self):
        login(self.client, self.w.admin)
        saved = self.client.post(reverse('advanced_reports:save'), {
            'dataset': SAVED_PREFIX + 'product_cover', 'name': 'النواقص', 'query': 'period=today&below=7&hack=1'})
        report = SavedReport.objects.get(name='النواقص')
        self.assertIn('below=7', report.selection['query'])
        self.assertNotIn('hack', report.selection['query'])
        self.assertEqual(saved.status_code, 302)
        self.assertContains(self.client.get(reverse('advanced_reports:index')), 'النواقص')
        page = self.client.get(reverse('advanced_reports:saved', args=[report.pk]), follow=True)
        self.assertEqual((page.context['ctx']['below'], page.context['title']), (7, 'النواقص'))
        self.client.post(reverse('advanced_reports:saved_update', args=[report.pk]),
                         {'name': 'النواقص', 'action': 'update', 'query': 'period=this_year&below=9'})
        report.refresh_from_db()
        self.assertIn('below=9', report.selection['query'])
        login(self.client, self.user_b)                                           # not his
        self.assertEqual(self.client.get(reverse('advanced_reports:saved', args=[report.pk])).status_code, 404)
