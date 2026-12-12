"""
قائمة التدفقات النقدية (الطريقة المباشرة).

Cash = the treasuries (1110), banks (1120), e-wallets (1160), payment machines (1170) and
cash in transit (1195) sub-trees. For every posted entry of the period that moves cash,
the OTHER lines of the entry say where the money came from / went to (credit - debit of
each non-cash line = its cash effect; an entry is balanced so they add up to the cash
movement). Entries between two cash accounts (treasury -> bank) net to zero and vanish.

Sections from the accounts' classification (statement_lines.line_map — the same as the balance sheet's):
operating = current assets and liabilities (other than cash) + revenue and expenses; investing = non-current
assets; financing = long-term liabilities + equity. Inside operating, the groups are the accounts the operations
post to (ربط الحسابات — find_system_account, with their sub-accounts), never fixed codes: the customers', the
suppliers' and the inventory, the taxes (the TaxType accounts too), the payroll; the rest by its line. Totals are
summed by the database; closing = opening + net change is checked against the real balance.
"""
from decimal import Decimal

from django.db.models import DecimalField, F, Q, Sum, Value
from django.db.models.functions import Coalesce

from .models import Account, JournalEntry, JournalItem

ZERO = Decimal('0')
MONEY = DecimalField(max_digits=20, decimal_places=2)
CASH_ROOTS = ['1110', '1120', '1160', '1170', '1195']

CUSTOMERS = 'مقبوضات من العملاء والمبيعات'
SUPPLIERS = 'مدفوعات للموردين والمشتريات والمخزون'
PAYROLL = 'المرتبات والسلف والعهد'
TAXES = 'الضرائب والتأمينات'
EXPENSES = 'المصروفات التشغيلية والإدارية'
OTHER_INCOME = 'إيرادات أخرى (عمولات، خصم مكتسب...)'
ASSETS = 'شراء وبيع الأصول الثابتة'
LOANS = 'القروض والتسهيلات'
CAPITAL = 'رأس المال والشركاء'
OTHER = 'أخرى'

# the operations whose accounts (as mapped, with their sub-accounts) make a group — checked before the line
ROLE_GROUPS = [
    ('operating', CUSTOMERS, ['1130', '1180', '1185', '2155']),
    ('operating', SUPPLIERS, ['2110', '2170', '1145', '5115']),
    ('operating', PAYROLL, ['2160', '2167', '5210', '5212', '5215', '1135', '1150']),
    ('operating', TAXES, ['2120', '2130', '2135', '2165', '2166', '1155', '1190']),
    ('financing', LOANS, ['2180']),              # the loans' installments due: still the loans (financing)
]
# the rest: by the account's line (statement_lines)
BY_LINE = {
    'OPERATING_REVENUE': ('operating', CUSTOMERS),
    'COGS': ('operating', SUPPLIERS),
    'OTHER_INCOME': ('operating', OTHER_INCOME),
    'SELLING': ('operating', EXPENSES), 'ADMIN': ('operating', EXPENSES), 'FINANCE': ('operating', EXPENSES),
    'OTHER_EXPENSE': ('operating', EXPENSES), 'INCOME_TAX': ('operating', TAXES),
    'CURRENT_ASSET': ('operating', EXPENSES), 'CURRENT_LIABILITY': ('operating', EXPENSES),
    'NON_CURRENT_ASSET': ('investing', ASSETS),
    'NON_CURRENT_LIABILITY': ('financing', LOANS),
    'EQUITY': ('financing', CAPITAL),
}
SECTIONS = [('operating', 'الأنشطة التشغيلية'), ('investing', 'الأنشطة الاستثمارية'), ('financing', 'الأنشطة التمويلية')]


def cash_account_ids():
    roots = list(Account.objects.filter(code__in=CASH_ROOTS).values('tree_id', 'lft', 'rght'))
    if not roots:
        return []
    q = Q()
    for r in roots:
        q |= Q(tree_id=r['tree_id'], lft__gte=r['lft'], rght__lte=r['rght'])
    return list(Account.objects.filter(q).values_list('id', flat=True))


