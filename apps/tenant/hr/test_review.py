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


class FundedPayrollBase(PayrollBase):
    def setUp(self):
        super().setUp()
        from apps.tenant.accounting.models import JournalEntry, JournalItem
        from apps.tenant.core.tests.factories import account
        e = JournalEntry.objects.create(date=datetime.date(2025, 1, 1), reference='CAP-REV', description='رأس مال')
        JournalItem.objects.create(entry=e, account=self.w.treasury.ensure_account(), debit=D('50000'), credit=0)
        JournalItem.objects.create(entry=e, account=account('3100'), debit=0, credit=D('50000'))
        e.post()

    def balances(self):
        from django.db.models import Sum
        from apps.tenant.accounting.models import JournalItem
        from apps.tenant.core.tests.factories import account
        out = {}
        for code in ('5210', '2160', '1135', '2165', '2166'):
            agg = JournalItem.objects.filter(account=account(code), entry__status='POSTED').aggregate(
                d=Sum('debit'), c=Sum('credit'))
            out[code] = (agg['d'] or D('0')) - (agg['c'] or D('0'))
        out['box'] = self.w.treasury.ensure_account().current_balance
        return out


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


class PayrollRevertTests(FundedPayrollBase):
    """3) «إلغاء اعتماد المسير» and «إلغاء صرف المسير»: reversed, balances back, the loan active again."""

    def loan(self):
        from apps.tenant.hr.loan_services import create_cash_loan
        return create_cash_loan(self.emp, D('1000'), 1, self.YEAR, self.MONTH, self.w.treasury, user=self.w.admin)

    def test_revert_brings_the_balances_and_the_loan_back(self):
        from apps.tenant.hr.models import EmployeeLoan
        from apps.tenant.hr.payroll_payments import revert_payroll
        loan = self.loan()
        before = self.balances()
        p = self.process()
        self.confirm(p)
        self.assertEqual(EmployeeLoan.objects.get(pk=loan.pk).status, EmployeeLoan.SETTLED)
        clerk = make_user(role='ACCOUNTANT', branch=self.w.branch)
        from django.core.exceptions import ValidationError
        with self.assertRaisesMessage(ValidationError, 'صلاحية'):
            revert_payroll(p, clerk, 'غلط')
        with self.assertRaisesMessage(ValidationError, 'سبب الإلغاء'):
            revert_payroll(p, self.w.admin, ' ')
        r = self.client.post(reverse('hr:payroll_revert', args=[p.id]), {'reason': 'إضافي غلط'}, follow=True)
        self.assertContains(r, 'رجع مسودة')
        p.refresh_from_db()
        self.assertEqual((p.is_paid, p.journal_entry_id), (False, None))
        self.assertEqual(self.balances(), before)
        self.assertEqual(EmployeeLoan.objects.get(pk=loan.pk).status, EmployeeLoan.ACTIVE)
        p = self.process()                                              # a draft: recomputed and approved again
        self.confirm(p)
        self.assertIsNotNone(p.journal_entry_id)

    def test_a_paid_payroll_needs_the_payment_cancelled_first(self):
        from django.core.exceptions import ValidationError
        from apps.tenant.hr.models import PayrollPayment
        from apps.tenant.hr.payroll_payments import revert_payroll
        before = self.balances()
        p = self.process()
        self.confirm(p)
        self.client.post(reverse('hr:payroll_pay'), {'kind': 'salaries', 'month': self.MONTH, 'year': self.YEAR,
                                                     'source': f't:{self.w.treasury.id}'})
        pm = PayrollPayment.objects.get(kind=PayrollPayment.SALARIES)
        with self.assertRaisesMessage(ValidationError, 'الغي الصرف الأول'):
            revert_payroll(p, self.w.admin, 'غلط')
        self.client.post(reverse('hr:payroll_payment_revert', args=[pm.id]), {'reason': 'اتصرف بالغلط'})
        pm.refresh_from_db()
        self.assertIsNotNone(pm.cancelled_at)
        r = self.client.get(reverse('hr:payroll_list'), {'month': self.MONTH, 'year': self.YEAR})
        self.assertEqual(r.context['unpaid']['n'], 1)                   # payable again
        revert_payroll(p, self.w.admin, 'غلط')
        self.assertEqual(self.balances(), before)

    def test_the_permission_is_in_the_catalog_for_the_manager_only(self):
        from apps.tenant.core.permission_catalog import ALL_PERMS, ROLE_DEFAULTS
        self.assertIn('hr.revert_payroll', ALL_PERMS)
        self.assertIn('hr.revert_payroll', ROLE_DEFAULTS['MANAGER'])
        self.assertNotIn('hr.revert_payroll', ROLE_DEFAULTS.get('ACCOUNTANT', []))


