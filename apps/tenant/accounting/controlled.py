"""الحسابات المحكومة: accounts the system moves from its own documents — a manual journal entry on them would put the
ledger out of step with the documents (stock, rep cash boxes, cheques). A manual entry on one is refused, except for
a user holding accounting.post_to_controlled_accounts (no role has it by default): he goes through with a warning,
recorded in the AuditLog."""
from django.core.exceptions import ValidationError

PERM = 'accounting.post_to_controlled_accounts'

INVENTORY = 'المخزون: تسوية مخزون أو فواتير الشراء والبيع'
CHEQUES = 'الشيكات: من شاشة الشيكات'
REP_BOX = 'خزنة مندوب: من مبيعاته وتحصيلاته وتوريده'
MAINTENANCE_WIP = 'صيانة تحت التنفيذ: من قطع تذاكر الصيانة المفتوحة'
REP_CREDIT = 'رصيد المندوب تحت الحساب: من تصحيح فاتورة العجز والتوريد وصرفه من شاشة المندوب'

# default code -> what moves it (the account mapped for the operation counts too)
CONTROLLED_CODES = {
    '1140': INVENTORY,          # المخزون
    '1141': INVENTORY,          # بضاعة تالفة تحت التصرف (the damaged-goods warehouses' stock)
    '1146': MAINTENANCE_WIP,    # صيانة تحت التنفيذ (its report must match the parts on open tickets)
    '1180': CHEQUES,            # أوراق قبض - حافظة الشيكات
    '1185': CHEQUES,            # شيكات برسم التحصيل
    '2168': REP_CREDIT,         # أرصدة المناديب تحت الحساب (one account per rep under it)
    '2170': CHEQUES,            # أوراق دفع (شيكات برسم السداد)
}


def controlled_accounts():
    """{account_id: what moves it} — the default accounts of CONTROLLED_CODES, the accounts their operations are
    mapped to (ربط الحسابات), any sub-account under them, and the accounts of the reps' cash boxes."""
    from .account_mapping import mapped_account
    from .models import Account, Treasury
    out = {}
    roots = []
    for acc in Account.objects.filter(code__in=list(CONTROLLED_CODES)):
        roots.append((acc, CONTROLLED_CODES[acc.code]))
    for code, why in CONTROLLED_CODES.items():
        mapped = mapped_account(code)
        if mapped is not None:
            roots.append((mapped, why))
    for acc, why in roots:
        out[acc.pk] = why
        for sub_id in acc.get_descendants().values_list('pk', flat=True):
            out.setdefault(sub_id, why)
    for acc_id in (Treasury.objects.filter(sales_reps__isnull=False).exclude(account=None)
                   .values_list('account_id', flat=True).distinct()):
        out.setdefault(acc_id, REP_BOX)
    return out


def controlled_message(account, why):
    return f'الحساب «{account.code} {account.name}» بيتحكم فيه السيستم من مستنداته ({why}).'


def check_manual_entry(entry, user):
    """A manual ``entry`` (its lines saved) with lines on controlled accounts: refused (ValidationError with every
    such line), or — for a holder of the permission — allowed: returns the warnings and logs the override."""
    controlled = controlled_accounts()
    hits = [(it.account, controlled[it.account_id]) for it in entry.items.select_related('account')
            if it.account_id in controlled]
    if not hits:
        return []
    messages = [controlled_message(acc, why) for acc, why in hits]
    if user is None or not user.has_perm(PERM):
        raise ValidationError(messages)
    from apps.tenant.core.audit import _write
    _write('UPDATE', entry, changes={'قيد يدوي على حساب بيتحكم فيه السيستم': [
        '، '.join(f'{acc.code} {acc.name}' for acc, _ in hits), f'القيد {entry.reference}']}, user=user)
    return messages
