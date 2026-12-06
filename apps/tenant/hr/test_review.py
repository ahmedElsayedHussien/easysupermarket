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
