"""«رصيد المندوب تحت الحساب»: money the company owes a rep — a shortage he paid in cash and that was corrected
afterwards (rep_shortage._lower_debt). Each rep has his own account under 2168 «أرصدة المناديب تحت الحساب»
(a manual journal entry on it is refused: accounting.controlled). It is taken off the first hand-over after it
(post_handover: he keeps that much of his box), or paid to him in cash by a payment voucher (pay_out, close_rep_day,
never more than his balance). Never a voucher by itself."""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum

from apps.tenant.core.money import money

ZERO = Decimal('0')
CODE = '2168'
KIND = 'REP_CREDIT'


def account_of(rep, create=True):
    """The rep's own account under 2168 (made the first time, when ``create``)."""
    from apps.tenant.accounting.models import Account
    code = f'{CODE}-{rep.pk}'
    acc = Account.objects.filter(code=code).first()
    if acc is None and create:
        from apps.tenant.core.management.commands.setup_chart_of_accounts import ensure_system_account
        from .van_services import rep_name
        parent = ensure_system_account(CODE, 'رصيد مندوب تحت الحساب')
        acc = Account.objects.create(code=code, name=f'تحت الحساب — {rep_name(rep)}'[:200],
                                     account_type=parent.account_type, parent=parent, allow_reconcile=True)
    return acc


def balance(rep):
    """What the company owes the rep (posted entries only)."""
    from apps.tenant.accounting.models import JournalEntry, JournalItem
    acc = account_of(rep, create=False)
    if acc is None:
        return ZERO
    s = JournalItem.objects.filter(account=acc, entry__status=JournalEntry.POSTED).aggregate(d=Sum('debit'),
                                                                                             c=Sum('credit'))
    return money((s['c'] or ZERO) - (s['d'] or ZERO))


def credit_lines(rep, amount, label):
    """The lines that put ``amount`` on his account against his box (Dr box / Cr his account)."""
    return [(rep.treasury.ensure_account(), amount, ZERO, label), (account_of(rep), ZERO, amount, label)]


def take_off(rep, amount, label, user, reference):
    """``amount`` of his credit taken off what his box owes (Dr his account / Cr his box) — one entry."""
    from apps.tenant.accounting.posting import post_entry
    from django.utils import timezone
    post_entry(date=timezone.localdate(), reference=reference, description=label, lines=[
        (account_of(rep), amount, ZERO, label), (rep.treasury.ensure_account(), ZERO, amount, label)],
        user=user, source=rep, kind=KIND, branch=rep.employee.branch_id)


def pay_out(rep, amount, treasury, user, idempotency_key=None):
    """«صرف رصيده كاش»: a payment voucher from ``treasury`` on his account, at most his balance. Returns the voucher."""
    from apps.tenant.accounting.models import Voucher
    from .models import SalesRep
    from .van_services import _dec, rep_name
    amount = money(_dec(amount, 'المبلغ'))
    if treasury is None:
        raise ValidationError('اختار الخزنة اللي هيتصرف منها.')
    with transaction.atomic():
        SalesRep.objects.select_for_update().filter(pk=rep.pk).first()          # one pay-out at a time
        left = balance(rep)
        if amount > left:
            raise ValidationError(f'رصيد المندوب تحت الحساب {left:.2f} بس.')
        v = Voucher.objects.create(
            voucher_type=Voucher.PAYMENT, amount=amount, account=account_of(rep), treasury=treasury,
            branch_id=treasury.branch_id, payment_method=Voucher.CASH, created_by=user,
            idempotency_key=idempotency_key,
            description=f'صرف رصيد المندوب {rep_name(rep)} تحت الحساب')
        v.confirm_voucher()
    return v
