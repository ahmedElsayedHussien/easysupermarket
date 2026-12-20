"""Every report screen carries the company's name and logo (settings), and the period it was asked for."""
from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.models import SystemSetting
from apps.tenant.core.tests.factories import build_world, login, make_partner
from apps.tenant.core.urls import urlpatterns

OTHERS = ('advanced_reports:statements', 'advanced_reports:statements_ratios', 'hr:attendance_report',
          'invoicing:rep_shortage_report', 'invoicing:rep_visits_report', 'maintenance:commission_report',
          'maintenance:wip_report', 'partners:aging_report', 'pricing:promotion_report', 'rentals:rental_reports',
          'rentals:report_detailed_rentals', 'rentals:report_equipment_utilization', 'rentals:report_overdue_rentals')
# old addresses that only send the user on to the partners' statement
REDIRECTS = {'report_customer_balances', 'report_supplier_balances'}


class ReportCompanyHeaderTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.partner = make_partner('عميل العنوان')

    def setUp(self):
        SystemSetting.objects.filter(pk=1).update(store_name='شركة الاختبار', company_logo='logos/report-test.png')
        login(self.client, self.w.admin)

    def assertHeader(self, url, data=None):
        r = self.client.get(url, data or {})
        self.assertContains(r, 'class="company-header"', count=1, msg_prefix=url)
        self.assertContains(r, 'شركة الاختبار', msg_prefix=url)
        self.assertContains(r, 'logos/report-test.png', msg_prefix=url)
        return r

    def test_every_report_of_the_reports_page(self):
        """Read from the urls, so a report added later without the header fails here."""
        names = [p.name for p in urlpatterns if (p.name or '').startswith('report_') and '<' not in str(p.pattern)
                 and p.name not in REDIRECTS]
        self.assertGreater(len(names), 40)
        for name in names:
            with self.subTest(name):
                self.assertHeader(reverse(f'core:{name}'))

    def test_the_reports_of_the_other_parts(self):
        for name in OTHERS:
            with self.subTest(name):
                self.assertHeader(reverse(name))

    def test_the_advanced_reports(self):
        from apps.tenant.advanced_reports.engine.composite import COMPOSITES
        from apps.tenant.advanced_reports.engine.registry import DATASETS
        for name, keys in (('composite', COMPOSITES), ('source', DATASETS)):
            self.assertTrue(keys)
            for key in keys:
                with self.subTest(f'{name}/{key}'):
                    self.assertHeader(reverse(f'advanced_reports:{name}', args=[key]))

    def test_the_partner_statements(self):
        for name in ('partners:partner_ledger', 'partners:partner_invoices_statement'):
            with self.subTest(name):
                self.assertHeader(reverse(name, args=[self.partner.pk]))

    def test_the_period_is_under_the_name(self):
        for name, start, end in (('report_sales_product', 'start_date', 'end_date'),
                                 ('report_treasury', 'date_from', 'date_to'),
                                 ('report_trial_balance', 'start_date', 'end_date')):
            with self.subTest(name):
                r = self.assertHeader(reverse(f'core:{name}'), {start: '2026-01-01', end: '2026-01-31'})
                self.assertContains(r, 'من 2026-01-01 إلى 2026-01-31')
