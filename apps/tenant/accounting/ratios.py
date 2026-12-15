"""النسب المالية — read off the statements themselves (accounting.statements: the same lines, the same classification);
nothing is summed here from the ledger. The credit sales / purchases, which no statement shows apart, are the allocation
service's credit part of the invoices (allocation_services.credit_total).

    financial_ratios(date_from, date_to, branch)  [{'key', 'label', 'unit', 'formula', 'value', 'prev', 'better',
                                                    'parts': [Part]}] with the previous period beside it

A division by zero has no value (None: «—»)."""
import datetime
from dataclasses import dataclass
from decimal import Decimal

from . import statements as st

ZERO = Decimal('0')
RECEIVABLES, PAYABLES = '1130', '2110'


@dataclass(frozen=True)
class Part:
    """A figure a ratio is computed from: where it is shown (statement ``kind``, its line's ``key``, its date(s))."""
    label: str
    value: Decimal
    kind: str = ''                        # income / balance / '' (not on a statement)
    line: str = ''
    date_from: object = None
    date_to: object = None


def _div(a, b):
    return a / b if b else None


def _line(data, key, col=0):
    """(a section's / total's value, its key) — a section without postings is not a line: zero."""
    line = next((l for l in data['lines'] if l.get('key') == key and l['kind'] != 'account'), None)
    return (line['values'][col] if line else ZERO), key


def _accounts_line(data, ids, col):
    """(the value, the line's key) of the statement's own line(s) of these accounts: the topmost of them — each line
    already holds its sub-accounts."""
    lines = [l for l in data['lines'] if l['kind'] == 'account' and l['account_id'] in ids]
    keys = {l['key'] for l in lines}
    top = [l for l in lines if l['parent'] not in keys]
    return sum((l['values'][col] for l in top), ZERO), (top[0]['key'] if top else '')


def _account_ids():
    """The accounts of the inventory, the customers and the suppliers (the mapped ones — ربط الحسابات)."""
    from apps.tenant.inventory.stock_value import inventory_accounts
    from apps.tenant.services.journal_service import find_system_account

    def tree(code):
        root = find_system_account(code)
        return set(root.get_descendants(include_self=True).values_list('pk', flat=True)) if root else set()
    return {'inventory': set(inventory_accounts()), 'receivables': tree(RECEIVABLES), 'payables': tree(PAYABLES)}


def _period(date_from, date_to, branch, balance, opening, closing, ids):
    """One period's ratios. ``opening`` / ``closing``: the balance's columns of the day before it and its last day."""
    from .allocation_services import credit_total
    income = st.statement_income(date_from, date_to, None, branch)
    days = Decimal((date_to - date_from).days + 1)
    before = date_from - datetime.timedelta(days=1)
    branch_ids = None if branch is None else [] if branch == st.NO_BRANCH else [int(branch)]

    def earned(label, key):
        value, key = _line(income, key)
        return Part(label, value, 'income', key, date_from, date_to)

    def stands(label, key):
        value, key = _line(balance, key, closing)
        return Part(label, value, 'balance', key, None, date_to)

    def account(label, name, at_start=False):
        value, key = _accounts_line(balance, ids[name], opening if at_start else closing)
        return Part(label, value, 'balance', key, None, before if at_start else date_to)

    sales, gross, net = earned('صافي المبيعات', 'net_sales'), earned('مجمل الربح', 'gross_profit'), \
        earned('صافي الربح', 'net_profit')
    cogs = earned('تكلفة المبيعات', 'COGS')
    current_assets, current_liabilities = stands('الأصول المتداولة', 'CURRENT_ASSET'), \
        stands('الخصوم المتداولة', 'CURRENT_LIABILITY')
    liabilities, equity = stands('إجمالي الخصوم', 'total_liabilities'), \
        stands('إجمالي حقوق الملكية', 'total_equity')
    stock0, stock1 = account('مخزون أول الفترة', 'inventory', True), account('مخزون آخر الفترة', 'inventory')
    owed0, owed1 = account('العملاء أول الفترة', 'receivables', True), account('العملاء آخر الفترة', 'receivables')
    owing0, owing1 = account('الموردين أول الفترة', 'payables', True), account('الموردين آخر الفترة', 'payables')
    credit_sales = Part('المبيعات الآجلة (من الفواتير)', credit_total('SALE', date_from, date_to, branch_ids))
    credit_buys = Part('المشتريات الآجلة (من الفواتير)', credit_total('PURCHASE', date_from, date_to, branch_ids))
    length = Part('أيام الفترة', days)

    def average(a, b):
        return (a.value + b.value) / 2
    turnover = _div(cogs.value, average(stock0, stock1))

    def days_of(a, b, credit):
        per_credit = _div(average(a, b), credit.value)
        return None if per_credit is None else per_credit * days
    return {
        'current': (_div(current_assets.value, current_liabilities.value), [current_assets, current_liabilities]),
        'quick': (_div(current_assets.value - stock1.value, current_liabilities.value),
                  [current_assets, stock1, current_liabilities]),
        'gross_margin': (_div(gross.value * 100, sales.value), [gross, sales]),
        'net_margin': (_div(net.value * 100, sales.value), [net, sales]),
        'inventory_turnover': (turnover, [cogs, stock0, stock1]),
        'inventory_days': (_div(days, turnover) if turnover is not None else None, [cogs, stock0, stock1, length]),
        'collection_days': (days_of(owed0, owed1, credit_sales), [owed0, owed1, credit_sales, length]),
        'payment_days': (days_of(owing0, owing1, credit_buys), [owing0, owing1, credit_buys, length]),
        'debt_to_equity': (_div(liabilities.value, equity.value), [liabilities, equity]),
    }


