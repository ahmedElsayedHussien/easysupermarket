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


def _of_branch(items, branch):
    """The items of one branch's entries (JournalEntry.branch; NO_BRANCH: those without one; None: all)."""
    if branch == NO_BRANCH:
        return items.filter(entry__branch__isnull=True)
    return items.filter(entry__branch_id=branch) if branch else items


# ------------------------------------------------------------------------------------------------ trial balance
def trial_balance(date_from=None, date_to=None, branch=None):
    """Per account: opening (before date_from), the period's debit / credit, closing — one aggregate query.
    ``branch``: the entries of one branch (JournalEntry.branch; NO_BRANCH: those without one)."""
    items = _of_branch(_items(None, date_to), branch)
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


# ================================================================================================================
# The statements by their lines (statement_lines), in columns — the advanced reports' «القوائم المالية»
# ================================================================================================================
COLUMN_KINDS = ('month', 'quarter', 'year', 'branch')
NO_BRANCH = 'none'
MONTHS = ['يناير', 'فبراير', 'مارس', 'أبريل', 'مايو', 'يونيو', 'يوليو', 'أغسطس', 'سبتمبر', 'أكتوبر', 'نوفمبر',
          'ديسمبر']


def _month_starts(date_from, date_to, step):
    d = date_from.replace(day=1)
    if step == 3:
        d = d.replace(month=(d.month - 1) // 3 * 3 + 1)
    out = []
    while d <= date_to:
        out.append(d)
        m = d.month - 1 + step
        d = d.replace(year=d.year + m // 12, month=m % 12 + 1)
    return out


def statement_columns(date_from, date_to, kind, present=()):
    """[{'key', 'label', 'from', 'to', 'branch'}] — every month / quarter / year of the period (an empty one too), or
    each branch with postings (and «من غير فرع» for entries without one). None: one column, the period."""
    if kind == 'month':
        starts = _month_starts(date_from, date_to, 1)
        return [{'key': s, 'label': f'{MONTHS[s.month - 1]} {s.year}', 'from': max(s, date_from),
                 'to': min(_month_end(s), date_to)} for s in starts]
    if kind == 'quarter':
        starts = _month_starts(date_from, date_to, 3)
        return [{'key': s, 'label': f'الربع {(s.month - 1) // 3 + 1} — {s.year}', 'from': max(s, date_from),
                 'to': min(_month_end(s.replace(month=s.month + 2)), date_to)} for s in starts]
    if kind == 'year':
        return [{'key': y, 'label': str(y), 'from': max(datetime.date(y, 1, 1), date_from),
                 'to': min(datetime.date(y, 12, 31), date_to)} for y in range(date_from.year, date_to.year + 1)]
    if kind == 'branch':
        from apps.tenant.core.models import Branch
        names = dict(Branch.objects.filter(pk__in=[p for p in present if p]).values_list('pk', 'name'))
        cols = [{'key': pk, 'label': names[pk], 'from': date_from, 'to': date_to, 'branch': pk}
                for pk in sorted(names, key=lambda k: names[k])]
        if None in present:
            cols.append({'key': None, 'label': 'من غير فرع', 'from': date_from, 'to': date_to, 'branch': NO_BRANCH})
        return cols
    return [{'key': 'total', 'label': 'الإجمالي', 'from': date_from, 'to': date_to}]


def _month_end(d):
    nxt = d.replace(day=28) + datetime.timedelta(days=4)
    return nxt - datetime.timedelta(days=nxt.day)


def _grouped(qs, kind):
    """{account id: {column key: (debit, credit)}} — ONE grouped query (account × column)."""
    from django.db.models import F
    from django.db.models.functions import ExtractYear, TruncMonth, TruncQuarter
    group = {'month': TruncMonth('entry__date'), 'quarter': TruncQuarter('entry__date'),
             'year': ExtractYear('entry__date'), 'branch': F('entry__branch_id')}.get(kind)
    out = {}
    if group is None:
        for r in qs.values('account_id').annotate(d=Sum('debit'), c=Sum('credit')).order_by():
            out.setdefault(r['account_id'], {})['total'] = (r['d'] or ZERO, r['c'] or ZERO)
        return out
    for r in qs.annotate(col=group).values('account_id', 'col').annotate(d=Sum('debit'), c=Sum('credit')).order_by():
        key = r['col']
        if isinstance(key, datetime.datetime):
            key = key.date()
        out.setdefault(r['account_id'], {})[key] = (r['d'] or ZERO, r['c'] or ZERO)
    return out


def _accounts():
    from .statement_lines import line_map
    lines = line_map()
    rows = {r['id']: r for r in Account.objects.values('id', 'parent_id', 'code', 'name', 'account_type',
                                                       'is_contra', 'is_contra_revenue', 'level')}
    for aid, r in rows.items():
        r['line'] = lines.get(aid, '')
    return rows


def _tree(section_key, ids, rows, values_of, ncols):
    """The section's accounts as a tree (the accounts, and their parents in the same section), each node with its
    own + its descendants' values; depth-first by code."""
    in_section = set(ids)
    nodes, children = {}, {}

    def node(aid):
        if aid not in nodes:
            r = rows[aid]
            nodes[aid] = {'kind': 'account', 'account_id': aid, 'code': r['code'], 'label': f"{r['code']} - {r['name']}",
                          'values': [ZERO] * ncols, 'section': section_key, 'ids': set(),
                          'account_type': r['account_type']}
        return nodes[aid]
    for aid in ids:
        vals = values_of(aid)
        cur = aid
        while cur is not None:
            n = node(cur)
            n['values'] = [a + b for a, b in zip(n['values'], vals)]
            n['ids'].add(aid)                                   # the accounts its figure is the sum of
            parent = rows[cur]['parent_id']
            if parent is None or parent not in rows or not (parent in in_section or rows[parent]['_sec'] == section_key):
                break
            children.setdefault(parent, set()).add(cur)
            cur = parent
    has_parent = set().union(*children.values()) if children else set()
    roots = sorted((aid for aid in nodes if aid not in has_parent), key=lambda a: rows[a]['code'])
    out = []

    def walk(aid, level, parent_key):
        n = nodes[aid]
        n['level'], n['parent'] = level, parent_key
        n['key'] = f'a{aid}'
        n['has_children'] = bool(children.get(aid))
        out.append(n)
        for child in sorted(children.get(aid, ()), key=lambda a: rows[a]['code']):
            walk(child, level + 1, n['key'])
    for aid in roots:
        walk(aid, 1, section_key)
    return out


INCOME_SECTIONS = [
    ('OPERATING_REVENUE', 'إيرادات النشاط', +1), ('CONTRA_REVENUE', 'المردودات والخصومات', +1),
    ('=net_sales', 'صافي المبيعات', None),
    ('COGS', 'تكلفة المبيعات', -1), ('=gross_profit', 'مجمل الربح', None),
    ('SELLING', 'مصروفات البيع والتوزيع', -1), ('ADMIN', 'المصروفات الإدارية والعمومية', -1),
    ('=operating_profit', 'ربح التشغيل', None),
    ('OTHER_INCOME', 'إيرادات أخرى', +1), ('UNCLASSIFIED_REVENUE', 'إيرادات غير مصنّفة', +1),
    ('OTHER_EXPENSE', 'مصروفات أخرى', -1), ('FINANCE', 'مصروفات تمويلية', -1),
    ('UNCLASSIFIED_EXPENSE', 'مصروفات غير مصنّفة', -1),
    ('=before_tax', 'صافي الربح قبل الضريبة', None),
    ('INCOME_TAX', 'ضريبة الدخل', -1), ('=net_profit', 'صافي الربح', None),
]


def _income_section(r):
    if r['account_type'] == Account.REVENUE and r['is_contra_revenue']:
        return 'CONTRA_REVENUE'
    if r['line']:
        return r['line']
    return 'UNCLASSIFIED_REVENUE' if r['account_type'] == Account.REVENUE else 'UNCLASSIFIED_EXPENSE'


def _build(sections, rows, sums, cols, sign_of, section_of, show_zero=False):
    """The statement's lines: a section header with its accounts (a tree) and its total; a total line (=key) is
    the running sum of the sections above it, each by its sign."""
    ncols = len(cols)
    keys = [c['key'] for c in cols]
    for aid, r in rows.items():
        r['_sec'] = section_of(r) if r['account_type'] in sign_of else None

    def values_of(aid):
        by_col = sums.get(aid, {})
        sign = sign_of[rows[aid]['account_type']]
        return [(by_col[k][0] - by_col[k][1]) * sign if k in by_col else ZERO for k in keys]
    lines, running, totals = [], [ZERO] * ncols, {}
    for key, label, sign in sections:
        if key.startswith('='):
            totals[key[1:]] = list(running)
            lines.append({'kind': 'total', 'key': key[1:], 'label': label, 'values': list(running), 'level': 0})
            continue
        ids = [aid for aid, r in rows.items() if r['_sec'] == key and (aid in sums or show_zero)]
        accounts = _tree(key, ids, rows, values_of, ncols)
        values = [sum((n['values'][i] for n in accounts if n['level'] == 1), ZERO) for i in range(ncols)]
        if not accounts and key.startswith('UNCLASSIFIED') and not show_zero:
            continue
        lines.append({'kind': 'section', 'key': key, 'label': label, 'values': values, 'level': 0,
                      'has_children': bool(accounts)})
        lines += accounts
        running = [a + b * sign for a, b in zip(running, values)]
    return lines, totals


def statement_income(date_from=None, date_to=None, columns=None, branch=None, show_zero=False):
    """قايمة الدخل by its lines: صافي المبيعات ← تكلفة المبيعات ← مجمل الربح ← البيع والتوزيع ← الإدارية ← ربح
    التشغيل ← إيرادات أخرى ← مصروفات أخرى وتمويلية ← قبل الضريبة ← ضريبة الدخل ← صافي الربح; each line's
    accounts as a tree. ``columns``: None / month / quarter / year / branch — every column from ONE grouped query.
    ``branch``: an entry's own branch (JournalEntry.branch), NO_BRANCH for entries without one. Without the
    fiscal-year closing entries (like income_statement)."""
    date_from = date_from or year_start()
    date_to = date_to or timezone.localdate()
    qs = _of_branch(_items(date_from, date_to, (Account.REVENUE, Account.EXPENSE), without_closing=True), branch)
    sums = _grouped(qs, columns if columns in COLUMN_KINDS else None)
    present = {k for by_col in sums.values() for k in by_col} if columns == 'branch' else ()
    cols = statement_columns(date_from, date_to, columns if columns in COLUMN_KINDS else None, present)
    rows = _accounts()
    lines, totals = _build(INCOME_SECTIONS, rows, sums, cols,
                           {Account.REVENUE: Decimal('-1'), Account.EXPENSE: Decimal('1')}, _income_section, show_zero)
    # a revenue's balance is credit − debit: values_of used debit − credit × −1
    return {'kind': 'income', 'title': 'قائمة الدخل', 'date_from': date_from, 'date_to': date_to,
            'columns': cols, 'lines': lines, 'totals': totals, 'base': totals['net_sales'],
            'net_profit': totals['net_profit']}


BALANCE_SECTIONS = [
    ('CURRENT_ASSET', 'الأصول المتداولة', +1), ('NON_CURRENT_ASSET', 'الأصول غير المتداولة', +1),
    ('UNCLASSIFIED_ASSET', 'أصول غير مصنّفة', +1), ('=total_assets', 'إجمالي الأصول', None),
]
LIABILITY_SECTIONS = [
    ('CURRENT_LIABILITY', 'الخصوم المتداولة', +1), ('NON_CURRENT_LIABILITY', 'الخصوم طويلة الأجل', +1),
    ('UNCLASSIFIED_LIABILITY', 'خصوم غير مصنّفة', +1), ('=total_liabilities', 'إجمالي الخصوم', None),
    ('EQUITY', 'حقوق الملكية', +1), ('UNCLASSIFIED_EQUITY', 'حقوق ملكية غير مصنّفة', +1),
]


def _balance_section(r):
    if r['line']:
        return r['line']
    return {Account.ASSET: 'UNCLASSIFIED_ASSET', Account.LIABILITY: 'UNCLASSIFIED_LIABILITY',
            Account.EQUITY: 'UNCLASSIFIED_EQUITY'}[r['account_type']]


def statement_balance(as_of=None, dates=None, show_zero=False, branch=None):
    """الميزانية on one date or several (``dates``: the columns, newest first) — ONE query: each account's balance
    up to each date. Assets = liabilities + equity + the open period's profit (revenue − expenses not closed yet
    into retained earnings), in every column. ``branch``: the entries of one branch, as in statement_income (each
    entry balances, so a branch's columns do too)."""
    as_of = as_of or timezone.localdate()
    dates = list(dates or [as_of])
    agg = {}
    for i, d in enumerate(dates):
        agg[f'd{i}'] = Sum('debit', filter=Q(entry__date__lte=d))
        agg[f'c{i}'] = Sum('credit', filter=Q(entry__date__lte=d))
    sums = {}
    for r in _of_branch(_items(None, max(dates)), branch).values('account_id').annotate(**agg).order_by():
        sums[r['account_id']] = {i: (r[f'd{i}'] or ZERO, r[f'c{i}'] or ZERO) for i in range(len(dates))}
    cols = [{'key': i, 'label': d.isoformat(), 'from': None, 'to': d} for i, d in enumerate(dates)]
    rows = _accounts()
    assets, totals_a = _build(BALANCE_SECTIONS, rows, sums, cols, {Account.ASSET: Decimal('1')}, _balance_section,
                              show_zero)
    liab, totals_l = _build(LIABILITY_SECTIONS, rows, sums, cols,
                            {Account.LIABILITY: Decimal('-1'), Account.EQUITY: Decimal('-1')}, _balance_section,
                            show_zero)
    ncols = len(cols)
    profit = [ZERO] * ncols
    for aid, by_col in sums.items():
        t = rows[aid]['account_type']
        if t in (Account.REVENUE, Account.EXPENSE):
            for i in range(ncols):
                d, c = by_col.get(i, (ZERO, ZERO))
                profit[i] += c - d
    total_l = totals_l['total_liabilities']
    equity = [sum((line['values'][i] for line in liab if line['kind'] == 'section'
                   and line['key'] in ('EQUITY', 'UNCLASSIFIED_EQUITY')), ZERO) for i in range(ncols)]
    total_equity = [e + p for e, p in zip(equity, profit)]
    total_le = [a + b for a, b in zip(total_l, total_equity)]
    lines = assets + liab + [
        {'kind': 'section', 'key': 'OPEN_PROFIT', 'label': 'ربح الفترة المفتوحة (لسه ما اتقفلش)', 'values': profit,
         'level': 0, 'has_children': False},
        {'kind': 'total', 'key': 'total_equity', 'label': 'إجمالي حقوق الملكية', 'values': total_equity, 'level': 0},
        {'kind': 'total', 'key': 'total_liabilities_and_equity', 'label': 'إجمالي الخصوم وحقوق الملكية',
         'values': total_le, 'level': 0},
    ]
    totals = {'total_assets': totals_a['total_assets'], 'total_liabilities': total_l,
              'total_equity': total_equity, 'total_liabilities_and_equity': total_le, 'open_profit': profit}
    return {'kind': 'balance', 'title': 'الميزانية العمومية', 'as_of': as_of, 'columns': cols, 'lines': lines,
            'totals': totals, 'base': totals['total_assets'],
            'balanced': [a == b for a, b in zip(totals['total_assets'], total_le)]}


def trial_balance_levels(date_from=None, date_to=None, level=None, branch=None):
    """trial_balance rolled up to the accounts of ``level`` (1 = the roots; deeper accounts add into their parent of
    that level), with the totals — the same figures, fewer lines."""
    tb = trial_balance(date_from, date_to, branch)
    if not level:
        return tb
    info = {r['id']: r for r in Account.objects.values('id', 'parent_id', 'level', 'code', 'name', 'account_type')}
    types = dict(Account.ACCOUNT_TYPES)

    def ancestor(aid):
        while info[aid]['level'] > level - 1 and info[aid]['parent_id']:
            aid = info[aid]['parent_id']
        return aid
    rolled = {}
    for a in tb['accounts']:
        top = ancestor(a['id'])
        r = info[top]
        row = rolled.setdefault(top, {'id': top, 'code': r['code'], 'name': r['name'],
                                      'type': types.get(r['account_type'], r['account_type']),
                                      **{k: ZERO for k in ('opening', 'debit', 'credit', 'close')}})
        row['opening'] += a['opening_debit'] - a['opening_credit']
        row['debit'] += a['debit']
        row['credit'] += a['credit']
        row['close'] += a['net_debit'] - a['net_credit']
    accounts = []
    for row in sorted(rolled.values(), key=lambda r: r['code']):
        op, close = row.pop('opening'), row.pop('close')
        accounts.append({**row, 'opening_debit': op if op > 0 else ZERO, 'opening_credit': -op if op < 0 else ZERO,
                         'net_debit': close if close > 0 else ZERO, 'net_credit': -close if close < 0 else ZERO})
    return {**tb, 'accounts': accounts, 'level': level}


def cash_flow_columns(date_from, date_to, kind=None):
    """قائمة التدفقات النقدية (accounting.cash_flow), in columns of a month / a quarter: [(column, its statement)]."""
    from .cash_flow import cash_flow
    return [(col, cash_flow(col['from'], col['to']))
            for col in statement_columns(date_from, date_to, kind if kind in ('month', 'quarter') else None)]
