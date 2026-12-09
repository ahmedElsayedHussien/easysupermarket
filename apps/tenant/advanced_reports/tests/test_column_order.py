"""التقارير المتقدمة — ترتيب الأعمدة: الأرقام والأعمدة الإضافية بترتيب ما اتعلّمت؛ ترتيب مخصوص (رقم قبل بُعد) في
الجدول وExcel بنفس الترتيب والإجماليات الفرعية صح (اسمها في أول عمود غير رقمي وأرقامها تحت أعمدتها)؛ بيتحفظ في
الرابط والتقرير المحفوظ؛ العمود اللي اتشال من الاختيارات بيختفي من غير خطأ، والجديد بيتضاف في الآخر."""
import io
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse
from django.utils.datastructures import MultiValueDict

from apps.tenant.advanced_reports.engine.definition import Selection
from apps.tenant.advanced_reports.engine.registry import DATASETS
from apps.tenant.advanced_reports.models import SavedReport
from apps.tenant.advanced_reports.views import screen_url
from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_product)


class ColumnOrderTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.products = [make_product(cls.w.category, f'صنف ترتيب {i}', sale_price=D('10')) for i in range(3)]
        make_invoice(cls.w, 'PURCHASE', lines=[(p, 50, 4) for p in cls.products], payment_type='CREDIT')
        cls.first = make_invoice(cls.w, lines=[(p, 1 + i, 10) for i, p in enumerate(cls.products)],
                                 payment_type='CREDIT')
        cls.second = make_invoice(cls.w, lines=[(p, 2, 10) for p in cls.products], payment_type='CREDIT')

    def setUp(self):
        login(self.client, self.w.admin)

    def sel(self, **kw):
        return Selection('sales_lines', **{'d1': 'invoice', 'd2': 'product', 'period': 'today',
                                           'measures': ['qty', 'net_sales'], **kw})

    def table(self, sel):
        r = self.client.get(screen_url(sel))
        self.assertEqual(r.status_code, 200)
        return r.context

    def test_by_default_the_figures_and_the_extra_columns_follow_the_order_they_were_chosen(self):
        ctx = self.table(self.sel(measures=['net_sales', 'qty'], attrs={'invoice': ['customer', 'date']}))
        self.assertEqual([c['key'] for c in ctx['table_cols']],
                         ['d:invoice', 'a:invoice.customer', 'a:invoice.date', 'd:product', 'm:net_sales', 'm:qty'])
        # the URL keeps the order chosen (never the source's)
        sel, _ = Selection.from_params(DATASETS['sales_lines'], MultiValueDict({
            'd1': ['invoice'], 'm': ['net_sales', 'qty'], 'a_invoice': ['date', 'customer']}), self.w.admin)
        self.assertEqual((sel.measures, sel.attrs), (['net_sales', 'qty'], {'invoice': ['date', 'customer']}))

    def test_a_figure_before_a_dimension_on_the_screen_and_in_excel_with_right_subtotals(self):
        import openpyxl
        order = ['m:net_sales', 'd:product', 'd:invoice', 'm:qty']
        sel = self.sel(columns=order)
        ctx = self.table(sel)
        self.assertEqual([c['key'] for c in ctx['table_cols']], order)
        rows = ctx['rows']
        first_row = rows[0]['cells']
        self.assertTrue(first_row[0]['num'])                                    # a figure first
        self.assertTrue(first_row[2]['text'])                                   # the invoice: its group's first row
        self.assertEqual(rows[1]['cells'][2]['text'], '')
        subtotals = [r['cells'] for r in rows if r.get('subtotal')]
        self.assertEqual(len(subtotals), 2)
        totals = {self.first.invoice_number: self.first.total_amount, self.second.invoice_number: self.second.total_amount}
        for cells in subtotals:
            name = cells[1]['text']                                            # the first column that is no figure
            self.assertTrue(name.startswith('إجمالي '))
            invoice = name.removeprefix('إجمالي ')
            self.assertEqual(cells[0]['text'], f'{totals[invoice]:,.2f}')       # the net under the net
            self.assertEqual((cells[2]['text'], cells[3].get('num')), ('', True))
        self.assertEqual(ctx['totals'][1]['text'], 'الإجمالي (كل النتيجة)')
        self.assertEqual(ctx['totals'][0]['text'], f'{self.first.total_amount + self.second.total_amount:,.2f}')

        r = self.client.get(screen_url(sel, export='excel'))
        sheet = list(openpyxl.load_workbook(io.BytesIO(r.content)).active.iter_rows(values_only=True))
        dims = DATASETS['sales_lines'].dimensions
        self.assertEqual(sheet[1][:4], ('صافي المبيعات', dims['product'].label, dims['invoice'].label, 'الكمية'))
        subs = [row for row in sheet[2:] if isinstance(row[1], str) and row[1].startswith('إجمالي ')]
        self.assertEqual(sorted(D(str(row[0])) for row in subs), sorted(totals.values()))
        self.assertEqual(sheet[-1][1], 'الإجمالي')
        self.assertEqual(D(str(sheet[-1][0])), sum(totals.values()))
        assertInventoryMatchesLedger(self)

    def test_the_comparison_goes_with_its_figure(self):
        sel = self.sel(columns=['m:net_sales', 'd:invoice', 'd:product', 'm:qty'], compare='previous')
        ctx = self.table(sel)
        self.assertTrue(ctx['table_cols'][0]['kind'] == 'num')
        import openpyxl
        r = self.client.get(screen_url(sel, export='excel'))
        head = list(openpyxl.load_workbook(io.BytesIO(r.content)).active.iter_rows(values_only=True))[1]
        self.assertEqual(head[:4], ('صافي المبيعات', 'صافي المبيعات — الفترة السابقة', 'صافي المبيعات — التغيير %',
                                    DATASETS['sales_lines'].dimensions['invoice'].label))

    def test_a_saved_report_comes_back_with_its_order(self):
        sel = self.sel(columns=['m:qty', 'd:product', 'm:net_sales', 'd:invoice'])
        self.client.post(reverse('advanced_reports:save'), {'dataset': 'sales_lines', 'name': 'بترتيبي',
                                                            'query': sel.query()}, follow=True)
        report = SavedReport.objects.get(name='بترتيبي')
        r = self.client.get(reverse('advanced_reports:saved', args=[report.pk]), follow=True)
        self.assertEqual(r.context['sel'].columns, sel.columns)
        self.assertEqual([c['key'] for c in r.context['table_cols']], sel.columns)
        self.assertContains(r, 'ترتيب الأعمدة')

    def test_a_column_no_longer_chosen_disappears_and_a_new_one_comes_last(self):
        sel = self.sel(measures=['qty', 'net_sales'], columns=['m:discount', 'm:net_sales', 'd:product', 'd:invoice',
                                                               'm:qty'])
        ctx = self.table(sel)                                                    # discount is not chosen: no error
        self.assertEqual([c['key'] for c in ctx['table_cols']], ['m:net_sales', 'd:product', 'd:invoice', 'm:qty'])
        ctx = self.table(sel.replace(measures=['qty', 'net_sales', 'tax']))
        self.assertEqual([c['key'] for c in ctx['table_cols']][-1], 'm:tax')     # a new figure at the end
        sel, warnings = Selection.from_params(DATASETS['sales_lines'], MultiValueDict({
            'd1': ['invoice'], 'm': ['qty'], 'col': ['m:qty', 'm:nothing', 'x:y', 'd:invoice']}), self.w.admin)
        self.assertEqual(sel.columns, ['m:qty', 'd:invoice'])                     # unknown keys dropped
