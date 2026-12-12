"""التقارير المتقدمة — المرحلة 1: المحرك ومصدر المبيعات وشاشة التركيب. الأرقام من الدفاتر نفسها، نفس أرقام تقرير
الأصناف القديم، الإجماليات على كل النتيجة، المقارنة، النزول لأسفل، المحوري ومجاميعه، الاختيارات في الـ URL،
التقارير المحفوظة، صلاحية التكلفة، نطاق الفرع، الحماية، وعدد استعلامات ثابت."""
import datetime
import io
from decimal import Decimal as D
from unittest import mock

from django.contrib.messages import get_messages
from django.db import OperationalError, connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.datastructures import MultiValueDict

from apps.tenant.advanced_reports.engine.definition import Selection
from apps.tenant.advanced_reports.engine.query import run
from apps.tenant.advanced_reports.engine.registry import DATASETS, PRESETS
from apps.tenant.advanced_reports.models import SavedReport
from apps.tenant.advanced_reports.views import screen_url
from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_branch,
                                              make_invoice, make_product, make_user, make_warehouse)

TODAY = datetime.date.today()
EVERYTHING = ['qty', 'gross_sales', 'discount', 'net_sales', 'cost', 'bonus_cost', 'tax', 'invoices',
              'return_invoices', 'lines', 'returns_value']


def balance(code):
    """Debit − credit posted on ``code`` (the test database holds this test's entries only)."""
    from django.db.models import Sum
    from apps.tenant.accounting.models import JournalItem
    agg = JournalItem.objects.filter(account__code=code, entry__status='POSTED').aggregate(d=Sum('debit'),
                                                                                          c=Sum('credit'))
    return (agg['d'] or D('0')) - (agg['c'] or D('0'))


def preset(key, **changes):
    """The screen's URL of a ready-made report, with some of its choices changed."""
    sel = PRESETS[key].selection
    return screen_url(sel.replace(**changes) if changes else sel)


def figures(result):
    return [([v for _, v, _ in r['keys']], r['values']) for r in result.rows], result.totals


def messages_of(response):
    return [str(m) for m in get_messages(response.wsgi_request)]


class AdvancedBase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def engine(self, d1='invoice_type', measures=EVERYTHING, user=None, d2='', **choices):
        request = RequestFactory().get('/')
        request.user = user or self.w.admin
        sel = Selection('sales_lines', d1=d1, d2=d2, measures=list(measures), **{'period': 'today', **choices})
        return run(sel, request)


class LedgerReconciliationTests(AdvancedBase):
    """صافي المبيعات = حركة الإيرادات ناقص مردودات المبيعات، التكلفة = تكلفة المبيعات، تكلفة البونص = حساب العروض."""

    def test_sale_return_discount_bonus_and_a_carton_match_the_ledger(self):
        from apps.tenant.inventory.models import ProductUoM, UnitOfMeasure
        from apps.tenant.invoicing.bonus import make_bonus_line
        from apps.tenant.pricing import promotions as promos
        from apps.tenant.pricing.models import Promotion
        from apps.tenant.services.invoice_service import confirm_invoice

        juice = make_product(name='عصير علبة', sale_price=D('11'), is_taxable=False)
        carton = ProductUoM.objects.create(product=juice, uom=UnitOfMeasure.objects.get_or_create(name='كرتونة')[0],
                                           conversion_factor=D('12'))
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 100, 4), (juice, 100, 8)], payment_type='CREDIT')
        promo = promos.save_promotion(Promotion(
            name='10 + 1', buy_product=self.w.product, buy_qty=D('10'), free_product=self.w.product, free_qty=D('1'),
            for_office=True, date_from=datetime.date(2026, 1, 1)), [])

        sale = make_invoice(self.w, lines=[(self.w.product, 10, 100, 14)], payment_type='CREDIT', confirm=False)
        make_bonus_line(sale, promo, 1)
        sale.recalculate_totals()
        confirm_invoice(sale.id)

        second = make_invoice(self.w, lines=[(juice, 1, 120), (juice, 5, 11)], payment_type='CREDIT', confirm=False)
        line = second.lines.order_by('id').first()
        line.uom, line.discount_pct = carton, D('10')                     # a carton of 12 at 120, 10% off
        line.save()
        second.recalculate_totals()
        second.paid_credit = second.total_amount
        second.save(update_fields=['paid_credit'])
        confirm_invoice(second.id)

        make_invoice(self.w, 'RETURN_SALE', lines=[(juice, 2, 11)], payment_type='CREDIT', parent_invoice=second)

        t = self.engine().totals
        self.assertEqual(t['net_sales'], D('1141'))                      # 1000 + 108 + 55 − 22
        self.assertEqual((t['gross_sales'], t['discount']), (D('1153'), D('12')))    # the bonus is no discount
        self.assertEqual(t['qty'], D('25'))                              # 10 + 12 + 5 − 2, the bonus given not sold
        self.assertEqual(t['returns_value'], D('22'))
        self.assertEqual((t['invoices'], t['return_invoices'], t['lines']), (2, 1, 4))
        self.assertEqual(t['net_sales'], -(balance('4100') + balance('4120')))
        self.assertEqual(t['cost'], balance('5100'))
        self.assertEqual(t['bonus_cost'], balance('5260'))
        self.assertEqual(t['bonus_cost'], D('4'))
        self.assertEqual(t['tax'], -balance('2130'))
        assertInventoryMatchesLedger(self)


