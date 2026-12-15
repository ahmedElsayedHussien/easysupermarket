"""
صرف المرتبات وسداد المستحقات الحكومية عن شهر (بعد اعتماد المسير).

  salaries     Dr 2160 الرواتب والأجور المستحقة / Cr treasury or bank     (net of approved payrolls)
  government   Dr 2165 التأمينات المستحقة + Dr 2166 ضريبة كسب العمل / Cr treasury or bank
A payroll is paid once; the government dues of a month are remitted once per payroll.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .models import Payroll, PayrollPayment

ZERO = Decimal('0')


def parse_source(value, user):
    """'t:<id>' -> treasury, 'b:<id>' -> bank account (the user's scope only)."""
    from apps.tenant.accounting.forms import scoped_treasuries
    from apps.tenant.accounting.money_access import assert_can_pay_from, scoped_banks
    kind, _, pk = (value or '').partition(':')
    if kind == 't' and pk.isdigit():
        t = scoped_treasuries(user).filter(pk=int(pk)).first()
        if t:
            return t, None
    if kind == 'b' and pk.isdigit():
        b = scoped_banks(user).filter(pk=int(pk)).first()
        if b:
            assert_can_pay_from(user, b)
            return None, b
    raise ValidationError('اختار الخزينة أو الحساب البنكي اللي هيتصرف منه.')


def _source_account(treasury, bank, amount):
    from apps.tenant.invoicing.shift_services import open_session_on_treasury, treasury_book_balance
    if treasury is not None and bank is not None:
        raise ValidationError('اختار خزينة أو بنك — مش الاتنين.')
    if treasury is None and bank is None:
        raise ValidationError('اختار الخزينة أو البنك.')
    if treasury is not None:
        if open_session_on_treasury(treasury) is not None:
            raise ValidationError(f'الخزينة "{treasury}" عليها وردية مفتوحة — اصرف من خزينة تانية أو بعد التقفيل.')
        if treasury_book_balance(treasury) < amount:
            raise ValidationError(f'رصيد الخزينة "{treasury}" مش مكفي ({amount}).')
        return treasury.ensure_account()
    acc = bank.ensure_account()
    if acc is None:
        raise ValidationError('الحساب البنكي مش مربوط بحساب في الشجرة.')
    return acc


def _post(payment, label, lines, user):
    from apps.tenant.invoicing.shift_services import _post as post_entry
    return post_entry(f'PAY-{payment.kind[:3]}-{payment.pk}', label, lines, user, payment)


def approved(payrolls):
    """Payrolls whose accrual entry is posted (اعتماد)."""
    return payrolls.filter(is_paid=True, journal_entry__isnull=False)


def scope_payments(payments, user):
    """The salary payments this user may see and undo: admins every one; a branch user the ones that paid his branch's
    employees only (undoing one gives back the salaries of everybody in it)."""
    from apps.tenant.core.access import filter_by_user_branch, is_tenant_admin
    if is_tenant_admin(user):
        return payments
    own = filter_by_user_branch(Payroll.objects.all(), user, 'employee__branch')
    others = Payroll.objects.exclude(pk__in=own.values('pk'))
    return payments.filter(payrolls__in=own).exclude(payrolls__in=others).distinct()


def _paid(kind):
    """A live (not cancelled) payment of ``kind`` covers the payroll."""
    from django.db.models import Exists, OuterRef
    return Exists(PayrollPayment.objects.filter(kind=kind, cancelled_at__isnull=True, payrolls=OuterRef('pk')))


def unpaid_salaries(payrolls):
    return approved(payrolls).filter(~_paid(PayrollPayment.SALARIES)).filter(net_salary__gt=0)


def government_due(payrolls):
    """(payrolls not remitted yet, insurance total, tax total) — one aggregate."""
    due = approved(payrolls).filter(~_paid(PayrollPayment.GOVERNMENT))
    agg = due.aggregate(ins=Sum('social_insurance'), er=Sum('employer_insurance'), tax=Sum('income_tax'))
    return due, (agg['ins'] or ZERO) + (agg['er'] or ZERO), agg['tax'] or ZERO


def pay_salaries(payrolls, year, month, treasury, bank, user=None, date=None):
    from apps.tenant.services.journal_service import _get_system_account
    with transaction.atomic():
        rows = list(unpaid_salaries(payrolls.filter(year=year, month=month)).select_for_update(of=('self',)))
        if not rows:
            raise ValidationError('مفيش مرتبات معتمدة مستنية صرف في الشهر ده.')
        amount = sum((p.net_salary for p in rows), ZERO)
        acc = _source_account(treasury, bank, amount)
        payment = PayrollPayment.objects.create(kind=PayrollPayment.SALARIES, year=year, month=month, amount=amount,
                                                treasury=treasury, bank_account=bank, created_by=user,
                                                date=date or timezone.localdate())
        payment.payrolls.set(rows)
        label = f'صرف مرتبات {month}/{year} ({len(rows)} موظف)'
        payment.journal_entry = _post(payment, label, [
            (_get_system_account('2160'), amount, ZERO, label), (acc, ZERO, amount, label)], user)
        payment.save(update_fields=['journal_entry'])
    return payment


def pay_government(payrolls, year, month, treasury, bank, user=None, date=None):
    from apps.tenant.services.journal_service import _get_system_account
    with transaction.atomic():
        due, insurance, tax = government_due(payrolls.filter(year=year, month=month))
        rows = list(due.select_for_update(of=('self',)))
        amount = insurance + tax
        if amount <= 0:
            raise ValidationError('مفيش تأمينات أو ضرايب مستحقة السداد عن الشهر ده.')
        acc = _source_account(treasury, bank, amount)
        payment = PayrollPayment.objects.create(kind=PayrollPayment.GOVERNMENT, year=year, month=month, amount=amount,
                                                insurance_amount=insurance, tax_amount=tax, treasury=treasury,
                                                bank_account=bank, created_by=user, date=date or timezone.localdate())
        payment.payrolls.set(rows)
        label = f'سداد تأمينات وضرائب مرتبات {month}/{year}'
        lines = []
        if insurance > 0:
            lines.append((_get_system_account('2165'), insurance, ZERO, f'{label} - تأمينات اجتماعية'))
        if tax > 0:
            lines.append((_get_system_account('2166'), tax, ZERO, f'{label} - ضريبة كسب العمل'))
        lines.append((acc, ZERO, amount, label))
        payment.journal_entry = _post(payment, label, lines, user)
        payment.save(update_fields=['journal_entry'])
    return payment


REVERT_PERM = 'hr.revert_payroll'


def _check_revert(user, reason):
    reason = (reason or '').strip()
    if user is None or not user.has_perm(REVERT_PERM):
        raise ValidationError('الإلغاء محتاج صلاحية «إلغاء اعتماد مسير / إلغاء صرف مسير».')
    if not reason:
        raise ValidationError('اكتب سبب الإلغاء.')
    return reason


def _reverse(entry, reason, user):
    """The reversal on the original's date while that period is open (the month is cleaned), else today."""
    from apps.tenant.accounting.models import _lock_date
    from apps.tenant.services.journal_service import reverse_journal_entry
    lock = _lock_date()
    date = entry.date if not (lock and entry.date <= lock) else None
    return reverse_journal_entry(entry, reason=reason, user=user, date=date)


def revert_payroll(payroll, user, reason):
    """«إلغاء اعتماد المسير» (hr.revert_payroll): the accrual entry is reversed, the loans this payroll closed are
    active again, and the payroll is a draft to fix / recompute. Not once paid (salaries or government dues)."""
    from apps.tenant.core.audit import _write
    from .models import EmployeeLoan, Payroll
    reason = _check_revert(user, reason)
    with transaction.atomic():
        p = Payroll.objects.select_for_update(of=('self',)).get(pk=payroll.pk)
        if not p.journal_entry_id:
            raise ValidationError('المسير مش معتمد.')
        if PayrollPayment.objects.filter(payrolls=p, cancelled_at__isnull=True).exists():
            raise ValidationError('المسير اتصرف (أو اتسددت تأميناته وضرايبه) — الغي الصرف الأول.')
        entry = p.journal_entry
        _reverse(entry, f'إلغاء اعتماد مسير {p.month}/{p.year}: {reason}', user)
        from .loan_services import drop_due_of_payroll
        drop_due_of_payroll(p)
        loan_ids = list(p.loan_deductions.values_list('loan_id', flat=True))
        EmployeeLoan.objects.filter(id__in=loan_ids, status=EmployeeLoan.SETTLED).update(status=EmployeeLoan.ACTIVE)
        Payroll.objects.filter(pk=p.pk).update(is_paid=False, paid_at=None, journal_entry=None)
        _write('UPDATE', p, changes={'إلغاء اعتماد المسير': [entry.reference, reason]}, user=user)
    payroll.refresh_from_db()
    return payroll


def revert_payment(payment, user, reason):
    """«إلغاء صرف المسير» (hr.revert_payroll): the payment's entry is reversed (the money is back in the treasury /
    bank) and its payrolls are unpaid again; the payment stays, marked cancelled."""
    from apps.tenant.core.audit import _write
    reason = _check_revert(user, reason)
    with transaction.atomic():
        pm = PayrollPayment.objects.select_for_update(of=('self',)).get(pk=payment.pk)
        if pm.cancelled_at:
            raise ValidationError('الصرف ده ملغي بالفعل.')
        if pm.journal_entry_id:
            _reverse(pm.journal_entry, f'إلغاء {pm.get_kind_display()} {pm.month}/{pm.year}: {reason}', user)
        pm.cancelled_at, pm.cancelled_by, pm.cancel_reason = timezone.now(), user, reason[:255]
        pm.save(update_fields=['cancelled_at', 'cancelled_by', 'cancel_reason'])
        _write('UPDATE', pm, changes={'إلغاء الصرف': [str(pm.amount), reason]}, user=user)
    return pm