class CumulativeTaxTests(PayrollBase):
    """4) the month's tax is cumulative over the year: a steady salary unchanged, a bonus month leaves the year right."""

    def setUp(self):
        super().setUp()
        s = PayrollTaxSettings.get()
        s.tax_enabled = s.insurance_enabled = True
        s.save()

    def run_year(self, bonus_month=None, months=range(1, 13)):
        from apps.tenant.core.models import Employee
        out = []
        for m in months:
            Employee.objects.filter(pk=self.emp.pk).update(
                base_salary=D('30000') if m == bonus_month else D('10000'), insurance_wage=D('10000'))
            p = self.process(2025, m)
            self.confirm(p)
            out.append(p.income_tax)
        return out

    def test_a_steady_salary_pays_the_same_tax_every_month(self):
        taxes = self.run_year(months=range(1, 5))
        self.assertEqual(taxes, [D('592.50')] * 4)                     # the single-month figure (test_tax_settings)

    def test_a_bonus_month_leaves_the_years_total_right(self):
        from apps.tenant.hr.payroll_tax import settings_annual_tax
        taxes = self.run_year(bonus_month=6)
        # the year: 11 × 10000 + 30000 gross, insurance 12 × 1100 → (140000 − 13200) − 20000 = 106,800
        self.assertEqual(sum(taxes), settings_annual_tax(D('106800'), PayrollTaxSettings.get()))   # 11,110
        self.assertEqual(sum(taxes), D('11110'))
        from apps.tenant.hr.payroll_tax import compute
        self.emp.refresh_from_db()
        alone = compute(self.emp, D('30000'), PayrollTaxSettings.get())['income_tax']   # as if 30000 all year
        self.assertLess(taxes[5], alone)

    def test_a_month_before_the_first_payroll_is_not_counted_as_zero(self):
        taxes = self.run_year(months=[3, 4])                            # the system started in March
        self.assertEqual(taxes, [D('592.50'), D('592.50')])

    def test_a_mid_year_starter_counts_from_his_first_month(self):
        from apps.tenant.hr.models import EmployeeProfile
        EmployeeProfile.objects.update_or_create(employee=self.emp, defaults={'hire_date': datetime.date(2025, 7, 1)})
        taxes = self.run_year(months=[7, 8])
        self.assertEqual(taxes, [D('592.50'), D('592.50')])            # not spread over January–July

    def test_an_excess_withheld_comes_off_the_next_month_or_is_dropped(self):
        from apps.tenant.hr.payroll_tax import compute
        s = PayrollTaxSettings.get()
        history = {'months': 1, 'taxable': D('8900'), 'withheld': D('1000')}    # 592.50 was due: 407.50 too much
        self.assertEqual(compute(self.emp, D('10000'), s, history)['income_tax'], D('185.00'))   # 1185 − 1000
        s.tax_overpaid_carry = False
        self.assertEqual(compute(self.emp, D('10000'), s, history)['income_tax'], D('592.50'))   # 1185 − 592.50
        history['withheld'] = D('2000')                                          # more than this month's due
        s.tax_overpaid_carry = True
        self.assertEqual(compute(self.emp, D('10000'), s, history)['income_tax'], D('0'))