class ParityAndTotalsTests(AdvancedBase):

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.products = [make_product(cls.w.category, f'صنف {i:03d}', sale_price=D('10')) for i in range(120)]
        make_invoice(cls.w, 'PURCHASE', lines=[(p, 50, 4) for p in cls.products], payment_type='CREDIT')
        cls.yesterday = TODAY - datetime.timedelta(days=1)
        make_invoice(cls.w, lines=[(p, 1, 10 + i) for i, p in enumerate(cls.products[:10])], payment_type='CREDIT',
                     date=cls.yesterday)
        make_invoice(cls.w, lines=[(p, 2, 10 + i) for i, p in enumerate(cls.products[10:])], payment_type='CREDIT')
        make_invoice(cls.w, 'RETURN_SALE', lines=[(cls.products[0], 1, 10)], payment_type='CREDIT',
                     date=cls.yesterday)

    def setUp(self):
        login(self.client, self.w.admin)

    def custom(self, start, end):
        return {'period': 'custom', 'date_from': start.isoformat(), 'date_to': end.isoformat()}

    def test_the_same_figures_as_the_product_sales_report(self):
        old = self.client.get(reverse('core:report_sales_product'),
                              {'start_date': self.yesterday.isoformat(), 'end_date': TODAY.isoformat()})
        old_rows = {r['product__id']: r for r in old.context['paginator'].object_list}
        result = self.engine('product', ['qty', 'net_sales', 'cost'], **self.custom(self.yesterday, TODAY))
        self.assertEqual(len(result.rows), len(old_rows))
        for row in result.rows:
            o = old_rows[row['keys'][0][1]]
            self.assertEqual((row['values']['qty'], row['values']['net_sales'], row['values']['cost']),
                             (o['total_qty'], o['total_revenue'], o['total_cogs']))
        assertInventoryMatchesLedger(self)

    def test_the_totals_line_is_the_whole_result_not_the_page(self):
        r = self.client.get(preset('sales_by_product', view='table', **self.custom(self.yesterday, TODAY)))
        result = r.context['result']
        self.assertEqual(len(result.rows), 120)
        self.assertEqual(len(r.context['rows']), 50)                       # one page shown
        self.assertEqual(result.totals['net_sales'], sum(row['values']['net_sales'] for row in result.rows))
        expected = sum(D(10 + i) for i in range(10)) + sum(2 * D(10 + i) for i in range(110)) - D('10')
        self.assertEqual(result.totals['net_sales'], expected)
        self.assertContains(r, f'{expected:,.2f}')
        self.assertEqual(result.totals['invoices'], 2)                     # sales only, the return is not one

    def test_the_screen_limit_cuts_the_rows_not_the_totals(self):
        request = RequestFactory().get('/')
        request.user = self.w.admin
        sel = Selection('sales_lines', d1='product', measures=['net_sales'], **self.custom(self.yesterday, TODAY))
        cut = run(sel, request, limit=100)
        self.assertTrue(cut.truncated)
        self.assertEqual(len(cut.rows), 100)
        self.assertEqual(cut.totals, run(sel, request).totals)

    def test_top_n_by_a_figure(self):
        result = self.engine('product', ['net_sales'], sort='net_sales', direction='desc', top=3,
                             **self.custom(self.yesterday, TODAY))
        self.assertEqual([r['keys'][0][2] for r in result.rows], ['صنف 119', 'صنف 118', 'صنف 117'])
        result = self.engine('product', ['net_sales'], sort='net_sales', direction='asc', top=1,
                             **self.custom(self.yesterday, TODAY))
        self.assertEqual([r['keys'][0][2] for r in result.rows], ['صنف 000'])        # 10 − 10 returned

    def test_the_query_count_does_not_grow_with_the_rows(self):
        self.client.get(preset('sales_by_product'))                        # the session's first-request queries
        counts = []
        for day in (self.yesterday, TODAY):                                # 10 rows, then 110 rows
            with CaptureQueriesContext(connection) as ctx:
                r = self.client.get(preset('sales_by_product', view='table', **self.custom(day, day)))
            self.assertEqual(r.status_code, 200)
            counts.append(len(ctx.captured_queries))
        self.assertEqual(len(r.context['result'].rows), 110)
        self.assertEqual(counts[0], counts[1])

    def test_excel_has_every_row_and_the_totals(self):
        import openpyxl
        r = self.client.get(preset('sales_by_product', **self.custom(self.yesterday, TODAY)) + '&export=excel')
        ws = openpyxl.load_workbook(io.BytesIO(r.content)).active
        rows = list(ws.iter_rows(values_only=True))
        self.assertEqual(len(rows), 2 + 120 + 1)                          # title, head, rows, totals
        self.assertEqual(rows[-1][0], 'الإجمالي')

    def test_a_heavy_report_shows_a_message_not_an_error(self):
        from psycopg2 import errors
        cancelled = OperationalError('canceling statement due to statement timeout')
        cancelled.__cause__ = errors.QueryCanceled()
        with mock.patch('apps.tenant.advanced_reports.engine.query._query', side_effect=cancelled):
            r = self.client.get(preset('sales_by_product'))
        self.assertEqual(r.status_code, 200)
        self.assertIn('التقرير تقيل — ضيّق الفترة أو قلّل الاختيارات.', messages_of(r))


