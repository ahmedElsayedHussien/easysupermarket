"""Whose money box is it: the ONE rule of the treasuries, bank accounts and e-wallets a user may use.

* A branch user uses a treasury of his branch, and a bank / e-wallet of his branch or of no branch (the company's).
* The company's bank / e-wallet takes money IN from anyone (a cheque collected, a deposit, a transfer to it); money
  goes OUT of it by the admin only: assert_can_pay_from().

The lists of the forms are filtered with scoped_* (in) and payable_* (out); the forms and the services call the
asserts; and JournalEntry.post() calls check_entry(), so no screen or service can book past the rule."""
from django.core.exceptions import ValidationError

from .models import Account, BankAccount, EWallet, Treasury

PAY_FROM_BANK_MESSAGE = 'الصرف من بنك الشركة للأدمن'
PAY_FROM_WALLET_MESSAGE = 'الصرف من محفظة الشركة للأدمن'
OTHER_BRANCH_MESSAGE = '«{box}» مش من فرعك — اختار خزنة أو بنك أو محفظة من فرعك.'

# money out of the company's box that is not spending: a payment service sold to a customer from its wallet balance,
# and the correction of a sale's recorded payment method (the money never was there)
NOT_SPENDING = ('ESERVICE', 'SHIFT')


def _free(user):
    """Nobody asking (a job, a command) or an admin: no limit."""
    from apps.tenant.core.access import is_tenant_admin
    return user is None or not getattr(user, 'pk', None) or is_tenant_admin(user)


def _own_or_shared(qs, user):
    from apps.tenant.core.access import own_or_shared
    return qs if _free(user) else own_or_shared(qs, user)


def _own(qs, user):
    from apps.tenant.core.access import filter_by_user_branch
    return qs if _free(user) else filter_by_user_branch(qs, user)


def scoped_banks(user):
    """The banks he may put money in: his branch's and the company's."""
    return _own_or_shared(BankAccount.objects.all(), user)


def scoped_wallets(user):
    return _own_or_shared(EWallet.objects.all(), user)


def payable_banks(user):
    """The banks he may pay from: his branch's (the company's are the admin's)."""
    return _own(BankAccount.objects.all(), user)


def payable_wallets(user):
    return _own(EWallet.objects.all(), user)


def _boxes(account):
    """The boxes behind ``account``: a box itself, or a ledger account (or its id)."""
    if account is None:
        return []
    if isinstance(account, (Treasury, BankAccount, EWallet)):
        return [account]
    pk = account.pk if isinstance(account, Account) else account
    return [box for model in (Treasury, BankAccount, EWallet) for box in model.objects.filter(account_id=pk)]


def _check_use(user, box):
    from apps.tenant.core.access import get_employee
    employee = get_employee(user)
    branch_id = employee.branch_id if employee is not None else None
    shared = box.branch_id is None and not isinstance(box, Treasury)
    if branch_id is None or not (shared or box.branch_id == branch_id):
        raise ValidationError(OTHER_BRANCH_MESSAGE.format(box=box.name))


def assert_can_use_box(user, account):
    """Money INTO ``account`` (a box or its ledger account): his branch's, or the company's bank / e-wallet."""
    if _free(user):
        return
    for box in _boxes(account):
        _check_use(user, box)


def assert_can_pay_from(user, account):
    """Money OUT of ``account`` (a box or its ledger account): his branch's only — out of the company's bank or
    e-wallet is the admin's."""
    if _free(user):
        return
    for box in _boxes(account):
        _check_use(user, box)
        if box.branch_id is None:
            raise ValidationError(PAY_FROM_WALLET_MESSAGE if isinstance(box, EWallet) else PAY_FROM_BANK_MESSAGE)


def check_entry(entry, user=None):
    """Called by JournalEntry.post(): the rule on every money box the entry moves, by its net. ``user``: who posts it,
    else the user of the current request. A reversal gives back a movement already posted: never stopped here."""
    from django.db.models import Sum
    from apps.tenant.core.audit import _current_user
    if user is None or not getattr(user, 'pk', None):
        user = _current_user()
    if entry.reversal_of_id or _free(user):
        return
    net = {r['account_id']: (r['d'] or 0) - (r['c'] or 0)
           for r in entry.items.order_by().values('account_id').annotate(d=Sum('debit'), c=Sum('credit'))}
    for model in (Treasury, BankAccount, EWallet):
        for box in model.objects.filter(account_id__in=net):
            moved = net[box.account_id]
            if moved < 0 and entry.source_type not in NOT_SPENDING:
                assert_can_pay_from(user, box)
            elif moved:
                assert_can_use_box(user, box)


def limit_money_fields(form, user, pays=(), receives=()):
    """The bank / e-wallet / treasury fields of ``form`` for ``user``. ``receives``: money goes in; ``pays``: money goes
    out — the company's boxes are left out of the list, and a request that names one gets the reason (the form's
    clean() calls assert_can_pay_from)."""
    from .forms import document_treasuries
    for name in (*pays, *receives):
        field = form.fields.get(name)
        if field is None:
            continue
        model = field.queryset.model
        if model is Treasury:
            field.queryset = document_treasuries(user)
            continue
        field.queryset = scoped_banks(user) if model is BankAccount else scoped_wallets(user)
        if name in pays and not _free(user):
            allowed = set((payable_banks(user) if model is BankAccount else payable_wallets(user))
                          .values_list('pk', flat=True))
            field.widget.choices = [c for c in field.widget.choices
                                    if not c[0] or getattr(c[0], 'value', c[0]) in allowed]


def check_pays(form, user, *names):
    """In a form's clean(): assert_can_pay_from() on the boxes chosen in ``names``, the reason on the field."""
    for name in names:
        try:
            assert_can_pay_from(user, form.cleaned_data.get(name))
        except ValidationError as e:
            form.add_error(name, e)
