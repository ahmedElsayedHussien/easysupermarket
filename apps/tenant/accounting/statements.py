"""
The financial statements — one source for every screen (reports and accounting alike), from POSTED journal entries
only, account by account (an account's own postings: a parent's direct postings are shown on it, never added to its
children's).

    income_statement(date_from, date_to)  revenue (contra revenue deducted), cost (is_cogs; contra expense deducted),
                                          operating expenses, net profit — without the fiscal-year closing entries and
                                          their reversals (the same rule as fiscal_year.year_summary)
    trial_balance(date_from, date_to)     opening (before date_from) + movement of the period = closing balance
    balance_sheet(as_of)                  balances up to as_of; the open period's profit (revenue − expenses not
                                          closed yet into retained earnings) is shown with equity, and
                                          assets = liabilities + equity

Every account row carries what its ledger link needs (account id and the period).
"""
import datetime
from decimal import Decimal

from django.db.models import Q, Sum
from django.utils import timezone

from .models import Account, FiscalYearClose, JournalEntry, JournalItem

ZERO = Decimal('0.00')


def year_start(today=None):
    today = today or timezone.localdate()
    return today.replace(month=1, day=1)


def _closing_entry_ids():
    return list(FiscalYearClose.objects.exclude(closing_entry=None).values_list('closing_entry_id', flat=True))


def _items(date_from=None, date_to=None, types=None, without_closing=False):
    qs = JournalItem.objects.filter(entry__status=JournalEntry.POSTED)
    if date_from:
        qs = qs.filter(entry__date__gte=date_from)
    if date_to:
        qs = qs.filter(entry__date__lte=date_to)
    if types:
        qs = qs.filter(account__account_type__in=types)
    if without_closing:
        ids = _closing_entry_ids()
        if ids:
            qs = qs.exclude(entry_id__in=ids).exclude(entry__reversal_of_id__in=ids)
    return qs


def signed(account, debit, credit):
    """The balance in the account's own direction (ASSET / EXPENSE debit, the others credit): a contra account's is
    negative."""
    return debit - credit if account.normal_balance == 'DEBIT' else credit - debit


def _rows(sums):
    """Account objects of ``sums`` ({account id: (debit, credit)}), each with own_debit / own_credit / own_balance,
    report_name, is_contra_account and contra_amount (a contra balance as the positive amount deducted)."""
    accounts = list(Account.objects.filter(pk__in=sums).order_by('code'))
    out = []
    for acc in accounts:
        d, c = sums[acc.pk]
        acc.own_debit, acc.own_credit = d, c
        acc.own_balance = signed(acc, d, c)
        if acc.own_balance == 0:
            continue
        acc.report_name = acc.name if acc.is_leaf_node() else f'{acc.name} (مرحّل مباشرة على الحساب الرئيسي)'
        acc.is_contra_account = bool(acc.is_contra or acc.is_contra_revenue)
        acc.contra_amount = -acc.own_balance if acc.is_contra_account else ZERO
        out.append(acc)
    return out


def _sums(qs):
    return {r['account_id']: (r['d'] or ZERO, r['c'] or ZERO)
            for r in qs.values('account_id').annotate(d=Sum('debit'), c=Sum('credit'))}


def section(accounts):
    """Gross (normal accounts), deductions (contra accounts, positive) and net (= the signed sum)."""
    gross = sum((a.own_balance for a in accounts if not a.is_contra_account), ZERO)
    deductions = sum((a.contra_amount for a in accounts if a.is_contra_account), ZERO)
    return {'gross': gross, 'deductions': deductions, 'net': gross - deductions,
            'has_deductions': any(a.is_contra_account for a in accounts)}


# --------------------------------------------------------------------------------------------- income statement
def income_statement(date_from=None, date_to=None):
    date_from = date_from or year_start()
    date_to = date_to or timezone.localdate()
    accounts = _rows(_sums(_items(date_from, date_to, (Account.REVENUE, Account.EXPENSE), without_closing=True)))
    revenue = [a for a in accounts if a.account_type == Account.REVENUE]
    expense = [a for a in accounts if a.account_type == Account.EXPENSE]

    sales_accounts = [a for a in revenue if not a.is_contra_account]
    contra_revenue_accounts = [a for a in revenue if a.is_contra_account]
    total_sales = sum((a.own_balance for a in sales_accounts), ZERO)
    total_contra_revenue = sum((a.contra_amount for a in contra_revenue_accounts), ZERO)
    net_sales = total_sales - total_contra_revenue

    # cost: the is_cogs accounts, less the contra expenses (purchase returns and allowances)
    cogs_accounts = [a for a in expense if a.is_cogs and not a.is_contra_account]
    contra_cogs_accounts = [a for a in expense if a.is_contra_account]
    gross_cogs = sum((a.own_balance for a in cogs_accounts), ZERO)
    total_contra_cogs = sum((a.contra_amount for a in contra_cogs_accounts), ZERO)
    total_cogs = gross_cogs - total_contra_cogs
    gross_profit = net_sales - total_cogs

    op_expense_accounts = [a for a in expense if not a.is_cogs and not a.is_contra_account]
    total_op_expense = sum((a.own_balance for a in op_expense_accounts), ZERO)
    total_expense = total_cogs + total_op_expense
    return {
        'date_from': date_from, 'date_to': date_to,
        'sales_accounts': sales_accounts, 'contra_revenue_accounts': contra_revenue_accounts,
        'cogs_accounts': cogs_accounts, 'contra_cogs_accounts': contra_cogs_accounts,
        'op_expense_accounts': op_expense_accounts,
        'total_sales': total_sales, 'total_contra_revenue': total_contra_revenue, 'net_sales': net_sales,
        'gross_cogs': gross_cogs, 'total_contra_cogs': total_contra_cogs, 'total_cogs': total_cogs,
        'gross_profit': gross_profit, 'total_op_expense': total_op_expense, 'total_expense': total_expense,
        'net_income': net_sales - total_expense,
    }