class CompareDrillPivotTests(AdvancedBase):

    @classmethod
    def setUpTestData(cls):
        from apps.tenant.inventory.models import Category
        super().setUpTestData()
        cls.drinks = Category.objects.create(name='مشروبات')
        cls.cola = make_product(cls.drinks, 'كولا', sale_price=D('10'))
        make_invoice(cls.w, 'PURCHASE', lines=[(cls.cola, 50, 4), (cls.w.product, 50, 4)], payment_type='CREDIT',
                     date=TODAY.replace(day=1) - datetime.timedelta(days=40))
        cls.last_month_day = (TODAY.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
        make_invoice(cls.w, lines=[(cls.cola, 3, 10)], payment_type='CREDIT', date=cls.last_month_day)
        cls.a = make_invoice(cls.w, lines=[(cls.cola, 5, 10), (cls.w.product, 2, 10)], payment_type='CREDIT')
        cls.b = make_invoice(cls.w, lines=[(cls.cola, 1, 10)], payment_type='CASH')

    def setUp(self):
        login(self.client, self.w.admin)

    def test_compare_with_last_month(self):
        r = self.client.get(preset('sales_by_category', compare='previous'))
        result = r.context['result']
        cell = result.compare_totals['net_sales']
        self.assertEqual((cell['prev'], cell['diff'], round(cell['pct'], 2)), (D('30'), D('50'), D('166.67')))
        row = next(x for x in result.rows if x['keys'][0][1] == self.drinks.pk)
        self.assertEqual((row['values']['net_sales'], row['compare']['net_sales']['prev']), (D('60'), D('30')))
        self.assertEqual(result.compare_from, self.last_month_day)        # the same days of last month

    def test_drill_category_then_product_then_invoices(self):
        r = self.client.get(preset('sales_by_category'))
        self.assertEqual(r.context['result'].next_dim, 'product')
        row = next(x for x in r.context['rows'] if x['cells'][0]['text'] == 'مشروبات')
        r = self.client.get(row['cells'][0]['drill'])
        result = r.context['result']
        self.assertEqual((result.dims, result.next_dim), (['product'], 'invoice'))
        self.assertEqual([x['keys'][0][2] for x in result.rows], ['كولا'])
        self.assertEqual(r.context['chips'][0]['value'], 'مشروبات')          # the active filter, by name
        r = self.client.get(r.context['rows'][0]['cells'][0]['drill'])
        result = r.context['result']
        self.assertEqual(result.next_dim, '')
        self.assertEqual(sorted(x['keys'][0][1] for x in result.rows), sorted([self.a.pk, self.b.pk]))
        self.assertContains(r, reverse('invoicing:invoice_detail', args=[self.a.pk]))
        self.assertEqual(result.totals['net_sales'], D('60'))

    def test_multi_select_filter(self):
        result = self.engine('product', ['net_sales'], period='this_month',
                             filters={'payment_type': ['CASH', 'CREDIT'], 'category': [str(self.drinks.pk)]})
        self.assertEqual(result.totals['net_sales'], D('60'))
        result = self.engine('product', ['net_sales'], period='this_month', filters={'payment_type': ['CASH']})
        self.assertEqual(result.totals['net_sales'], D('10'))

    def test_two_dimensions_are_a_pivot_whose_subtotals_are_the_plain_tables(self):
        r = self.client.get(screen_url(Selection('sales_lines', d1='category', d2='payment_type', view='pivot',
                                                 measures=['net_sales', 'invoices'])))
        self.assertEqual(r.context['sel'].view, 'pivot')
        pivot = r.context['pivot']
        from apps.tenant.invoicing.models import Invoice
        names = dict(Invoice.PAYMENT_TYPE_CHOICES)
        self.assertEqual(sorted(pivot['heads']), sorted([names['CASH'], names['CREDIT']]))
        result = r.context['result']
        by_category = self.engine('category', ['net_sales', 'invoices'], period='this_month')
        by_payment = self.engine('payment_type', ['net_sales', 'invoices'], period='this_month')
        self.assertEqual([(x['keys'][0][1], x['values']) for x in result.row_totals],
                         [(x['keys'][0][1], x['values']) for x in by_category.rows])
        self.assertEqual([(x['keys'][0][1], x['values']) for x in result.col_totals],
                         [(x['keys'][0][1], x['values']) for x in by_payment.rows])
        self.assertEqual(result.totals, by_category.totals)
        self.assertEqual([line['total'] for line in pivot['lines']],
                         [f"{x['values']['net_sales']:,.2f}" for x in by_category.rows])
        self.assertEqual(result.totals['invoices'], 2)                     # a distinct count, never a sum of cells

    def test_a_chart_and_a_heatmap(self):
        r = self.client.get(preset('sales_by_category', view='bar'))
        self.assertEqual(r.context['chart']['type'], 'bar')
        self.assertIn('مشروبات', r.context['chart']['labels'])
        r = self.client.get(preset('sales_by_hour_weekday'))
        self.assertEqual(r.context['sel'].view, 'heatmap')
        self.assertTrue(r.context['pivot']['lines'])


class SelectionInTheUrlTests(AdvancedBase):

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        make_invoice(cls.w, 'PURCHASE', lines=[(cls.w.product, 50, 4), (cls.w.product2, 50, 20)],
                     payment_type='CREDIT')
        make_invoice(cls.w, lines=[(cls.w.product, 4, 10), (cls.w.product2, 1, 50)], payment_type='CREDIT')
        make_invoice(cls.w, lines=[(cls.w.product, 1, 10)], payment_type='CASH')

    def setUp(self):
        login(self.client, self.w.admin)

    def test_a_link_opens_the_same_as_the_same_choices_on_the_screen(self):
        sel = Selection('sales_lines', d1='product', measures=['qty', 'net_sales', 'profit'],
                        filters={'payment_type': ['CREDIT', 'CASH']}, sort='net_sales', direction='asc', top=5,
                        compare='previous', drill=['invoice'])
        linked = self.client.get(screen_url(sel)).context['result']
        form = {'d1': 'product', 'd2': '', 'm': ['qty', 'net_sales', 'profit'], 'f_payment_type': ['CREDIT', 'CASH'],
                'period': 'this_month', 'date_from': '', 'date_to': '', 'compare': 'previous', 'sort': 'net_sales',
                'dir': 'asc', 'top': '5', 'view': 'table', 'drill': 'invoice', 'q': ''}
        screen = self.client.get(reverse('advanced_reports:source', args=['sales_lines']), form).context['result']
        self.assertEqual(figures(linked), figures(screen))
        self.assertEqual(linked.compare_totals, screen.compare_totals)
        parsed, warnings = Selection.from_params(DATASETS['sales_lines'], MultiValueDict(
            {k: [v for _, v in sel.to_params() if _ == k] for k, _ in sel.to_params()}), self.w.admin)
        self.assertEqual((parsed, warnings), (sel, []))

    def test_every_preset_opens(self):
        for key in PRESETS:
            r = self.client.get(preset(key))
            self.assertEqual(r.status_code, 200, key)
            self.assertFalse(messages_of(r), key)

    def test_a_tampered_url_is_ignored_with_a_message_not_an_error(self):
        url = reverse('advanced_reports:source', args=['sales_lines'])
        r = self.client.get(url, {'d1': 'salary', 'd2': 'password', 'm': ['net_sales', 'secret'], 'f_nope': '1',
                                  'f_product': 'abc', 'sort': 'hack', 'view': 'pie3d', 'period': 'forever'})
        self.assertEqual(r.status_code, 200)
        sel = r.context['sel']
        self.assertEqual((sel.d1, sel.d2, sel.measures, sel.filters, sel.view, sel.period),
                         ('product', '', ['net_sales'], {}, 'table', 'this_month'))
        self.assertEqual(len(messages_of(r)), 7)

    def test_the_owner_saves_changes_on_the_same_report_and_renames_it(self):
        sel = Selection('sales_lines', d1='product', measures=['net_sales'])
        self.client.post(reverse('advanced_reports:save'), {'dataset': 'sales_lines', 'name': 'الأصناف',
                                                            'query': sel.query()}, follow=True)
        report = SavedReport.objects.get(name='الأصناف')
        r = self.client.get(reverse('advanced_reports:saved', args=[report.pk]), follow=True)
        self.assertContains(r, 'حفظ التعديلات')
        self.assertContains(r, 'احفظ كتقرير جديد')
        changed = sel.replace(d1='payment_type', measures=['net_sales', 'invoices'])
        self.client.post(reverse('advanced_reports:saved_update', args=[report.pk]),
                         {'name': 'الأصناف', 'query': changed.query(), 'action': 'update'}, follow=True)
        report.refresh_from_db()
        self.assertEqual((SavedReport.objects.count(), Selection.from_json(report.selection)), (1, changed))
        self.client.post(reverse('advanced_reports:saved_update', args=[report.pk]),
                         {'name': 'طرق الدفع', 'query': sel.query(), 'action': 'rename'}, follow=True)
        report.refresh_from_db()
        self.assertEqual((report.name, Selection.from_json(report.selection)), ('طرق الدفع', changed))

    def test_a_shared_report_of_someone_else_is_only_copied(self):
        sel = Selection('sales_lines', d1='product', measures=['net_sales'])
        shared = SavedReport.objects.create(name='تقرير المدير', dataset='sales_lines', selection=sel.to_dict(),
                                            owner=self.w.admin, shared=True)
        other = make_user('reader', role='CASHIER', branch=self.w.branch, perms=('core.view_sales_reports',))
        login(self.client, other)
        r = self.client.get(reverse('advanced_reports:saved', args=[shared.pk]), follow=True)
        self.assertContains(r, 'احفظ نسخة ليّا')
        self.assertNotContains(r, 'حفظ التعديلات')
        r = self.client.post(reverse('advanced_reports:saved_update', args=[shared.pk]),
                             {'name': 'اتغيّر', 'query': 'd1=branch&m=net_sales'})
        self.assertEqual(r.status_code, 404)
        shared.refresh_from_db()
        self.assertEqual((shared.name, Selection.from_json(shared.selection)), ('تقرير المدير', sel))
        self.client.post(reverse('advanced_reports:save'), {'dataset': 'sales_lines', 'name': 'نسخة من تقرير المدير',
                                                            'query': sel.query()}, follow=True)
        copy = SavedReport.objects.get(owner=other)
        self.assertEqual((copy.shared, Selection.from_json(copy.selection)), (False, sel))

    def test_save_and_open_again_gives_the_same_result(self):
        sel = Selection('sales_lines', d1='payment_type', measures=['net_sales', 'invoices', 'avg_invoice'],
                        filters={'product': [str(self.w.product.pk)]}, compare='previous')
        first = self.client.get(screen_url(sel)).context['result']
        r = self.client.post(reverse('advanced_reports:save'), {'dataset': 'sales_lines', 'name': 'كاش وآجل للأرز',
                                                                'query': sel.query()})
        saved = SavedReport.objects.get(name='كاش وآجل للأرز')
        self.assertEqual((saved.owner, saved.shared, Selection.from_json(saved.selection)), (self.w.admin, False, sel))
        r = self.client.get(reverse('advanced_reports:saved', args=[saved.pk]), follow=True)
        self.assertEqual(figures(r.context['result']), figures(first))
        self.assertEqual(r.context['title'], 'كاش وآجل للأرز')
        self.assertContains(self.client.get(reverse('advanced_reports:index')), 'كاش وآجل للأرز')


class PermissionAndBranchTests(AdvancedBase):

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.other = make_branch('فرع الإسكندرية', code='ALX')
        cls.other_wh = make_warehouse(cls.other, 'مخزن الإسكندرية', code='WH-ALX')
        make_invoice(cls.w, 'PURCHASE', lines=[(cls.w.product, 50, 4)], payment_type='CREDIT')
        make_invoice(cls.w, 'PURCHASE', lines=[(cls.w.product, 50, 4)], payment_type='CREDIT', branch=cls.other,
                     warehouse=cls.other_wh)
        make_invoice(cls.w, lines=[(cls.w.product, 2, 10)], payment_type='CREDIT')
        make_invoice(cls.w, lines=[(cls.w.product, 7, 10)], payment_type='CREDIT', branch=cls.other,
                     warehouse=cls.other_wh)

    def branch_user(self, name='branch_viewer', *perms):
        return make_user(name, role='CASHIER', branch=self.w.branch, perms=('core.view_sales_reports', *perms))

    def test_without_the_cost_permission_no_cost_on_screen_or_in_excel(self):
        import openpyxl
        user = self.branch_user('viewer')
        self.assertFalse(user.has_perm('core.view_cost_figures'))
        login(self.client, user)
        r = self.client.get(preset('sales_by_product', view='table'))
        self.assertEqual(r.status_code, 200)
        self.assertEqual([c.key for c in r.context['columns']], ['qty', 'net_sales', 'avg_unit_price', 'invoices'])
        for key in ('cost', 'profit', 'margin_pct'):
            self.assertNotContains(r, f'data-measure="{key}"')
            self.assertNotContains(r, f'name="m" value="{key}"')            # not even offered as a choice
        self.assertContains(r, 'data-measure="net_sales"')
        r = self.client.get(preset('sales_by_product') + '&m=cost&export=excel')
        head = list(openpyxl.load_workbook(io.BytesIO(r.content)).active.iter_rows(values_only=True))[1]
        self.assertNotIn('التكلفة', head)
        self.assertNotIn('الربح', head)

    def test_with_it_the_cost_columns_show(self):
        login(self.client, self.branch_user('costs', 'core.view_cost_figures'))
        r = self.client.get(preset('sales_by_product', view='table'))
        self.assertContains(r, 'data-measure="cost"')
        self.assertContains(r, 'data-measure="margin_pct"')

    def test_a_branch_user_sees_only_their_branch(self):
        user = self.branch_user()
        login(self.client, user)
        r = self.client.get(preset('sales_by_product') + '&branch=all')
        self.assertEqual(r.context['result'].totals['net_sales'], D('20'))
        self.assertEqual(self.engine(measures=['net_sales'], user=user).totals['net_sales'], D('20'))
        self.assertEqual(self.engine(measures=['net_sales']).totals['net_sales'], D('90'))      # the admin, all
        options = [lbl for _, lbl, _ in next(b for b in r.context['filter_boxes'] if b['key'] == 'branch')['options']]
        self.assertEqual(options, ['الفرع الرئيسي'])

    def test_a_shared_report_from_the_manager_shows_a_branch_user_their_branch_only(self):
        login(self.client, self.w.admin)
        self.client.get(reverse('advanced_reports:index'), {'branch': 'all'})       # the admin: every branch
        sel = Selection('sales_lines', d1='branch', measures=['net_sales', 'cost'])
        self.client.post(reverse('advanced_reports:save'), {'dataset': 'sales_lines', 'name': 'الفروع',
                                                            'query': sel.query(), 'shared': '1'}, follow=True)
        saved = SavedReport.objects.get(name='الفروع')
        self.assertTrue(saved.shared)
        self.assertEqual(len(self.client.get(reverse('advanced_reports:saved', args=[saved.pk]),
                                             follow=True).context['result'].rows), 2)
        login(self.client, self.branch_user())
        self.assertContains(self.client.get(reverse('advanced_reports:index')), 'الفروع')
        r = self.client.get(reverse('advanced_reports:saved', args=[saved.pk]), follow=True)
        result = r.context['result']
        self.assertEqual([x['keys'][0][1] for x in result.rows], [self.w.branch.pk])
        self.assertEqual(result.totals['net_sales'], D('20'))
        self.assertEqual([c.key for c in result.columns], ['net_sales'])          # no cost for them, still

    def test_sharing_needs_its_permission_and_a_personal_report_is_the_owners(self):
        user = self.branch_user('sharer')
        login(self.client, user)
        self.client.post(reverse('advanced_reports:save'), {'dataset': 'sales_lines', 'name': 'بتاعي',
                                                            'query': 'd1=product&m=net_sales', 'shared': '1'},
                         follow=True)                                     # the messages are read here
        mine = SavedReport.objects.get(name='بتاعي')
        self.assertFalse(mine.shared)
        login(self.client, self.branch_user('someone_else'))
        self.assertNotContains(self.client.get(reverse('advanced_reports:index')), 'بتاعي')
        self.assertEqual(self.client.get(reverse('advanced_reports:saved', args=[mine.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('advanced_reports:saved_delete', args=[mine.pk])).status_code, 404)
        login(self.client, user)
        self.client.post(reverse('advanced_reports:saved_delete', args=[mine.pk]))
        self.assertFalse(SavedReport.objects.filter(pk=mine.pk).exists())

    def test_without_the_reports_permission_the_report_is_refused(self):
        login(self.client, make_user('nobody', role='CASHIER', branch=self.w.branch))
        r = self.client.get(preset('sales_by_product'))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.engine(measures=['net_sales'], user=make_user('nobody2', role='CASHIER'))
                         .totals['net_sales'], D('0'))

    def test_the_section_page_lists_the_reports(self):
        login(self.client, self.w.admin)
        r = self.client.get(reverse('advanced_reports:index'))
        self.assertContains(r, 'المبيعات حسب الساعة ويوم الأسبوع')
        self.assertContains(r, reverse('advanced_reports:source', args=['sales_lines']))


class DefinitionTests(TestCase):

    def test_a_selection_round_trips_through_json(self):
        sel = PRESETS['sales_by_category'].selection.replace(filters={'payment_type': ['CASH']}, top=10)
        self.assertEqual(Selection.from_json(sel.to_json()), sel)

    def test_shared_dimensions_have_one_key_and_label(self):
        from apps.tenant.advanced_reports.engine import dimensions
        ds = DATASETS['sales_lines']
        self.assertEqual(ds.dimensions['product'].label, dimensions.product().label)
        for key in ('day', 'week', 'month', 'quarter', 'year', 'hour', 'weekday', 'product', 'category', 'customer',
                    'branch', 'warehouse'):
            self.assertIn(key, ds.dimensions)

    def test_compare_periods(self):
        from apps.tenant.advanced_reports.engine.periods import compare_period
        self.assertEqual(compare_period(datetime.date(2026, 3, 1), datetime.date(2026, 3, 31), 'previous'),
                         (datetime.date(2026, 2, 1), datetime.date(2026, 2, 28)))
        self.assertEqual(compare_period(datetime.date(2026, 12, 1), datetime.date(2026, 12, 7), 'previous'),
                         (datetime.date(2026, 11, 1), datetime.date(2026, 11, 7)))       # the month to date
        self.assertEqual(compare_period(datetime.date(2026, 3, 1), datetime.date(2026, 3, 31), 'previous'),
                         (datetime.date(2026, 2, 1), datetime.date(2026, 2, 28)))
        self.assertEqual(compare_period(datetime.date(2026, 5, 1), datetime.date(2026, 5, 31), 'previous'),
                         (datetime.date(2026, 4, 1), datetime.date(2026, 4, 30)))
        self.assertEqual(compare_period(datetime.date(2028, 3, 1), datetime.date(2028, 3, 31), 'previous'),
                         (datetime.date(2028, 2, 1), datetime.date(2028, 2, 29)))
        self.assertEqual(compare_period(datetime.date(2026, 10, 1), datetime.date(2026, 11, 20), 'previous'),
                         (datetime.date(2026, 7, 1), datetime.date(2026, 8, 20)))        # the quarter to date
        self.assertEqual(compare_period(datetime.date(2026, 1, 1), datetime.date(2026, 5, 10), 'previous'),
                         (datetime.date(2025, 1, 1), datetime.date(2025, 5, 10)))        # the year to date
        self.assertEqual(compare_period(datetime.date(2026, 10, 1), datetime.date(2026, 11, 30), 'previous'),
                         (datetime.date(2026, 8, 1), datetime.date(2026, 9, 30)))        # two whole months
        self.assertEqual(compare_period(datetime.date(2026, 3, 5), datetime.date(2026, 3, 31), 'previous'),
                         (datetime.date(2026, 2, 6), datetime.date(2026, 3, 4)))         # any other: the same length
        self.assertEqual(compare_period(datetime.date(2026, 5, 31), datetime.date(2026, 5, 31), 'previous'),
                         (datetime.date(2026, 5, 30), datetime.date(2026, 5, 30)))
        self.assertEqual(compare_period(datetime.date(2028, 2, 29), datetime.date(2028, 2, 29), 'last_year'),
                         (datetime.date(2027, 2, 28), datetime.date(2027, 2, 28)))


class CountsAndCalendarTests(AdvancedBase):
    """عدد الفواتير بيع بس، يوم الأسبوع من تاريخ الفاتورة، الأسبوع من السبت، والفئة الرئيسية = جذر الشجرة."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        make_invoice(cls.w, 'PURCHASE', lines=[(cls.w.product, 100, 4)], payment_type='CREDIT',
                     date=TODAY - datetime.timedelta(days=60))

    def test_invoices_are_sales_only_and_the_average_is_per_sale(self):
        for _ in range(3):
            make_invoice(self.w, lines=[(self.w.product, 10, 10)], payment_type='CREDIT')
        make_invoice(self.w, 'RETURN_SALE', lines=[(self.w.product, 5, 10)], payment_type='CREDIT')
        t = self.engine(measures=['net_sales', 'invoices', 'return_invoices', 'avg_invoice']).totals
        self.assertEqual((t['net_sales'], t['invoices'], t['return_invoices']), (D('250'), 3, 1))
        self.assertEqual(round(t['avg_invoice'], 2), D('83.33'))
        assertInventoryMatchesLedger(self)

    def test_the_weekday_is_the_invoice_date_not_when_it_was_keyed_in(self):
        import zoneinfo
        from apps.tenant.invoicing.models import Invoice
        thursday = TODAY - datetime.timedelta(days=(TODAY.isoweekday() - 4) % 7)
        saturday = thursday + datetime.timedelta(days=2)
        inv = make_invoice(self.w, lines=[(self.w.product, 1, 10)], payment_type='CREDIT', date=thursday)
        keyed = datetime.datetime.combine(saturday, datetime.time(14, 30), zoneinfo.ZoneInfo('Africa/Cairo'))
        Invoice.objects.filter(pk=inv.pk).update(created_at=keyed)
        period = {'period': 'custom', 'date_from': thursday.isoformat(), 'date_to': thursday.isoformat()}
        self.assertEqual([r['keys'][0][2] for r in self.engine('weekday', ['net_sales'], **period).rows], ['الخميس'])
        self.assertEqual([r['keys'][0][2] for r in self.engine('day', ['net_sales'], **period).rows],
                         [f'الخميس {thursday.isoformat()}'])
        self.assertEqual([r['keys'][0][1] for r in self.engine('hour', ['net_sales'], **period).rows], [14])

    def test_the_week_starts_on_saturday(self):
        from apps.tenant.advanced_reports.engine.periods import week_start
        saturday = week_start(TODAY)
        friday = saturday - datetime.timedelta(days=1)
        make_invoice(self.w, lines=[(self.w.product, 1, 10)], payment_type='CREDIT', date=friday)
        make_invoice(self.w, lines=[(self.w.product, 2, 10)], payment_type='CREDIT', date=saturday)
        if TODAY != saturday:
            make_invoice(self.w, lines=[(self.w.product, 4, 10)], payment_type='CREDIT')
        rows = self.engine('week', ['net_sales'], period='custom', date_from=friday.isoformat(),
                           date_to=TODAY.isoformat()).rows
        self.assertEqual([r['keys'][0][1] for r in rows], [saturday - datetime.timedelta(days=7), saturday])
        self.assertEqual(rows[0]['keys'][0][2], f'أسبوع يبدأ \u200e{friday - datetime.timedelta(days=6)}\u200e')
        this_week = self.engine('branch', ['net_sales'], period='this_week')
        self.assertEqual(this_week.date_from, saturday)
        self.assertEqual(this_week.totals['net_sales'], rows[1]['values']['net_sales'])

    def test_the_top_category_is_the_root_of_the_tree(self):
        from apps.tenant.inventory.models import Category
        drinks = Category.objects.create(name='مشروبات')
        soda = Category.objects.create(name='مياه غازية', parent=drinks)
        cans = Category.objects.create(name='كانز', parent=soda)
        can = make_product(cans, 'كانز كولا', sale_price=D('10'))
        make_invoice(self.w, 'PURCHASE', lines=[(can, 10, 4)], payment_type='CREDIT')
        make_invoice(self.w, lines=[(can, 3, 10)], payment_type='CREDIT')
        rows = self.engine('parent_category', ['net_sales'], filters={'parent_category': [str(drinks.pk)]}).rows
        self.assertEqual([(r['keys'][0][1], r['keys'][0][2], r['values']['net_sales']) for r in rows],
                         [(drinks.pk, 'مشروبات', D('30'))])


class SalePriceReportsTests(AdvancedBase):
    """«المبيعات حسب الصنف»: متوسط سعر بيع الوحدة جنب سعر البيع؛ و«متوسط سعر البيع للصنف شهر بشهر»."""

    def setUp(self):
        login(self.client, self.w.admin)
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 50, 4)], payment_type='CREDIT')
        make_invoice(self.w, lines=[(self.w.product, 2, 10), (self.w.product, 3, 8)], payment_type='CASH')

    def test_sales_by_product_shows_the_average_next_to_the_sale_price(self):
        r = self.client.get(preset('sales_by_product', view='table'))
        self.assertEqual(r.status_code, 200)
        keys = [c['key'] for c in r.context['table_cols']]
        self.assertEqual(keys[:5], ['d:product', 'm:qty', 'm:net_sales', 'm:avg_unit_price', 'a:product.sale_price'])
        row = r.context['result'].rows[0]
        self.assertEqual(row['values']['avg_unit_price'], D('44') / D('5'))           # (2×10 + 3×8) ÷ 5
        self.assertContains(r, 'متوسط سعر بيع الوحدة')
        self.assertContains(r, 'سعر البيع')
        assertInventoryMatchesLedger(self)

    def test_the_monthly_average_sale_price_pivot(self):
        p = PRESETS['sales_price_by_month']
        self.assertEqual(p.title, 'متوسط سعر البيع للصنف شهر بشهر')
        self.assertEqual((p.selection.d1, p.selection.d2, p.selection.view, p.selection.pivot_measure),
                         ('product', 'month', 'pivot', 'avg_unit_price'))
        r = self.client.get(preset('sales_price_by_month'))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context['pivot']['measure'].key, 'avg_unit_price')
        self.assertContains(r, '8.80')
        assertInventoryMatchesLedger(self)
