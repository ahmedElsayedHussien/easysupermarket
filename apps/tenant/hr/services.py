from django.db import transaction
from django.utils import timezone
from apps.tenant.accounting.models import JournalEntry, JournalItem, Account
from apps.tenant.services.journal_service import _get_system_account, _next_reference
from apps.tenant.core.usernames import display_username

def payroll_entry_date(payroll):
    """The accrual entry belongs to the payroll's month: its last day (refused if that period is closed)."""
    import calendar
    import datetime
    from django.core.exceptions import ValidationError
    from apps.tenant.accounting.models import _lock_date
    day = datetime.date(payroll.year, payroll.month, calendar.monthrange(payroll.year, payroll.month)[1])
    lock = _lock_date()
    if lock and day <= lock:
        raise ValidationError(f'فترة شهر {payroll.month}/{payroll.year} مقفولة محاسبياً (لحد {lock}) — قيد المسير '
                              f'بيتأرخ بآخر يوم في الشهر ({day}). افتح فترة الشهر ده أو خلّي المحاسب يرحّله.')
    return day


@transaction.atomic
def post_payroll(payroll):
    """
    The accrual entry of a confirmed payroll, from its own figures (never backwards from the net):
      Dr 5210 / 5215  what the month earned: base + overtime + commission − deductions
      Dr 5212         the company's insurance share
      Dr 1135         the employee's insurance share and tax that the month did not cover — a debt on him, deducted
                      from his next payroll (loan_services.due_from_payroll), never a cost of the company
      Cr 2165 / 2166  insurance and tax owed · Cr 1135 loan instalments · Cr 2160 the net
    None when there is nothing to book.
    """
    from apps.tenant.hr.loan_services import due_from_payroll
    from apps.tenant.hr.models import Payroll

    # Lock the payroll row and re-check so concurrent confirms cannot post twice
    locked = Payroll.objects.select_for_update(of=('self',)).select_related('employee__user').get(pk=payroll.pk)
    if locked.journal_entry_id:
        payroll.journal_entry = locked.journal_entry
        return locked.journal_entry
    payroll_obj = payroll
    payroll = locked

    loans = payroll.loan_deduction or 0
    insurance = payroll.social_insurance or 0
    employer = payroll.employer_insurance or 0
    tax = payroll.income_tax or 0
    earned = payroll.earned
    due = payroll.uncovered
    if earned <= 0 and insurance + employer + tax <= 0:
        return None

    salaries_exp_acc = _get_system_account('5210')
    accrued_salaries_acc = _get_system_account('2160')

    month = f"{payroll.month}/{payroll.year}"
    commission = min(payroll.commission_pay or 0, earned)
    lines = []
    if earned > commission:
        lines.append((salaries_exp_acc, earned - commission, 0, f"مصروف راتب لشهر {month}"))
    if commission > 0:
        lines.append((_get_system_account('5215'), commission, 0, f"عمولة مبيعات {month}"))
    # Company share of social insurance: an extra cost, owed to the insurance authority
    if employer > 0:
        lines.append((_get_system_account('5212'), employer, 0, f"حصة المنشأة في التأمينات {month}"))
    if insurance + employer > 0:
        lines.append((_get_system_account('2165'), 0, insurance + employer,
                      f"تأمينات اجتماعية مستحقة (الموظف + المنشأة) {month}"))
    if tax > 0:
        lines.append((_get_system_account('2166'), 0, tax, f"ضريبة كسب العمل المستحقة {month}"))
    if due > 0:
        lines.append((_get_system_account('1135'), due, 0,
                      f"تأمينات وضريبة على {display_username(payroll.employee.user)} ما كفّاهاش راتب {month}"))
    # the employee's loan instalments deducted this month (1135)
    if loans > 0:
        lines.append((_get_system_account('1135'), 0, loans, f"أقساط سلف مخصومة من راتب {month}"))
    if payroll.net_salary > 0:
        lines.append((accrued_salaries_acc, 0, payroll.net_salary, f"استحقاق راتب لشهر {month}"))
    from apps.tenant.accounting.posting import post_entry
    entry_date = payroll_entry_date(payroll)
    entry = post_entry(date=entry_date, reference=_next_reference('PR-', entry_date),
                       description=f"استحقاق راتب {display_username(payroll.employee.user)} لشهر {month}",
                       lines=lines, source=payroll)

    payroll.journal_entry = entry
    payroll.employee_due = due
    payroll.save(update_fields=['journal_entry', 'employee_due'])
    payroll_obj.journal_entry = entry  # keep the caller's instance in sync
    payroll_obj.employee_due = due
    due_from_payroll(payroll, due, entry)

    return entry