class DeductionsBeyondTheSalaryTests(FundedPayrollBase):
    """The employee's insurance share and tax his month did not cover: a debt on him (1135) deducted from the next
    month — never a cost of the company."""
    SHARE, EMPLOYER = D('1100'), D('1875')                              # 10000 x 11% / 18.75%

    def setUp(self):
        super().setUp()
        from apps.tenant.hr.models import PayrollTaxSettings
        s = PayrollTaxSettings.get()
        s.insurance_enabled = True
        s.save()
        from apps.tenant.core.tests.factories import system_settings
        system_settings(payroll_day_basis='WORKING_DAYS')                # absent all month = the whole salary

    def absent_month(self, month=None):
        """no attendance at all: the whole month is deducted."""
        month = month or self.MONTH
        self.client.post(reverse('hr:payroll_process'), {'month': month, 'year': self.YEAR})
        return Payroll.objects.get(employee=self.emp, month=month, year=self.YEAR)

    def moved(self, before):
        return {k: v - before[k] for k, v in self.balances().items()}

    def test_absent_all_month_then_deducted_from_the_next(self):
        from apps.tenant.core.tests.factories import account
        from apps.tenant.hr.models import EmployeeLoan
        p = self.absent_month()
        self.assertEqual((p.absent_days, p.deductions), (p.working_days, D('10000')))
        before = self.balances()
        self.confirm(p)
        moved = self.moved(before)
        self.assertEqual((moved['5210'], moved['1135'], moved['2165'], moved['2160']),
                         (D('0'), self.SHARE, -(self.SHARE + self.EMPLOYER), D('0')))
        self.assertTrue(p.journal_entry.items.filter(account=account('5212'), debit=self.EMPLOYER).exists())
        self.assertEqual(p.employee_due, self.SHARE)
        loan = EmployeeLoan.objects.get(source=EmployeeLoan.PAYROLL)
        self.assertEqual((loan.amount, loan.start_year, loan.start_month), (self.SHARE, self.YEAR, self.MONTH + 1))
        self.assertContains(self.client.get(reverse('hr:loan_list')), loan.reason)
        self.assertContains(self.client.get(reverse('hr:payroll_list'), {'month': self.MONTH, 'year': self.YEAR}),
                            'تأمينات وضريبة ما كفّاهاش الراتب')
        march = self.process(month=self.MONTH + 1)
        self.assertEqual((march.loan_deduction, march.net_salary), (self.SHARE, D('10000') - 2 * self.SHARE))
        self.confirm(march)
        self.assertEqual(self.moved(before)['1135'], D('0'))
        loan.refresh_from_db()
        self.assertEqual(loan.status, EmployeeLoan.SETTLED)

    def test_a_month_that_covers_a_part(self):
        p = self.absent_month()
        Payroll.objects.filter(pk=p.pk).update(deductions=D('9700'), net_salary=D('0'))
        p.refresh_from_db()
        before = self.balances()
        self.confirm(p)
        moved = self.moved(before)
        self.assertEqual((moved['5210'], moved['1135'], moved['2160']), (D('300'), D('800'), D('0')))

    def test_revert_takes_the_debt_back(self):
        from django.core.exceptions import ValidationError
        from apps.tenant.hr.models import EmployeeLoan
        from apps.tenant.hr.payroll_payments import revert_payroll
        p = self.absent_month()
        before = self.balances()
        self.confirm(p)
        march = self.process(month=self.MONTH + 1)                       # a draft that deducted it
        self.confirm(march)
        with self.assertRaisesMessage(ValidationError, f'مسير {self.MONTH + 1}/{self.YEAR}'):
            revert_payroll(p, self.w.admin, 'غلط')
        revert_payroll(march, self.w.admin, 'غلط')
        revert_payroll(p, self.w.admin, 'غلط')
        self.assertEqual(self.balances(), before)
        march.refresh_from_db()
        self.assertEqual((march.loan_deduction, march.net_salary), (D('0'), D('10000') - self.SHARE))
        self.assertEqual(EmployeeLoan.objects.get(source=EmployeeLoan.PAYROLL).status, EmployeeLoan.CANCELLED)
