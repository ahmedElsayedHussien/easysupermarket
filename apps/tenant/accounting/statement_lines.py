"""تصنيف الحسابات للقوايم المالية — where an account goes in the income statement and the balance sheet.

    LINES / BY_TYPE            the lines, and which belong to which account type
    DEFAULTS                   the default chart's classification by code (setup_chart_of_accounts applies it to a
                               company's accounts still unclassified, after every migrate)
    line_map()                 {account id: its line} for every account — its own, an is_cogs expense's COGS, else
                               its nearest classified parent's; '' = «غير مصنّف». One query; the statements build it
                               once per call (the cache)
    resolve_statement_line(a)  one account's line (the account screen)
    unclassified_with_postings()  the accounts with posted lines and no line — the alert
"""
from .models import Account

LINES = dict(Account._meta.get_field('statement_line').choices[1:])
BY_TYPE = {
    Account.REVENUE: ('OPERATING_REVENUE', 'OTHER_INCOME'),
    Account.EXPENSE: ('COGS', 'SELLING', 'ADMIN', 'FINANCE', 'OTHER_EXPENSE', 'INCOME_TAX'),
    Account.ASSET: ('CURRENT_ASSET', 'NON_CURRENT_ASSET'),
    Account.LIABILITY: ('CURRENT_LIABILITY', 'NON_CURRENT_LIABILITY'),
    Account.EQUITY: ('EQUITY',),
}
UNCLASSIFIED = ''

# the default chart (setup_chart_of_accounts): its main accounts — the roots (1000…5000) stay unclassified, so an
# account added under one without a line shows as «غير مصنّف» instead of taking one silently
DEFAULTS = {
    '1100': 'CURRENT_ASSET', '1200': 'NON_CURRENT_ASSET',
    '2100': 'CURRENT_LIABILITY', '2200': 'NON_CURRENT_LIABILITY',
    '3000': 'EQUITY',
    '4100': 'OPERATING_REVENUE', '4110': 'OPERATING_REVENUE', '4120': 'OPERATING_REVENUE',
    '4130': 'OPERATING_REVENUE', '4140': 'OPERATING_REVENUE', '4300': 'OPERATING_REVENUE',
    '4200': 'OTHER_INCOME', '4210': 'OTHER_INCOME', '4220': 'OTHER_INCOME', '4230': 'OTHER_INCOME',
    '4240': 'OTHER_INCOME', '4999': 'OTHER_INCOME',
    '5100': 'COGS', '5105': 'COGS', '5110': 'COGS',
    '5115': 'OTHER_EXPENSE',
    '5200': 'ADMIN', '5260': 'SELLING',
    '5300': 'ADMIN', '5320': 'SELLING', '5370': 'OTHER_EXPENSE',
    '5400': 'OTHER_EXPENSE', '5500': 'FINANCE',
}


# the default chart's main accounts: one of them unclassified = the defaults were never applied (the alert's button)
MAIN_CODES = ('1100', '1200', '2100', '2200', '3000', '4100', '5100', '5200', '5300')


def apply_defaults():
    """The default classification on the accounts of these codes that have none yet (never changes a choice).
    Returns how many accounts it classified."""
    done = 0
    for code, line in DEFAULTS.items():
        done += Account.objects.filter(code=code, statement_line='').update(statement_line=line)
    return done


def defaults_missing():
    """The default chart's main accounts that exist and are still unclassified."""
    return list(Account.objects.filter(code__in=MAIN_CODES, statement_line='').order_by('code')
                .values_list('code', flat=True))


def line_map():
    """{account id: line} — see the module's docstring."""
    rows = {r['id']: r for r in Account.objects.values('id', 'parent_id', 'statement_line', 'is_cogs',
                                                       'account_type')}
    out = {}

    def resolve(aid, seen=()):
        if aid in out:
            return out[aid]
        r = rows[aid]
        if r['statement_line'] and r['statement_line'] in BY_TYPE.get(r['account_type'], ()):
            line = r['statement_line']
        elif r['account_type'] == Account.EXPENSE and r['is_cogs']:
            line = 'COGS'
        elif r['parent_id'] and r['parent_id'] in rows and r['parent_id'] not in seen:
            parent = resolve(r['parent_id'], seen + (aid,))
            line = parent if parent in BY_TYPE.get(r['account_type'], ()) else UNCLASSIFIED
        else:
            line = UNCLASSIFIED
        out[aid] = line
        return line
    for aid in rows:
        resolve(aid)
    return out


def inherited_from(account):
    """(the line, the parent it comes from) of an account without its own line — (line, None) when its own."""
    if account.statement_line:
        return account.statement_line, None
    if account.account_type == Account.EXPENSE and account.is_cogs:
        return 'COGS', None
    for parent in account.get_ancestors(ascending=True):
        if parent.statement_line:
            return (parent.statement_line, parent) if parent.statement_line in BY_TYPE.get(
                account.account_type, ()) else (UNCLASSIFIED, None)
    return UNCLASSIFIED, None


def resolve_statement_line(account):
    return inherited_from(account)[0]


def unclassified_with_postings(types=None):
    """The accounts with posted lines whose line is «غير مصنّف» (of ``types``, else every type), each with its
    balance in its own direction (``balance``) — one grouped query."""
    from django.db.models import Sum
    from .models import JournalEntry, JournalItem
    lines = line_map()
    qs = JournalItem.objects.filter(entry__status=JournalEntry.POSTED)
    if types:
        qs = qs.filter(account__account_type__in=types)
    sums = {r['account_id']: (r['d'] or 0) - (r['c'] or 0)
            for r in qs.values('account_id').annotate(d=Sum('debit'), c=Sum('credit')).order_by()}
    ids = [aid for aid in sums if lines.get(aid) == UNCLASSIFIED]
    out = list(Account.objects.filter(pk__in=ids).order_by('code'))
    for acc in out:
        acc.balance = sums[acc.pk] if acc.normal_balance == 'DEBIT' else -sums[acc.pk]
    return out