# key: (label, group, unit — times / pct / days, formula, which way is better)
RATIOS = {
    'current': ('السيولة الجارية', 'السيولة', 'times', 'الأصول المتداولة ÷ الخصوم المتداولة', 'up'),
    'quick': ('السيولة السريعة', 'السيولة', 'times', '(الأصول المتداولة − المخزون) ÷ الخصوم المتداولة', 'up'),
    'gross_margin': ('هامش مجمل الربح', 'الربحية', 'pct', 'مجمل الربح ÷ صافي المبيعات × 100', 'up'),
    'net_margin': ('هامش صافي الربح', 'الربحية', 'pct', 'صافي الربح ÷ صافي المبيعات × 100', 'up'),
    'inventory_turnover': ('دوران المخزون', 'النشاط', 'times',
                           'تكلفة المبيعات ÷ متوسط المخزون ((أول الفترة + آخرها) ÷ 2)', 'up'),
    'inventory_days': ('أيام المخزون', 'النشاط', 'days', 'أيام الفترة ÷ دوران المخزون', 'down'),
    'collection_days': ('متوسط أيام التحصيل من العملاء', 'النشاط', 'days',
                        'متوسط العملاء ((أول الفترة + آخرها) ÷ 2) ÷ المبيعات الآجلة × أيام الفترة', 'down'),
    'payment_days': ('متوسط أيام السداد للموردين', 'النشاط', 'days',
                     'متوسط الموردين ((أول الفترة + آخرها) ÷ 2) ÷ المشتريات الآجلة × أيام الفترة', 'neutral'),
    'debt_to_equity': ('المديونية إلى حقوق الملكية', 'المديونية', 'times', 'إجمالي الخصوم ÷ إجمالي حقوق الملكية',
                       'down'),
}


def financial_ratios(date_from, date_to, previous, branch=None):
    """The ratios of the period, each with the one of ``previous`` ((from, to)) beside it. ``branch``: a branch's
    id / statements.NO_BRANCH / None (the company). The balance of the four dates is ONE query."""
    one = datetime.timedelta(days=1)
    dates = list(dict.fromkeys([date_to, date_from - one, previous[1], previous[0] - one]))
    balance = st.statement_balance(date_to, dates, branch=branch)
    ids = _account_ids()

    def of(start, end):
        return _period(start, end, branch, balance, dates.index(start - one), dates.index(end), ids)
    now, before = of(date_from, date_to), of(*previous)
    return [{'key': key, 'label': label, 'group': group, 'unit': unit, 'formula': formula, 'better': better,
             'value': now[key][0], 'prev': before[key][0], 'parts': now[key][1]}
            for key, (label, group, unit, formula, better) in RATIOS.items()]