def _tree_ids(accounts):
    q = Q()
    for acc in accounts:
        if acc is not None:
            q |= Q(tree_id=acc.tree_id, lft__gte=acc.lft, rght__lte=acc.rght)
    return set(Account.objects.filter(q).values_list('id', flat=True)) if q else set()


def role_groups():
    """{account id: (section, group)} of the accounts the operations post to (the mapping first), with their
    sub-accounts; the partners' own accounts, the inventory accounts and the TaxType accounts included."""
    from apps.tenant.accounting.models import TaxType
    from apps.tenant.inventory.stock_value import inventory_accounts
    from apps.tenant.partners.models import Partner
    from apps.tenant.services.journal_service import find_system_account
    extra = {
        CUSTOMERS: set(Partner.objects.exclude(receivable_account=None).values_list('receivable_account_id', flat=True)),
        SUPPLIERS: set(Partner.objects.exclude(payable_account=None).values_list('payable_account_id', flat=True))
        | set(inventory_accounts()),
        TAXES: set(),
    }
    for sales, purchase in TaxType.objects.values_list('sales_account_code', 'purchase_account_code'):
        extra[TAXES] |= _tree_ids([find_system_account(sales), find_system_account(purchase)])
    out = {}
    for section, label, codes in ROLE_GROUPS:
        for aid in _tree_ids([find_system_account(code) for code in codes]) | extra.get(label, set()):
            out.setdefault(aid, (section, label))
    return out


def _classifier():
    from .statement_lines import line_map
    roles, lines = role_groups(), line_map()

    def group(account_id):
        if account_id in roles:
            return roles[account_id]
        return BY_LINE.get(lines.get(account_id, ''), ('operating', OTHER))
    return group


def cash_flow(date_from, date_to):
    cash_ids = cash_account_ids()
    posted = JournalItem.objects.filter(entry__status=JournalEntry.POSTED)
    cash_items = posted.filter(account_id__in=cash_ids)

    def net(qs):
        return qs.aggregate(s=Coalesce(Sum(F('debit') - F('credit')), Value(ZERO), output_field=MONEY))['s']

    opening = net(cash_items.filter(entry__date__lt=date_from))
    closing = net(cash_items.filter(entry__date__lte=date_to))
    period_entries = cash_items.filter(entry__date__gte=date_from, entry__date__lte=date_to).values('entry_id')
    rows = (posted.filter(entry_id__in=period_entries).exclude(account_id__in=cash_ids)
            .values('account_id', 'account__code', 'account__name')
            .annotate(effect=Coalesce(Sum(F('credit') - F('debit')), Value(ZERO), output_field=MONEY))
            .exclude(effect=0).order_by('account__code'))

    sections = {key: {'key': key, 'label': label, 'groups': {}, 'inflow': ZERO, 'outflow': ZERO, 'net': ZERO}
                for key, label in SECTIONS}
    group = _classifier()
    for r in rows:
        section, label = group(r['account_id'])
        sec = sections[section]
        g = sec['groups'].setdefault(label, {'label': label, 'net': ZERO, 'accounts': []})
        g['net'] += r['effect']
        g['accounts'].append({'code': r['account__code'], 'name': r['account__name'], 'effect': r['effect']})
        sec['net'] += r['effect']
        if r['effect'] > 0:
            sec['inflow'] += r['effect']
        else:
            sec['outflow'] += r['effect']
    result = []
    for key, _ in SECTIONS:
        sec = sections[key]
        sec['groups'] = sorted(sec['groups'].values(), key=lambda g: -abs(g['net']))
        result.append(sec)
    change = sum((s['net'] for s in result), ZERO)
    return {
        'sections': result, 'opening': opening, 'change': change, 'closing': closing,
        'balanced': (opening + change - closing).copy_abs() < Decimal('0.01'),
    }
