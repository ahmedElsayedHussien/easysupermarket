"""The report screen's words and colours: «عدد الصفوف» (top N) with its order and its title on the screen, the
printout and the Excel; the comparison as one line under each number — ▲ / ▼ and the %, «جديد», coloured by what
the measure means (Measure.better), the earlier figure and the difference in the tooltip."""
import datetime
import io
from decimal import Decimal as D

from django.test import TestCase
from django.utils import timezone

from apps.tenant.advanced_reports.engine.definition import Selection
from apps.tenant.advanced_reports.engine.titles import counted
from apps.tenant.advanced_reports.views import _cmp, screen_url
from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_partner, make_product)

TODAY = timezone.localdate()


def excel_rows(response):
    """[the title line] + the table (header first), as lists."""
    import openpyxl
    from apps.tenant.core.excel import read_table
    ws = openpyxl.load_workbook(io.BytesIO(response.content)).active
    above = [row[0] for row in ws.iter_rows(max_row=int(ws.freeze_panes[1:]) - 2, values_only=True) if row[0]]
    return [[above]] + [list(row) for row in read_table(response.content)]


class TopRowsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        make_invoice(cls.w, 'PURCHASE', lines=[(cls.w.product, 100, 4)], payment_type='CREDIT')
        cls.customers = [make_partner(f'عميل {i}') for i in range(4)]
        for c, qty in zip(cls.customers, (5, 9, 2, 7)):
            make_invoice(cls.w, lines=[(cls.w.product, qty, 10)], payment_type='CREDIT', partner=c)

    def setUp(self):
        login(self.client, self.w.admin)

    def url(self, **choices):
        return screen_url(Selection('sales_lines', d1='customer', measures=['net_sales', 'qty'], period='today',
                                    **choices))

    def test_a_count_with_no_order_is_the_highest_of_the_first_measure(self):
        r = self.client.get(self.url(top=3))
        result = r.context['result']
        self.assertEqual([x['values']['net_sales'] for x in result.rows], [D('90'), D('70'), D('50')])
        self.assertEqual((result.sort, result.descending), ('net_sales', True))
        self.assertEqual(r.context['heading'], 'أعلى 3 عملاء في صافي المبيعات')
        self.assertContains(r, 'أعلى 3 عملاء في صافي المبيعات')
        self.assertEqual(r.context['order_hint'], 'الأعلى في صافي المبيعات')
        self.assertContains(r, 'عدد الصفوف')
        self.assertContains(r, 'placeholder="الكل"')
        assertInventoryMatchesLedger(self)

    def test_the_lowest_and_the_chosen_measure(self):
        r = self.client.get(self.url(top=2, sort='qty', direction='asc'))
        self.assertEqual([x['values']['qty'] for x in r.context['result'].rows], [D('2'), D('5')])
        self.assertEqual(r.context['heading'], 'أقل 2 عملاء في الكمية')
        self.assertEqual(r.context['order_hint'], 'الأقل في الكمية')
        assertInventoryMatchesLedger(self)

    def test_every_row_keeps_the_report_name_and_the_dimension_order(self):
        r = self.client.get(self.url())
        self.assertEqual(r.context['heading'], r.context['title'])
        self.assertEqual(r.context['result'].sort, '')
        self.assertEqual(r.context['order_hint'], 'الأعلى في صافي المبيعات')   # what a count would keep
        assertInventoryMatchesLedger(self)

    def test_the_excel_carries_the_same_title(self):
        rows = excel_rows(self.client.get(self.url(top=3) + '&export=excel'))
        self.assertIn('أعلى 3 عملاء في صافي المبيعات', rows[0][0])
        self.assertEqual([row[1] for row in rows[2:5]], [90, 70, 50])
        assertInventoryMatchesLedger(self)

    def test_arabic_counting(self):
        self.assertEqual(counted('العميل', 10), '10 عملاء')
        self.assertEqual(counted('العميل', 20), '20 عميل')
        self.assertEqual(counted('الفئة الرئيسية', 5), '5 فئات رئيسية')
        self.assertEqual(counted('الفئة الرئيسية', 15), '15 فئة رئيسية')


class CompareLookTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.cola = make_product(cls.w.category, 'كولا', barcode='6221000000956', sale_price=D('10'))
        make_invoice(cls.w, 'PURCHASE', lines=[(cls.w.product, 100, 4), (cls.cola, 100, 4)], payment_type='CREDIT',
                     date=TODAY - datetime.timedelta(days=70))
        last_month = (TODAY.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
        make_invoice(cls.w, lines=[(cls.w.product, 4, 10)], payment_type='CREDIT', date=last_month)
        cls.sale = make_invoice(cls.w, lines=[(cls.w.product, 5, 10), (cls.cola, 2, 10)], payment_type='CREDIT',
                                date=TODAY.replace(day=1))

    def setUp(self):
        login(self.client, self.w.admin)

    def test_one_line_arrow_and_percent_new_and_nothing(self):
        self.assertEqual(_cmp({'prev': D('80'), 'diff': D('10'), 'pct': None}, 'money', 'up'),
                         {'text': '▲ 12.5%', 'tone': 'good', 'tip': 'الفترة اللي فاتت: 80.00 — الفرق: +10.00'})
        self.assertEqual(_cmp({'prev': D('0'), 'diff': D('108.53'), 'pct': None}, 'money', 'up'),
                         {'text': 'جديد', 'tone': 'good', 'tip': 'الفترة اللي فاتت: 0.00 — الفرق: +108.53'})
        self.assertIsNone(_cmp({'prev': D('0'), 'diff': D('0'), 'pct': None}, 'money', 'up'))
        self.assertEqual(_cmp({'prev': D('40'), 'diff': D('-40'), 'pct': None}, 'money', 'up')['text'], '▼ 100%')

    def test_the_colour_follows_the_meaning_not_the_sign(self):
        self.assertEqual(_cmp({'prev': D('10'), 'diff': D('5'), 'pct': None}, 'money', 'down')['tone'], 'bad')
        self.assertEqual(_cmp({'prev': D('10'), 'diff': D('-5'), 'pct': None}, 'money', 'down')['tone'], 'good')
        self.assertEqual(_cmp({'prev': D('10'), 'diff': D('-5'), 'pct': None}, 'money', 'up')['tone'], 'bad')
        self.assertEqual(_cmp({'prev': D('10'), 'diff': D('5'), 'pct': None}, 'money', 'neutral')['tone'], 'neutral')

    def test_the_screen_a_cost_that_grew_is_red_and_a_new_product_is_new(self):
        sel = Selection('sales_lines', d1='product', measures=['net_sales', 'cost', 'tax'], period='this_month',
                        compare='previous')
        r = self.client.get(screen_url(sel))
        result = r.context['result']
        self.assertEqual({c.key: c.better for c in result.columns},
                         {'net_sales': 'up', 'cost': 'down', 'tax': 'neutral'})
        names = [row['cells'][0]['text'] for row in r.context['rows']]
        cells = {name: [c for c in row['cells'] if c.get('num')] for name, row in zip(names, r.context['rows'])}
        product, cola = cells[self.w.product.name], cells['كولا']
        self.assertEqual(product[0]['cmp']['text'], '▲ 25%')                     # 40 -> 50 sales
        self.assertEqual(product[0]['cmp']['tone'], 'good')
        self.assertEqual(product[1]['cmp']['tone'], 'bad')                       # the cost grew: red
        self.assertEqual((cola[0]['cmp']['text'], cola[1]['cmp']['text']), ('جديد', 'جديد'))
        self.assertContains(r, 'adv-cmp-bad')
        self.assertContains(r, 'مقارنة بـ ')
        self.assertContains(r, 'title="الفترة اللي فاتت: 40.00 — الفرق: +10.00"')
        assertInventoryMatchesLedger(self)

    def test_the_excel_has_the_earlier_period_and_the_change(self):
        sel = Selection('sales_lines', d1='product', measures=['net_sales'], period='this_month', compare='previous')
        rows = excel_rows(self.client.get(screen_url(sel, export='excel')))
        self.assertEqual(rows[1], ['الصنف', 'صافي المبيعات', 'صافي المبيعات — الفترة السابقة',
                                   'صافي المبيعات — التغيير %'])
        lines = {row[0]: row[1:] for row in rows[2:-1]}
        self.assertEqual(lines[self.w.product.name], [50, 40, 25])
        self.assertEqual(lines['كولا'], [20, 0, 'جديد'])
        assertInventoryMatchesLedger(self)
