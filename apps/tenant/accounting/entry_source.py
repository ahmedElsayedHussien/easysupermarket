"""Where a journal entry comes from: its document type and its branch — written ONCE, when it is posted
(JournalEntry.post), so every report reads two plain fields (never a lookup of the document per line).

    resolve_source(entry, document=None) -> (source_type, branch id or None)

From the document: the one handed to post() (an entry linked to its document only after posting — a cheque's
stage, a voucher), else the entry's generic link (content_type / object_id), else a document pointing at the entry
(a voucher, an expense, a payroll, a cheque stage, a rep's hand-over). A reversal takes its original's. An entry
with no document at all is «أخرى» — and in the tests (ENTRY_SOURCE_STRICT / TESTING) an application entry left
«أخرى» stops them (UnresolvedEntrySource): every place that posts an entry names its document.

Entries posted before these fields existed were filled by migration accounting 0059 with the same rules."""
import os
import sys

from django.conf import settings
from django.core.exceptions import ValidationError

DOCUMENT_TYPES = {
    'INV_SALE': 'فاتورة بيع', 'INV_PURCHASE': 'فاتورة شراء', 'INV_RETURN_SALE': 'مرتجع بيع',
    'INV_RETURN_PURCHASE': 'مرتجع شراء', 'INV_SERVICE': 'فاتورة خدمة', 'INV_RETURN_SERVICE': 'إشعار دائن خدمة',
    'VCH_RECEIPT': 'سند قبض', 'VCH_PAYMENT': 'سند صرف', 'CHEQUE': 'شيك', 'HANDOVER': 'توريد نقدية مندوب',
    'TRANSFER': 'تحويل بين الخزن', 'EXPENSE': 'مصروف', 'PAYROLL': 'مرتبات', 'EMPLOYEE_LOAN': 'سلف موظفين',
    'STOCK_ADJ': 'تسوية مخزون', 'STOCK_COST': 'فروق تكلفة مخزون', 'OPENING': 'أرصدة افتتاحية',
    'ASSET': 'أصول ثابتة', 'LOAN': 'قروض', 'CUSTODY': 'عُهد', 'TAX': 'تسوية ضرايب', 'ESERVICE': 'خدمات إلكترونية',
    'INTERMEDIARY': 'تسويات شركات التحصيل', 'REP_CREDIT': 'رصيد مندوب تحت الحساب',
    'DAMAGED': 'بضاعة تالفة (دخول ورجوع وإعدام)',
    'SHIFT': 'ورديات', 'MAINTENANCE': 'صيانة', 'RENTAL': 'إيجارات', 'CLOSING': 'إقفال سنة', 'MANUAL': 'قيد يدوي',
    'OTHER': 'أخرى',
}
OTHER = 'OTHER'

# the document's model -> its type (a key, or a function of the document)
TYPES = {
    'invoicing.invoice': lambda d: f'INV_{d.invoice_type}',
    'accounting.voucher': lambda d: f'VCH_{d.voucher_type}',
    'accounting.cheque': 'CHEQUE',
    'invoicing.repcashhandover': 'HANDOVER',
    'accounting.internaltransfer': 'TRANSFER',
    'accounting.expense': 'EXPENSE',
    'hr.payroll': 'PAYROLL', 'hr.payrollpayment': 'PAYROLL', 'hr.endofservice': 'PAYROLL',
    'hr.employeeloan': 'EMPLOYEE_LOAN',
    'inventory.stockadjustment': 'STOCK_ADJ',
    'inventory.damageddisposal': 'DAMAGED', 'inventory.stocktransfer': 'DAMAGED',
    'inventory.product': 'OPENING', 'partners.partner': 'OPENING', 'accounting.treasury': 'OPENING',
    'accounting.bankaccount': 'OPENING', 'accounting.ewallet': 'OPENING',
    'accounting.fixedasset': 'ASSET', 'accounting.assetdepreciationlog': 'ASSET',
    'accounting.loan': 'LOAN', 'accounting.loaninstallment': 'LOAN',
    'accounting.custody': 'CUSTODY', 'accounting.taxsettlement': 'TAX',
    'accounting.eservicetransaction': 'ESERVICE', 'accounting.intermediarysettlement': 'INTERMEDIARY',
    'invoicing.possession': 'SHIFT', 'invoicing.closedshiftpaymentcorrection': 'SHIFT',
    'maintenance.maintenanceticket': 'MAINTENANCE', 'maintenance.ticketpart': 'MAINTENANCE',
    'rentals.rental': 'RENTAL', 'rentals.equipment': 'RENTAL',
    'accounting.fiscalyearclose': 'CLOSING',
}

