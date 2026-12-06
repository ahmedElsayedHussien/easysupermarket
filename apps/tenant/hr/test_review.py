"""مراجعة الموارد البشرية والمرتبات: ضريبة الدخل العالي، تاريخ قيد المسير، إلغاء الاعتماد والصرف، الضريبة التراكمية."""
import datetime
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.core.tests.factories import build_world, login, make_user
from apps.tenant.hr.models import Payroll, PayrollTaxSettings, _default_brackets, _default_high_income_bands
from apps.tenant.hr.payroll_tax import annual_tax


class HighIncomeTaxTests(TestCase):
    """1) Art. 8 (Law 7/2024): above 600,000 a year the lowest brackets are dropped by income band."""

    def tax(self, taxable):
        return annual_tax(D(taxable), _default_brackets(), D('600000'), _default_high_income_bands())

    def test_up_to_600k_the_brackets_are_unchanged(self):
        # 15000×10% + 15000×15% + 130000×20% + 200000×22.5% + 100000×25%
        self.assertEqual(self.tax('500000'), D('1500') + D('2250') + D('26000') + D('45000') + D('25000'))
        self.assertEqual(self.tax('600000'), annual_tax(D('600000'), _default_brackets()))

    def test_700k_loses_the_zero_bracket(self):
        # 55000×10% + 15000×15% + 130000×20% + 200000×22.5% + 300000×25% = 153,750 (149,750 before)
        self.assertEqual(self.tax('700000'), D('5500') + D('2250') + D('26000') + D('45000') + D('75000'))
        self.assertEqual(self.tax('700000') - annual_tax(D('700000'), _default_brackets()), D('4000'))

    def test_750k_loses_two_and_1_5m_pays_25_then_27_5(self):
        # 70000×15% + 130000×20% + 200000×22.5% + 350000×25%
        self.assertEqual(self.tax('750000'), D('10500') + D('26000') + D('45000') + D('87500'))
        # 1,200,000×25% + 300,000×27.5%
        self.assertEqual(self.tax('1500000'), D('300000') + D('82500'))

    def test_the_settings_apply_it_and_the_screen_keeps_it(self):
        from apps.tenant.hr.payroll_tax import settings_annual_tax
        s = PayrollTaxSettings.get()
        self.assertEqual(settings_annual_tax(D('1500000'), s), D('382500'))
        w = build_world()
        login(self.client, w.admin)
        r = self.client.get(reverse('hr:payroll_tax_settings'))
        self.assertContains(r, 'القانون 7 لسنة 2024')
        self.assertContains(r, 'راجعها مع محاسب الضرايب')
        self.client.post(reverse('hr:payroll_tax_settings'), {
            'personal_exemption': '20000', 'insurance_min_wage': '2300', 'insurance_max_wage': '14500',
            'br_upper[]': [str(b[0] or '') for b in _default_brackets()],
            'br_rate[]': [str(b[1]) for b in _default_brackets()],
            'high_income_threshold': '600000', 'hi_upper[]': ['700000', ''], 'hi_drop[]': ['1', '2']})
        s = PayrollTaxSettings.get()
        self.assertEqual(s.high_income_bands, [[700000.0, 1], [None, 2]])


class PayrollBase(TestCase):
    YEAR, MONTH = 2025, 2

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.worker = make_user('review_worker', role='CASHIER', branch=cls.w.branch)
        cls.worker.date_joined = timezone.make_aware(datetime.datetime(2020, 1, 1))
        cls.worker.save(update_fields=['date_joined'])
        emp = cls.worker.employee_profile
        emp.base_salary = D('10000')
        emp.shift_start_time, emp.shift_end_time = datetime.time(9, 0), datetime.time(17, 0)
        emp.save()
        cls.emp = emp

    def setUp(self):
        login(self.client, self.w.admin)

    def fill(self, year, month):
        import calendar
        last = calendar.monthrange(year, month)[1]
        self.client.post(reverse('hr:attendance_manage'), {
            'action': 'fill_period', 'date_from': f'{year}-{month:02d}-01', 'date_to': f'{year}-{month:02d}-{last}'})

    def process(self, year=None, month=None):
        year, month = year or self.YEAR, month or self.MONTH
        self.fill(year, month)
        self.client.post(reverse('hr:payroll_process'), {'month': month, 'year': year})
        return Payroll.objects.get(employee=self.emp, month=month, year=year)

    def confirm(self, p):
        r = self.client.post(reverse('hr:payroll_confirm', args=[p.id]), follow=True)
        p.refresh_from_db()
        return r


class PayrollEntryDateTests(PayrollBase):
    """2) the accrual entry is dated the payroll month's last day; a closed month refuses the approval."""

    def test_dated_on_the_last_day_of_the_month(self):
        p = self.process()
        self.confirm(p)
        self.assertEqual(p.journal_entry.date, datetime.date(2025, 2, 28))

    def test_a_closed_month_refuses_the_approval(self):
        from apps.tenant.core.tests.factories import system_settings
        p = self.process()
        system_settings(accounting_lock_date=datetime.date(2025, 2, 28))
        r = self.confirm(p)
        self.assertIsNone(p.journal_entry_id)
        self.assertFalse(p.is_paid)
        self.assertContains(r, 'افتح فترة الشهر ده')
