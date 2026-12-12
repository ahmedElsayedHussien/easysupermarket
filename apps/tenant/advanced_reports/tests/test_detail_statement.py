"""التقارير المتقدمة — الكشف التفصيلي: أكتر من بُعد في الجدول العادي (كل بُعد عمود، التجميع عليهم كلهم)، إجمالي فرعي
تحت كل مجموعة من البُعد الأول من قاعدة البيانات نفسها، أعمدة البُعد (خصائص ثابتة ما بتغيّرش التجميع)، وتقرير «كشف
الفواتير التفصيلي»."""
import datetime
from decimal import Decimal as D

from django.db import connection
from apps.tenant.core.excel import read_table
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.tenant.advanced_reports.engine.definition import Selection
from apps.tenant.advanced_reports.engine.query import run
from apps.tenant.advanced_reports.engine.registry import PRESETS
from apps.tenant.advanced_reports.models import SavedReport
from apps.tenant.advanced_reports.views import screen_url
from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_product)

TODAY = datetime.date.today()
YESTERDAY = TODAY - datetime.timedelta(days=1)


def custom(start, end):
    return {'period': 'custom', 'date_from': start.isoformat(), 'date_to': end.isoformat()}


class DetailStatementTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.products = [make_product(cls.w.category, f'صنف كشف {i}', sale_price=D('10')) for i in range(3)]
        make_invoice(cls.w, 'PURCHASE', lines=[(p, 100, 4) for p in cls.products], payment_type='CREDIT',
                     date=YESTERDAY)
        cls.first = make_invoice(cls.w, lines=[(p, 1 + i, 10 + i) for i, p in enumerate(cls.products)],
                                 payment_type='CREDIT')
        cls.second = make_invoice(cls.w, lines=[(p, 2, 20) for p in cls.products], payment_type='CASH')
        cls.old = make_invoice(cls.w, lines=[(cls.products[0], 1, 10)], payment_type='CREDIT', date=YESTERDAY)

    def setUp(self):
        login(self.client, self.w.admin)

    def engine(self, **choices):
        request = RequestFactory().get('/')
        request.user = self.w.admin
        sel = Selection('sales_lines', **{'d1': 'invoice', 'd2': 'product', 'period': 'today',
                                          'measures': ['qty', 'net_sales', 'invoices'], **choices})
        return run(sel, request)

    def test_two_invoices_by_three_products_and_each_invoice_subtotal_is_its_total(self):
        result = self.engine()
        self.assertEqual(len(result.rows), 6)
        self.assertEqual(result.dims, ['invoice', 'product'])
        totals = {g['keys'][0][1]: g['values'] for g in result.group_totals}
        for inv in (self.first, self.second):
            self.assertEqual(totals[inv.pk]['net_sales'], inv.total_amount)
            self.assertEqual(totals[inv.pk]['invoices'], 1)                # a distinct count, never 3
        self.assertEqual(result.totals['net_sales'], self.first.total_amount + self.second.total_amount)
        self.assertEqual(result.totals['invoices'], 2)
        # each invoice's rows together, its subtotal right after them
        order = [r['keys'][0][1] for r in result.rows]
        self.assertEqual(order, sorted(order, key=lambda k: order.index(k)))
        r = self.client.get(screen_url(result.selection))
        lines = r.context['rows']
        subtotals = [x for x in lines if x.get('subtotal')]
        self.assertEqual(len(lines), 8)
        self.assertEqual(len(subtotals), 2)
        self.assertEqual([i for i, x in enumerate(lines) if x.get('subtotal')], [3, 7])
        # the invoice's name only in the first row of its group
        self.assertTrue(lines[0]['cells'][0]['text'])
        self.assertEqual((lines[1]['cells'][0]['text'], lines[2]['cells'][0]['text']), ('', ''))
        self.assertEqual(r.context['sel'].view, 'table')                    # a second dimension is no pivot
        self.assertIsNone(r.context['pivot'])

    def test_subtotals_off_and_a_pivot_only_when_chosen(self):
        r = self.client.get(screen_url(self.engine().selection.replace(subtotals=False)))
        self.assertFalse(any(x.get('subtotal') for x in r.context['rows']))
        self.assertEqual(len(r.context['rows']), 6)
        sel = self.engine().selection.replace(view='pivot')
        r = self.client.get(screen_url(sel))
        self.assertEqual(r.context['sel'].view, 'pivot')
        self.assertTrue(r.context['pivot']['lines'])
        r = self.client.get(screen_url(sel.replace(d3='payment_type')))           # three: no pivot
        self.assertEqual(r.context['sel'].view, 'table')

    def test_attributes_never_change_the_rows(self):
        plain = self.engine()
        attrs = {'invoice': ['date', 'customer', 'cashier', 'payment_type', 'total'],
                 'product': ['barcode', 'category', 'base_unit', 'sale_price']}
        rich = self.engine(attrs=attrs)
        self.assertEqual(len(rich.rows), len(plain.rows))
        self.assertEqual([r['values'] for r in rich.rows], [r['values'] for r in plain.rows])
        self.assertEqual(rich.totals, plain.totals)
        row = next(r for r in rich.rows if r['keys'][0][1] == self.first.pk)
        date, customer, _, payment, total = row['attrs']['invoice']
        self.assertEqual((date, customer, payment, total),
                         (self.first.date, self.w.customer.name, 'CREDIT', self.first.total_amount))
        r = self.client.get(screen_url(rich.selection))
        head = [c['label'] for c in r.context['table_cols'] if c['kind'] != 'num']
        invoice = rich.dataset.dimensions['invoice']
        self.assertEqual(head[:6], [invoice.label] + [invoice.attributes[a].label for a in attrs['invoice']])
        self.assertEqual(len(head), 2 + 5 + 4)
        self.assertEqual(len(r.context['rows'][0]['cells']), len(r.context['table_cols']))

    def test_the_preset_is_ordered_by_date_with_its_attributes(self):
        r = self.client.get(reverse('advanced_reports:preset', args=['invoice_detail']), follow=True)
        sel = r.context['sel']
        self.assertEqual(sel.dims, ['invoice', 'product'])
        self.assertEqual(sel.attrs['invoice'], ['date', 'customer', 'cashier', 'payment_type'])
        result = run(sel.replace(**custom(YESTERDAY, TODAY)), r.wsgi_request)
        dates = [r['attrs']['invoice'][0] for r in result.rows]
        self.assertEqual(dates, sorted(dates))
        self.assertEqual(result.rows[0]['keys'][0][1], self.old.pk)
        self.assertEqual(PRESETS['invoice_detail'].selection.measures, ['qty', 'net_sales', 'discount', 'tax'])

    def test_a_saved_report_with_three_dimensions_and_attributes_comes_back_the_same(self):
        sel = Selection('sales_lines', d1='customer', d2='invoice', d3='product', measures=['qty', 'net_sales'],
                        attrs={'invoice': ['date', 'total'], 'product': ['barcode']}, subtotals=False)
        self.client.post(reverse('advanced_reports:save'), {'dataset': 'sales_lines', 'name': 'كشف',
                                                            'query': sel.query()}, follow=True)
        report = SavedReport.objects.get(name='كشف')
        self.assertEqual(Selection.from_json(report.selection), sel)
        r = self.client.get(reverse('advanced_reports:saved', args=[report.pk]), follow=True)
        back = r.context['sel']
        self.assertEqual((back.dims, back.attrs, back.subtotals),
                         (['customer', 'invoice', 'product'], sel.attrs, False))

    def test_excel_has_the_attributes_and_the_subtotals(self):
        sel = self.engine(attrs={'invoice': ['payment_type', 'total']}).selection
        r = self.client.get(screen_url(sel, export='excel'))
        rows = [None] + read_table(r.content)                               # [1] = the header
        dims = self.engine().dataset.dimensions
        self.assertEqual(rows[1][:4], (dims['invoice'].label, dims['invoice'].attributes['payment_type'].label,
                                       dims['invoice'].attributes['total'].label, dims['product'].label))
        self.assertEqual(len(rows), 2 + 6 + 2 + 1)                          # title, head, rows, subtotals, total
        subtotals = [x for x in rows[1:] if isinstance(x[0], str) and x[0].startswith('إجمالي ')]
        self.assertEqual(len(subtotals), 2)
        net = 4 + 1                                                        # dims + attrs, qty, then net
        self.assertEqual(sorted(D(str(x[net])) for x in subtotals),
                         sorted([self.first.total_amount, self.second.total_amount]))
        self.assertEqual(D(str(rows[-1][net])), self.first.total_amount + self.second.total_amount)

    def test_the_query_count_does_not_grow_with_the_rows(self):
        sel = self.engine(attrs={'invoice': ['date', 'customer', 'cashier', 'payment_type', 'einvoice'],
                                 'product': ['barcode', 'base_unit']}).selection
        self.client.get(screen_url(sel))
        counts = []
        for day in (YESTERDAY, TODAY):                                      # 1 row, then 6 rows
            with CaptureQueriesContext(connection) as ctx:
                r = self.client.get(screen_url(sel.replace(**custom(day, day))))
            self.assertEqual(r.status_code, 200)
            counts.append(len(ctx.captured_queries))
        self.assertEqual(len(r.context['result'].rows), 6)
        self.assertEqual(counts[0], counts[1])
        assertInventoryMatchesLedger(self)
