"""
Partner balances FROM THE LEDGER — the single source of truth.

Every partner has its own sub-accounts (customer: receivable_account 1130-x, supplier: payable_account
2110-x) and every document that touches a partner posts there: credit invoices / their returns, the
credit leg of split invoices, receipt / payment vouchers, cheques, credit e-service recharges, the
opening balance. A manual journal entry on those accounts (bad-debt write-off, allowed discount,
customer↔supplier offset…) therefore counts too, and the partner's balance always equals the trial
balance.

    customer balance = Σ debit − Σ credit on receivable_account   (+ = the customer owes us)
    supplier balance = Σ credit − Σ debit on payable_account      (+ = we owe the supplier)

Only POSTED entries count. ``ledger_balance_map`` does any number of partners in one query.
"""
from decimal import Decimal

from django.db.models import Sum

ZERO = Decimal('0')


def _accounts(partner):
    """(customer account id, supplier account id) of a partner (None when it has none)."""
    cust = partner.receivable_account_id
    supp = partner.payable_account_id
    if cust is None and partner.is_customer and partner.account_id and partner.account_id != supp:
        cust = partner.account_id
    if supp is None and partner.is_supplier and partner.account_id and partner.account_id != cust:
        supp = partner.account_id
    return cust, supp


def with_net_balance(qs, as_of=None, branch_ids=None):
    """A Partner queryset with ``net_ledger``: Σ debit − Σ credit on his accounts (the same as _accounts) — what his
    statement ends with (services.get_partner_full_statement), in the database. ``branch_ids``: the entries of these
    branches only (None: all)."""
    from django.db.models import Case, DecimalField, F, OuterRef, Q, Subquery, Value, When
    from django.db.models.functions import Coalesce
    from apps.tenant.accounting.models import JournalItem
    money = DecimalField(max_digits=24, decimal_places=8)
    # the one account of both sides stands for a missing receivable / payable account
    unified = Case(When(Q(receivable_account=None, partner_type__in=('CUSTOMER', 'BOTH'))
                        | Q(payable_account=None, partner_type__in=('SUPPLIER', 'BOTH')), then=F('account_id')),
                   default=Value(None))
    items = JournalItem.objects.filter(entry__status='POSTED')
    if as_of is not None:
        items = items.filter(entry__date__lte=as_of)
    if branch_ids is not None:
        items = items.filter(entry__branch_id__in=list(branch_ids))

    def net(account):
        rows = (items.filter(account_id=OuterRef(account)).order_by().values('account_id')
                .annotate(_n=Sum('debit') - Sum('credit')).values('_n'))
        return Coalesce(Subquery(rows, output_field=money), Value(ZERO), output_field=money)
    qs = qs.annotate(_unified_account=unified)
    other = Case(When(Q(_unified_account=None) | Q(_unified_account=F('receivable_account'))
                      | Q(_unified_account=F('payable_account')), then=Value(ZERO)),
                 default=net('_unified_account'), output_field=money)
    payable = Case(When(payable_account=F('receivable_account'), then=Value(ZERO)), default=net('payable_account'),
                   output_field=money)
    return qs.annotate(net_ledger=net('receivable_account') + payable + other)


def with_customer_balance(qs):
    """A Partner queryset with ``customer_ledger``: Partner.customer_balance in the database — his customer account only
    (not what we owe him as a supplier), of every branch. What check_credit_limit judges by."""
    from django.db.models import Case, DecimalField, F, OuterRef, Q, Subquery, Value, When
    from django.db.models.functions import Coalesce
    from apps.tenant.accounting.models import JournalItem
    money = DecimalField(max_digits=24, decimal_places=8)
    unified = Q(partner_type__in=('CUSTOMER', 'BOTH')) & (Q(payable_account=None) | ~Q(account=F('payable_account')))
    qs = qs.annotate(_customer_account=Case(
        When(receivable_account__isnull=False, then=F('receivable_account_id')),
        When(unified, then=F('account_id')), default=Value(None)))
    rows = (JournalItem.objects.filter(entry__status='POSTED', account_id=OuterRef('_customer_account'))
            .order_by().values('account_id').annotate(_n=Sum('debit') - Sum('credit')).values('_n'))
    return qs.annotate(customer_ledger=Coalesce(Subquery(rows, output_field=money), Value(ZERO), output_field=money))


def account_nets(account_ids, as_of=None, before=None):
    """{account_id: Σ debit − Σ credit} over POSTED entries (optionally dated ≤ as_of / < before)."""
    from apps.tenant.accounting.models import JournalItem
    ids = [a for a in set(account_ids) if a]
    if not ids:
        return {}
    qs = JournalItem.objects.filter(account_id__in=ids, entry__status='POSTED')
    if as_of is not None:
        qs = qs.filter(entry__date__lte=as_of)
    if before is not None:
        qs = qs.filter(entry__date__lt=before)
    rows = qs.order_by().values('account_id').annotate(d=Sum('debit'), c=Sum('credit'))
    return {r['account_id']: (r['d'] or ZERO) - (r['c'] or ZERO) for r in rows}


def ledger_balance_map(partners, as_of=None):
    """{partner_id: (customer_balance, supplier_balance)} for all ``partners`` in one query."""
    partners = list(partners)
    pairs = {p.pk: _accounts(p) for p in partners}
    nets = account_nets([a for pair in pairs.values() for a in pair], as_of=as_of)
    return {pid: (nets.get(cust, ZERO) if cust else ZERO, -nets.get(supp, ZERO) if supp else ZERO)
            for pid, (cust, supp) in pairs.items()}


def prime(partners, as_of=None):
    """Set the cached balances on each partner instance (list pages: no query per partner)."""
    partners = list(partners)
    balances = ledger_balance_map(partners, as_of)
    for p in partners:
        p._cached_customer_balance, p._cached_supplier_balance = balances.get(p.pk, (ZERO, ZERO))
    return partners
