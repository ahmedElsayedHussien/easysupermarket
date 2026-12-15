"""
ضريبة كسب العمل والتأمينات الاجتماعية في المسير (hr.PayrollTaxSettings).

  insurable wage   employee.insurance_wage (or base salary), kept between the min / max
  employee share   insurable wage x employee rate        (deducted from the salary)
  employer share   insurable wage x employer rate        (a cost of the company: 5212)
  taxable (year)   cumulative: (taxable from the first month of the year — or of employment — to this month)
                   x 12 / months - personal exemption           (taxable = gross - employee share)
  tax (month)      tax on that yearly amount x months / 12 - the tax withheld in the earlier months of the year
                   (approved payrolls); below zero -> 0 (the excess comes off the next months, or is dropped:
                   settings.tax_overpaid_carry). A steady salary pays the same every month; a bonus month
                   leaves the year's total right.
  high income      above settings.high_income_threshold (600,000 — Art. 8, Law 7/2024) the lowest brackets
                   are dropped by income band (settings.high_income_bands): the next bracket's rate starts at 1
All Decimal, rounded to the piastre.
"""
from decimal import Decimal

from django.utils import timezone
from apps.tenant.core.money import money

CENT = Decimal('0.01')
ZERO = Decimal('0')


def dropped_brackets(taxable, threshold, bands):
    """How many of the lowest brackets a yearly ``taxable`` loses (0 up to the threshold)."""
    if threshold is None or not bands or taxable <= Decimal(str(threshold)):
        return 0
    for upper, dropped in bands:
        if upper in (None, '') or taxable <= Decimal(str(upper)):
            return int(dropped)
    return int(bands[-1][1])


def annual_tax(taxable, brackets, threshold=None, bands=None):
    """Progressive tax on a yearly amount: brackets = [[upper or None, rate %], ...]; above ``threshold`` the
    lowest brackets are dropped per ``bands`` [[band upper or None, dropped count], ...] (the open top bracket
    always stays)."""
    taxable = max(Decimal(taxable), ZERO)
    drop = min(dropped_brackets(taxable, threshold, bands), len(brackets) - 1)
    brackets = brackets[drop:]
    tax, lower = ZERO, ZERO
    for upper, rate in brackets:
        upper = None if upper in (None, '') else Decimal(str(upper))
        if taxable <= lower:
            break
        top = taxable if upper is None else min(taxable, upper)
        tax += (top - lower) * Decimal(str(rate)) / 100
        if upper is None:
            break
        lower = upper
    return tax


def settings_annual_tax(taxable, settings):
    return annual_tax(taxable, settings.brackets, getattr(settings, 'high_income_threshold', None),
                      getattr(settings, 'high_income_bands', None))


def start_month(employee, year):
    """The first month of ``year`` the employee worked (hire date, else when the user joined)."""
    profile = getattr(employee, 'hr_profile', None) if hasattr(employee, 'hr_profile') else None
    hired = getattr(profile, 'hire_date', None) if profile is not None else None
    if hired is None and getattr(employee, 'user', None) is not None and employee.user.date_joined:
        hired = timezone.localtime(employee.user.date_joined).date()
    if hired is None or hired.year < year:
        return 1
    return hired.month if hired.year == year else 13


def tax_history(employee, year, month):
    """The year so far before ``month``, from the approved payrolls: {'months', 'taxable', 'withheld'} — the months
    counted from the first approved payroll of the year (on or after the employee started); a month in between
    without one counts as nothing earned."""
    from django.db.models import F, Sum
    from .models import Payroll
    approved = Payroll.objects.filter(employee=employee, year=year, month__gte=start_month(employee, year),
                                      month__lt=month, journal_entry__isnull=False)
    # the window opens at the first approved payroll of the year (a month before the system ran is not a zero)
    first = approved.order_by('month').values_list('month', flat=True).first() or month
    agg = approved.aggregate(
        # = what the month earned − the employee's insurance share (employee_due: the part the month did not cover)
        taxable=Sum(F('net_salary') + F('loan_deduction') + F('income_tax') - F('employee_due')),
        withheld=Sum('income_tax'))
    return {'months': month - first, 'taxable': agg['taxable'] or ZERO, 'withheld': agg['withheld'] or ZERO}


def cumulative_due(taxable, months, settings):
    """The tax due on ``taxable`` earned over ``months`` months of the year."""
    if months <= 0:
        return ZERO
    yearly = taxable * 12 / months - settings.personal_exemption
    return money(settings_annual_tax(yearly, settings) * months / 12)


def compute(employee, gross, settings, history=None):
    """{'social_insurance', 'employer_insurance', 'income_tax'} for a month's gross salary; ``history`` =
    tax_history(...) of the earlier months of the year (None: this month alone, as if repeated all year)."""
    out = {'social_insurance': ZERO, 'employer_insurance': ZERO, 'income_tax': ZERO}
    if settings.insurance_enabled and employee.is_insured:
        wage = employee.insurance_wage if employee.insurance_wage else employee.base_salary
        wage = min(max(Decimal(wage or 0), settings.insurance_min_wage), settings.insurance_max_wage)
        out['social_insurance'] = money(wage * settings.employee_insurance_rate / 100)
        out['employer_insurance'] = money(wage * settings.employer_insurance_rate / 100)
    if settings.tax_enabled and not employee.tax_exempt and gross > 0:
        h = history or {'months': 0, 'taxable': ZERO, 'withheld': ZERO}
        months = h['months'] + 1
        due = cumulative_due(h['taxable'] + gross - out['social_insurance'], months, settings)
        before = h['withheld']
        if not getattr(settings, 'tax_overpaid_carry', True):      # an excess withheld earlier is dropped
            before = min(before, cumulative_due(h['taxable'], h['months'], settings))   # owed only what was due
        out['income_tax'] = max(due - before, ZERO)
    return out
