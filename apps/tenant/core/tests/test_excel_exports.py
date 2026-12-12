"""Every Excel the application exports is built by core.excel: right to left, the company / the title above the
table, the header frozen, every figure carrying its number format. One file from every exporting screen."""
import io
from decimal import Decimal as D

import openpyxl
from django.test import TestCase
from django.urls import reverse

from apps.tenant.advanced_reports.engine.registry import PRESETS
from apps.tenant.advanced_reports.views import screen_url
from apps.tenant.core.excel import Row, Sheet, build_workbook, read_table
from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_invoice)

ORG = 'شركة الإكسل الموحّد'


def numeric(v):
    return isinstance(v, (int, float, D)) and not isinstance(v, bool)


class BuildWorkbookTests(TestCase):
    def test_layout_formats_and_totals(self):
        wb = build_workbook('تقرير تجربة', [('الاسم', 'name'), ('المبلغ', 'amount', 'money'), ('الكمية', 'qty', 'qty'),
                                            ('النسبة', 'pct', 'pct'), ('التاريخ', 'day', 'date')],
                            [{'name': 'أ', 'amount': D('1234.5'), 'qty': D('3'), 'pct': D('12.5'),
                              'day': __import__('datetime').date(2026, 1, 1)},
                             Row({'name': 'فرعي', 'amount': D('1'), 'qty': D('2.25')}, bold=True, indent=1)],
                            company=ORG, period='يناير 2026', totals=['الإجمالي', D('1235.5'), D('5.25')],
                            sheets=[Sheet('ثانية', [('أ', 0), ('ب', 1, 'int')], [('x', 3)])])
        ws = wb.active
        self.assertTrue(ws.sheet_view.rightToLeft)
        self.assertEqual([ws['A1'].value, ws['A2'].value, ws['A3'].value], [ORG, 'تقرير تجربة', 'يناير 2026'])
        self.assertEqual(ws.freeze_panes, 'A6')                    # header on row 5 (a blank line before it)
        self.assertEqual(ws['A5'].value, 'الاسم')
        self.assertEqual(ws['A5'].font.name, 'Arial')
        self.assertEqual((ws['B6'].number_format, ws['C6'].number_format, ws['D6'].number_format,
                          ws['E6'].number_format), ('#,##0.00', '#,##0', '0.00"%"', 'yyyy-mm-dd'))
        self.assertEqual(ws['C7'].number_format, '#,##0.###')
        self.assertTrue(ws['A7'].font.bold)
        self.assertEqual(ws['A7'].alignment.indent, 1)
        self.assertEqual((ws['A8'].value, ws['B8'].value), ('الإجمالي', 1235.5))
        self.assertTrue(ws['B8'].font.bold)
        self.assertEqual(wb.sheetnames, ['تقرير تجربة', 'ثانية'])
        self.assertTrue(wb['ثانية'].sheet_view.rightToLeft)


class EveryExportTests(TestCase):
    """A file from each screen that exports one."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.w.settings.store_name = ORG
        cls.w.settings.save()
        make_invoice(cls.w, 'PURCHASE', lines=[(cls.w.product, 50, 4)], payment_type='CREDIT', partner=cls.w.supplier)
        make_invoice(cls.w, 'SALE', lines=[(cls.w.product, 3, 10)], payment_type='CREDIT', partner=cls.w.customer)
        from apps.tenant.invoicing.models import POSSession
        cls.session = POSSession.objects.create(branch=cls.w.branch, treasury=cls.w.treasury, user=cls.w.admin)

    def setUp(self):
        login(self.client, self.w.admin)

    def check(self, url, title):
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200, url)
        self.assertEqual(r['Content-Type'], 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', url)
        wb = openpyxl.load_workbook(io.BytesIO(r.content))
        figures = 0
        for ws in wb.worksheets:
            self.assertTrue(ws.sheet_view.rightToLeft, (url, ws.title))
            self.assertIsNotNone(ws.freeze_panes, (url, ws.title))
            header = int(ws.freeze_panes[1:]) - 1
            above = [row[0] for row in ws.iter_rows(max_row=header - 1, values_only=True) if row[0]]
            self.assertEqual(above[0], ORG, (url, ws.title))
            if ws is wb.worksheets[0]:                                     # later sheets carry their own title
                self.assertTrue(any(title in text for text in above[1:]), (url, ws.title, above))
            for row in ws.iter_rows(min_row=header + 1):
                for cell in row:
                    if numeric(cell.value):
                        figures += 1
                        self.assertNotEqual(cell.number_format, 'General', (url, ws.title, cell.coordinate))
        self.assertGreater(figures, 0, url)
        return r

    def test_every_export(self):
        exports = [
            (reverse('hr:attendance_report') + '?export=excel', 'تقرير الحضور والغياب والرواتب'),
            (reverse('invoicing:rep_shortage_report') + '?export=excel', 'فواتير عجز المناديب'),
            (reverse('invoicing:rep_aging') + '?export=xlsx', 'أعمار ديون المناديب'),
            (reverse('pricing:promotion_report') + '?export=xlsx', 'تقرير العروض'),
            (reverse('rentals:report_detailed_rentals_excel'), 'تقرير المعدات المؤجرة التفصيلي'),
            (screen_url(PRESETS['sales_by_product'].selection, export='excel') + '&preset=sales_by_product',
             PRESETS['sales_by_product'].title),
            (reverse('advanced_reports:statements') + '?kind=trial&export=excel', 'ميزان المراجعة'),
            (reverse('advanced_reports:statements') + '?kind=income&export=excel', 'قائمة الدخل'),
            (reverse('partners:partner_ledger_export_excel', args=[self.w.customer.pk]), 'كشف حساب مالي'),
            (reverse('partners:partner_ledger_export_excel', args=[self.w.customer.pk]) + '?show_items=1',
             'تفصيلي بالأصناف'),
            (reverse('core:report_shifts') + '?export=excel', 'يومية الكاشير'),
            (reverse('core:report_shift_detail_excel', args=[self.session.pk]), f'#{self.session.pk}'),
            (reverse('core:report_sales_detailed') + '?export=excel', ''),
        ]
        for url, title in exports:
            with self.subTest(url=url):
                self.check(url, title)
        assertInventoryMatchesLedger(self)

    def test_the_visits_export_with_no_rep(self):
        """No rep, no figures: still the unified look on each of its 3 sheets."""
        r = self.client.get(reverse('invoicing:rep_visits_report') + '?export=xlsx')
        wb = openpyxl.load_workbook(io.BytesIO(r.content))
        self.assertEqual(wb.sheetnames, ['الالتزام', 'ما اتزارش', 'أسباب مفيش بيع'])
        for ws in wb.worksheets:
            self.assertTrue(ws.sheet_view.rightToLeft)
            self.assertEqual(ws['A1'].value, ORG)
        self.assertEqual(read_table(r.content)[0][0], 'المندوب')
        assertInventoryMatchesLedger(self)

    def test_the_partner_statement_figures(self):
        rows = read_table(self.client.get(reverse('partners:partner_ledger_export_excel',
                                                  args=[self.w.customer.pk])).content)
        self.assertEqual(rows[0][-3:], ('مدين (لنا)', 'دائن (له)', 'الرصيد التراكمي'))
        totals = next(row for row in rows if row[1] == 'إجماليات الفترة والرصيد الختامي:')
        self.assertEqual(D(str(totals[-1])), D(str(rows[-3][-1])))        # the last running balance = the closing
        assertInventoryMatchesLedger(self)
