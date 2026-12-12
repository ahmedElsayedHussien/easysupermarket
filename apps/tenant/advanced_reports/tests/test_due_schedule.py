"""التقارير المتقدمة — «الفواتير المفتوحة» و«جدول الاستحقاقات» و«التسويات»: سنين سابقة + الشهور + بعد السنة = المستحق +
غير المستحق؛ إجمالي المديونية = ده − تحت الحساب؛ فاتورة مستحقة في سنة قبل سنة الأعمدة في «سنوات سابقة» وفاتورة ديسمبر
بـ 60 يوم في «بعد السنة»؛ الخانة بتنزل لفواتير مجموعها = الخانة؛ الأعمدة الإضافية ما بتغيّرش عدد الصفوف؛ صافي التسويات
على كل فاتورة = المسدّد عليها في open_invoices."""
import datetime
from decimal import Decimal as D

from django.test import RequestFactory, TestCase

from apps.tenant.accounting.allocation_services import allocate, open_invoices, unallocate
from apps.tenant.accounting.models import Voucher
from apps.tenant.advanced_reports.engine.definition import Selection
from apps.tenant.advanced_reports.engine.query import run
from apps.tenant.advanced_reports.engine.registry import PRESETS
from apps.tenant.advanced_reports.sources.open_invoices import AFTER, PRIOR
from apps.tenant.advanced_reports.views import _fixed, screen_url
from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_partner)

TODAY = datetime.date.today()
YEAR = TODAY.year - 1                      # the columns' year: every invoice below is already dated
EVER = {'period': 'custom', 'date_from': '2000-01-01', 'date_to': TODAY.isoformat()}


class DueScheduleTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        w = cls.w = build_world()
        make_invoice(w, 'PURCHASE', lines=[(w.product, 100, 1)], payment_type='CREDIT')
        cls.a = make_partner('عميل الجدول أ')
        cls.b = make_partner('عميل الجدول ب')
        cls.b.payment_terms_days = 60
        cls.b.save()

        def sell(partner, amount, date, **kw):
            return make_invoice(w, lines=[(w.product, 1, D(amount))], payment_type='CREDIT', partner=partner,
                                date=date, **kw)

        cls.old = sell(cls.a, '100', datetime.date(YEAR - 1, 5, 1), due_date=datetime.date(YEAR - 1, 6, 1))
        cls.april = sell(cls.a, '300', datetime.date(YEAR, 3, 10), due_date=datetime.date(YEAR, 4, 9))
        cls.december = sell(cls.b, '200', datetime.date(YEAR, 12, 1))          # 60 days: due 30 January
        cls.receipt = Voucher.objects.create(
            voucher_type=Voucher.RECEIPT, amount=D('80'), partner=cls.a, account=cls.a.receivable_account,
            payment_method=Voucher.CASH, treasury=w.treasury, branch=w.branch, date=TODAY, description='تحصيل',
            created_by=w.admin)
        cls.receipt.confirm_voucher()
        allocate(cls.receipt, {cls.april.pk: D('40')}, w.admin)
        unallocate(cls.receipt, cls.april, D('10'), user=w.admin, reason='غلط في المبلغ')       # 30 settled, 50 left

    def setUp(self):
        login(self.client, self.w.admin)

    def request(self):
        request = RequestFactory().get('/')
        request.user = self.w.admin
        return request

    def schedule(self, **changes):
        sel = PRESETS['due_schedule_customers'].selection.replace(year=YEAR, **changes)
        return run(sel, self.request())

    def cells(self, result):
        return {(r['keys'][0][1], r['keys'][1][1]): r['values']['outstanding'] for r in result.rows}

    def test_due_dates_fall_in_their_columns(self):
        self.december.refresh_from_db()
        self.assertEqual(self.december.due_date, datetime.date(YEAR + 1, 1, 30))
        cells = self.cells(self.schedule())
        self.assertEqual(cells[(self.a.pk, PRIOR)], D('100'))                    # due the year before
        self.assertEqual(cells[(self.a.pk, 4)], D('270'))                        # 300 − 30 settled
        self.assertEqual(cells[(self.b.pk, AFTER)], D('200'))                    # December + 60 days
        self.assertNotIn((self.b.pk, 12), cells)

    def test_the_columns_add_up_to_due_and_not_due_and_the_debt(self):
        result = self.schedule()
        cells = self.cells(result)
        for row in result.row_totals:
            pid, v = row['keys'][0][1], row['values']
            columns = sum((x for (p, _), x in cells.items() if p == pid), D('0'))
            self.assertEqual(columns, v['overdue'] + v['not_due'], row['keys'])
            self.assertEqual(v['balance'], columns + v['on_account'], row['keys'])
        a = next(r['values'] for r in result.row_totals if r['keys'][0][1] == self.a.pk)
        self.assertEqual((a['on_account'], a['balance']), (D('-50'), D('320')))
        self.assertEqual(a['overdue'], D('370'))                                 # all due before today
        self.assertEqual(result.totals['balance'], D('520'))
        self.assertEqual([r['keys'][0][1] for r in result.row_totals], [self.a.pk, self.b.pk])   # biggest first
        self.assertEqual(sum(r['values']['outstanding'] for r in result.col_totals),
                         result.totals['overdue'] + result.totals['not_due'])

    def test_the_figures_are_open_invoices(self):
        data = open_invoices([self.a, self.b], 'SALE')
        result = run(Selection('open_invoices', d1='partner', measures=['outstanding', 'on_account'],
                               period='today'), self.request())
        got = {r['keys'][0][1]: (r['values']['outstanding'], -r['values']['on_account']) for r in result.rows
               if r['keys'][0][1] in data}
        self.assertEqual(got, {pid: (d['open_total'], d['on_account']) for pid, d in data.items()})

    def test_a_cell_leads_to_its_invoices(self):
        result = self.schedule()
        measure = next(c for c in result.columns if c.key == 'outstanding')
        fixed = _fixed(result, measure)
        line = next(x for x in fixed['lines'] if x['value'] == self.a.pk)
        cell = line['cells'][4]                                                  # April
        response = self.client.get(cell['link'])
        self.assertEqual(response.status_code, 200)
        down = response.context['result']
        self.assertEqual([r['keys'][0][1] for r in down.rows], [self.april.pk])
        self.assertEqual(sum(r['values']['outstanding'] for r in down.rows), cell['value'])
        side = dict(zip([c.key for c in fixed['side']], line['side']))
        self.assertIn(f'partner={self.a.pk}', side['on_account']['link'])        # «تحت الحساب» → its documents
        self.assertEqual(self.client.get(side['on_account']['link']).status_code, 200)

    def test_extra_columns_do_not_change_the_rows(self):
        plain = self.schedule(attrs={})
        full = self.schedule(attrs={'partner': ['code', 'terms', 'credit_limit', 'suspended', 'phone']})
        self.assertEqual(len(plain.row_totals), len(full.row_totals))
        self.assertEqual([r['values'] for r in plain.row_totals], [r['values'] for r in full.row_totals])
        self.assertEqual(full.row_totals[0]['attrs']['partner'][0], self.a.pk)

    def test_the_screen_excel_and_the_ready_reports_open(self):
        response = self.client.get(screen_url(self.schedule().selection))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="fixed-table"')
        self.assertContains(response, 'سنوات سابقة')
        self.assertContains(response, 'بعد السنة')
        excel = self.client.get(screen_url(self.schedule().selection, export='excel'))
        self.assertEqual(excel.status_code, 200)
        for key in ('due_schedule_suppliers', 'open_invoices_by_partner', 'open_invoices_by_age',
                    'settlements_by_partner', 'settlements_by_user', 'settlement_undos', 'settlements_detail'):
            self.assertEqual(self.client.get(screen_url(PRESETS[key].selection)).status_code, 200, key)

    def test_settlements_net_is_what_is_paid_on_each_invoice(self):
        result = run(Selection('settlements', d1='invoice', measures=['amount', 'allocated', 'unallocated', 'count'],
                               **EVER), self.request())
        got = {r['keys'][0][1]: r['values'] for r in result.rows}
        self.assertEqual((got[self.april.pk]['allocated'], got[self.april.pk]['unallocated'],
                          got[self.april.pk]['count']), (D('40'), D('10'), 2))
        paid = {r['invoice'].pk: r['paid'] for d in open_invoices([self.a, self.b], 'SALE', include_closed=True).values()
                for r in d['rows']}
        for pk, values in got.items():
            self.assertEqual(values['amount'], paid[pk])
        undos = run(Selection('settlements', d1='movement_row', measures=['unallocated'],
                              attrs={'movement_row': ['reason']}, filters={'movement': ['UNDO']}, **EVER),
                    self.request())
        self.assertEqual([r['attrs']['movement_row'] for r in undos.rows], [['غلط في المبلغ']])
        assertInventoryMatchesLedger(self)