# ------------------------------------------------------------------------------------------------ trial balance
def trial_balance(date_from=None, date_to=None):
    """Per account: opening (before date_from), the period's debit / credit, closing — one aggregate query."""
    items = _items(None, date_to)
    if date_from:
        before, inside = Q(entry__date__lt=date_from), Q(entry__date__gte=date_from)
    else:
        before, inside = Q(pk__in=[]), Q()
    rows = items.values('account__id', 'account__code', 'account__name', 'account__account_type').annotate(
        op_d=Sum('debit', filter=before), op_c=Sum('credit', filter=before),
        per_d=Sum('debit', filter=inside), per_c=Sum('credit', filter=inside),
    ).order_by('account__code')
    types = dict(Account.ACCOUNT_TYPES)
    accounts = []
    for r in rows:
        op = (r['op_d'] or ZERO) - (r['op_c'] or ZERO)
        td, tc = r['per_d'] or ZERO, r['per_c'] or ZERO
        close = op + td - tc
        if not (op or td or tc or close):
            continue
        accounts.append({
            'id': r['account__id'], 'code': r['account__code'], 'name': r['account__name'],
            'type': types.get(r['account__account_type'], r['account__account_type']),
            'opening_debit': op if op > 0 else ZERO, 'opening_credit': -op if op < 0 else ZERO,
            'debit': td, 'credit': tc,
            'net_debit': close if close > 0 else ZERO, 'net_credit': -close if close < 0 else ZERO,
        })

    def total(key):
        return sum((a[key] for a in accounts), ZERO)
    out = {'accounts': accounts, 'date_from': date_from, 'date_to': date_to}
    for key in ('opening_debit', 'opening_credit', 'debit', 'credit', 'net_debit', 'net_credit'):
        out[f'total_{key}'] = total(key)
    out['is_balanced'] = (out['total_debit'] == out['total_credit']
                          and out['total_net_debit'] == out['total_net_credit'])
    return out


# ------------------------------------------------------------------------------------------------ balance sheet
def last_closed_year_end(as_of):
    year = (FiscalYearClose.objects.filter(year__lt=as_of.year).order_by('-year').values_list('year', flat=True)
            .first())
    return datetime.date(year, 12, 31) if year else None


def balance_sheet(as_of=None):
    """Balances up to as_of. The revenue and expense accounts still hold the profit not closed yet (from the last
    closed year to as_of — earlier years were moved to retained earnings by their closing entries): it is shown as
    the open period's profit, with equity."""
    as_of = as_of or timezone.localdate()
    accounts = _rows(_sums(_items(None, as_of)))
    by_type = {t: [a for a in accounts if a.account_type == t] for t, _l in Account.ACCOUNT_TYPES}
    assets, liabilities = by_type[Account.ASSET], by_type[Account.LIABILITY]
    equity = by_type[Account.EQUITY]
    net_income = (sum((a.own_balance for a in by_type[Account.REVENUE]), ZERO)
                  - sum((a.own_balance for a in by_type[Account.EXPENSE]), ZERO))

    def by_prefix(rows, *prefixes):
        return [a for a in rows if a.code.startswith(prefixes)]
    current_assets, fixed_assets = by_prefix(assets, '11'), by_prefix(assets, '12')
    other_assets = [a for a in assets if not a.code.startswith(('11', '12'))]
    total_assets = sum((a.own_balance for a in assets), ZERO)
    total_liabilities = sum((a.own_balance for a in liabilities), ZERO)
    total_equity = sum((a.own_balance for a in equity), ZERO)
    total_liabilities_and_equity = total_liabilities + total_equity + net_income
    return {
        'as_of': as_of, 'open_period_from': last_closed_year_end(as_of),
        'current_assets': current_assets, 'fixed_assets': fixed_assets, 'other_assets': other_assets,
        'current_assets_summary': section(current_assets), 'fixed_assets_summary': section(fixed_assets),
        'other_assets_summary': section(other_assets),
        'liability_accounts': liabilities, 'liabilities_summary': section(liabilities),
        'equity_accounts': equity, 'equity_summary': section(equity),
        'total_assets': total_assets, 'total_liabilities': total_liabilities, 'total_equity': total_equity,
        'net_income': net_income, 'total_liabilities_and_equity': total_liabilities_and_equity,
        'difference': total_assets - total_liabilities_and_equity,
        'is_balanced': total_assets == total_liabilities_and_equity,
    }