# where a document's branch is, tried in order (the first set one)
BRANCH_PATHS = ('branch_id', 'warehouse.branch_id', 'treasury.branch_id', 'from_treasury.branch_id',
                'to_treasury.branch_id', 'pos_session.branch_id', 'session.branch_id', 'ticket.branch_id',
                'asset.branch_id', 'loan.branch_id', 'rep.employee.branch_id', 'employee.branch_id',
                'invoice.branch_id')


class UnresolvedEntrySource(ValidationError):
    """An application entry whose document is not known (strict mode: the tests)."""


def _walk(obj, path):
    for part in path.split('.'):
        if obj is None:
            return None
        try:
            obj = getattr(obj, part)
        except Exception:                       # a missing relation (DoesNotExist) or no such field
            return None
    return obj


def _expense_branch(expense):
    if expense.branch_id:
        return expense.branch_id
    from .models import Treasury
    return Treasury.objects.filter(account_id=expense.payment_account_id).values_list('branch_id', flat=True).first()


def document_source(document):
    """(source_type, branch id) of a document, or (OTHER, None) for a model with no type."""
    kind = TYPES.get(document._meta.label_lower)
    if kind is None:
        return OTHER, None
    kind = kind(document) if callable(kind) else kind
    if document._meta.label_lower == 'accounting.expense':
        return kind, _expense_branch(document)
    for path in BRANCH_PATHS:
        branch = _walk(document, path)
        if branch:
            return kind, branch
    return kind, None


def linked_document(entry):
    """The document the entry is linked to: its generic link, else one pointing at it."""
    if entry.content_type_id and entry.object_id:
        document = entry.source_document
        if document is not None:
            return document
    for name in ('voucher', 'expense_doc', 'payroll'):
        document = _walk(entry, name)
        if document is not None:
            return document
    if entry.pk:
        from django.db.models import Q
        from .models import Cheque
        cheque = Cheque.objects.filter(
            Q(entry_receive_issue=entry) | Q(entry_deposit=entry) | Q(entry_clearance=entry) | Q(entry_bounce=entry)
            | Q(entry_endorse=entry) | Q(entry_represent=entry)).first()
        if cheque is not None:
            return cheque
        from apps.tenant.invoicing.models import RepCashHandover
        handover = RepCashHandover.objects.filter(journal_entry=entry).first()
        if handover is not None:
            return handover
    return None


def resolve_source(entry, document=None):
    """(source_type, branch id) of ``entry`` — see the module's docstring."""
    if entry.reversal_of_id:
        original = entry.reversal_of
        if original.source_type:
            return original.source_type, original.branch_id
        return resolve_source(original)
    document = document if document is not None else linked_document(entry)
    if document is None:
        return OTHER, None
    return document_source(document)


def manual_branch(user):
    """A manual entry's branch: its maker's, when the maker is held to a branch."""
    from apps.tenant.core.access import get_employee, is_tenant_admin
    if user is None or not getattr(user, 'pk', None) or is_tenant_admin(user):
        return None
    employee = get_employee(user)
    return employee.branch_id if employee is not None else None


# --- the guard -----------------------------------------------------------------------------------------------------
_PLUMBING = (os.path.join('accounting', 'models.py'), os.path.join('accounting', 'posting.py'),
             os.path.join('accounting', 'entry_source.py'))


def _strict():
    return bool(getattr(settings, 'ENTRY_SOURCE_STRICT', False) or getattr(settings, 'TESTING', False))


def _called_from_a_test():
    """The project code that asked for the posting (past the posting plumbing, and past Python's and Django's own
    frames — a decorator, a transaction) is a test's own: a test's sample entry."""
    apps_dir = os.path.normcase(os.path.join(str(settings.BASE_DIR), 'apps') + os.sep)
    frame = sys._getframe(1)
    while frame is not None:
        name = os.path.normpath(frame.f_code.co_filename)
        if os.path.normcase(name).startswith(apps_dir) and not name.endswith(_PLUMBING):
            base = os.path.basename(name)
            return (f'{os.sep}tests{os.sep}' in name or base.startswith('test') or base == 'tests.py'
                    or base == 'factories.py')
        frame = frame.f_back
    return False


def check_resolved(entry, source_type, document=None):
    """Strict mode: an application entry must know its document."""
    if source_type != OTHER or entry.reversal_of_id or not _strict() or _called_from_a_test():
        return                                   # a reversal is its original's, whatever that was
    what = document._meta.label_lower if document is not None else 'من غير مستند'
    raise UnresolvedEntrySource(f'القيد {entry.reference} اترحّل ومستنده مش معروف ({what}) — '
                                'ابعت المستند لـ post() أو ضيف نوعه في accounting/entry_source.py.')
