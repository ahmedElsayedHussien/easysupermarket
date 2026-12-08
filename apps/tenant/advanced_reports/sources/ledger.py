"""The accounting sources — read only, from POSTED journal lines (JournalItem), the same rows as the trial balance.

journal_lines: every posted line on its entry's date. The fiscal-year closing entries and their reversals are left
out unless «اعرض قيود الإقفال» is on (the income statement's rule, accounting.statements).

account_balances: a picture on one date ('as_of'): every posted line up to it — the trial balance's closing
balance (closing entries included, like the trial balance and the balance sheet).

cash_movements: the posted lines on the accounts of the money boxes (a Treasury — cash or bank —, a BankAccount, an
EWallet): debit = received, credit = paid — the treasury statement's own rows.

A journal entry carries no branch / partner / document type of its own: they are read from the document that
made it (an invoice through its generic link, a voucher, a cheque, a rep's hand-over …), in SQL — one grouped
query whatever the rows."""
from dataclasses import dataclass

from django.db.models import (Case, CharField, Count, Exists, F, IntegerField, OuterRef, Q, Subquery, Value,
                              When)
from django.db.models.functions import Coalesce, Concat
from django.urls import reverse
from django.utils.functional import cached_property

from ..engine import dimensions as dims
from ..engine.datasets import Attribute, Dataset, Dimension, Lookup, Measure, Option
from ..engine.expressions import plain_sum, signed_sum

ACCOUNTING_PERMISSION = 'core.view_accounting_reports'
ACCOUNTS = 'الحسابات'
MONEY = 'الخزن والشيكات'

ACCOUNT_TYPES = {'ASSET': 'أصول', 'LIABILITY': 'خصوم', 'EQUITY': 'حقوق ملكية', 'REVENUE': 'إيرادات',
                 'EXPENSE': 'مصروفات'}
CREDIT_TYPES = ('LIABILITY', 'EQUITY', 'REVENUE')            # their normal balance is a credit
NATURES = {'DEBIT': 'مدين', 'CREDIT': 'دائن'}
DOCUMENT_TYPES = {
    'INV_SALE': 'فاتورة بيع', 'INV_PURCHASE': 'فاتورة شراء', 'INV_RETURN_SALE': 'مرتجع بيع',
    'INV_RETURN_PURCHASE': 'مرتجع شراء', 'INV_SERVICE': 'فاتورة خدمة', 'INV_RETURN_SERVICE': 'إشعار دائن خدمة',
    'VCH_RECEIPT': 'سند قبض', 'VCH_PAYMENT': 'سند صرف', 'CHEQUE': 'شيك', 'HANDOVER': 'توريد نقدية مندوب',
    'TRANSFER': 'تحويل بين الخزن', 'EXPENSE': 'مصروف', 'PAYROLL': 'مرتبات', 'STOCK_ADJ': 'تسوية مخزون',
    'OPENING': 'أرصدة افتتاحية', 'CLOSING': 'إقفال سنة', 'MANUAL': 'قيد يدوي', 'REVERSAL': 'قيد عكسي',
    'OTHER': 'أخرى',
}
BOX_KINDS = {'CASH': 'خزنة', 'BANK': 'بنك', 'WALLET': 'محفظة'}


# --- the document behind an entry -----------------------------------------------------------------------------
def closing_entries():
    from apps.tenant.accounting.models import FiscalYearClose
    return FiscalYearClose.objects.exclude(closing_entry=None).values('closing_entry_id')


def is_closing():
    """A fiscal-year closing entry, or the reversal of one (statements._items(without_closing=True))."""
    ids = closing_entries()
    return Q(entry_id__in=ids) | Q(entry__reversal_of_id__in=ids)


def _is_invoice():
    return Q(entry__content_type__app_label='invoicing', entry__content_type__model='invoice')


def _invoice(field):
    from apps.tenant.invoicing.models import Invoice
    return Subquery(Invoice.objects.filter(pk=OuterRef('entry__object_id')).values(field)[:1])


def _of_invoice(field, output):
    return Case(When(_is_invoice(), then=_invoice(field)), default=Value(None), output_field=output)


def _cheques_of_entry():
    from apps.tenant.accounting.models import Cheque
    e = OuterRef('entry_id')
    return Cheque.objects.filter(Q(entry_receive_issue_id=e) | Q(entry_deposit_id=e) | Q(entry_clearance_id=e)
                                 | Q(entry_bounce_id=e) | Q(entry_endorse_id=e) | Q(entry_represent_id=e))


def _handovers_of_entry():
    from apps.tenant.invoicing.models import RepCashHandover
    return RepCashHandover.objects.filter(journal_entry_id=OuterRef('entry_id'))


def document_type():
    """The kind of document that made the line's entry (DOCUMENT_TYPES)."""
    return Case(
        When(is_closing(), then=Value('CLOSING')),
        When(_is_invoice(), then=Concat(Value('INV_'), _invoice('invoice_type'), output_field=CharField())),
        When(entry__voucher__isnull=False,
             then=Concat(Value('VCH_'), F('entry__voucher__voucher_type'), output_field=CharField())),
        When(Exists(_cheques_of_entry()), then=Value('CHEQUE')),
        When(Exists(_handovers_of_entry()), then=Value('HANDOVER')),
        When(entry__reference__startswith='TRF-', then=Value('TRANSFER')),
        When(entry__expense_doc__isnull=False, then=Value('EXPENSE')),
        When(entry__payroll__isnull=False, then=Value('PAYROLL')),
        When(entry__content_type__model='stockadjustment', then=Value('STOCK_ADJ')),
        When(Q(entry__content_type__app_label='inventory', entry__content_type__model='product')
             | Q(entry__reference__startswith='OPN-') | Q(entry__reference__startswith='OPENING'),
             then=Value('OPENING')),
        When(entry__reversal_of__isnull=False, then=Value('REVERSAL')),
        When(entry__reference__startswith='JE-MANUAL', then=Value('MANUAL')),
        default=Value('OTHER'), output_field=CharField())


def _document_partner(field, output):
    """The partner of the entry's document: the invoice's, the voucher's, the cheque's."""
    return Coalesce(_of_invoice(f'partner__{field}' if field != 'id' else 'partner_id', output),
                    F('entry__voucher__partner_id' if field == 'id' else f'entry__voucher__partner__{field}'),
                    Subquery(_cheques_of_entry().values('partner_id' if field == 'id' else f'partner__{field}')[:1]),
                    output_field=output)


def _document_branch(field, output):
    return Coalesce(_of_invoice('branch_id' if field == 'id' else f'branch__{field}', output),
                    F('entry__voucher__branch_id' if field == 'id' else f'entry__voucher__branch__{field}'),
                    output_field=output)


def _entry_link(value):
    return reverse('accounting:journal_detail', args=[value]) if value else ''


def _username(value):
    from apps.tenant.core.usernames import display_username
    return display_username(value) if value else '—'


def document_dimensions():
    """The dimensions read from the entry and its document — the same for journal lines and cash movements."""
    return {
        'document_type': Dimension('نوع المستند', document_type(), kind='text', choices=DOCUMENT_TYPES),
        'partner': Dimension('الطرف', _document_partner('id', IntegerField()),
                             _document_partner('name', CharField()), empty_label='من غير طرف',
                             lookup=Lookup('partners.Partner', 'name', ('name', 'phone'))),
        'user': Dimension('المستخدم (اللي رحّل)', Coalesce(F('entry__posted_by_id'), F('entry__created_by_id')),
                          Coalesce(F('entry__posted_by__username'), F('entry__created_by__username')),
                          label_fn=_username,
                          lookup=Lookup('auth.User', 'username', ('username', 'first_name', 'last_name'),
                                        small=True, extra={'is_active': True})),
        'entry': Dimension('القيد', 'entry_id', 'entry__reference', drill_filter='entry_id', link=_entry_link,
                           order=('entry__date', 'entry_id'),
                           attributes={
                               'date': Attribute('التاريخ', 'entry__date', 'date'),
                               'description': Attribute('البيان', 'entry__description'),
                               'document_type': Attribute('نوع المستند', document_type(), choices=DOCUMENT_TYPES),
                           }),
    }


# --- the accounts ------------------------------------------------------------------------------------------------
def _nature():
    return Case(When(account__account_type__in=CREDIT_TYPES, then=Value('CREDIT')), default=Value('DEBIT'),
                output_field=CharField())


def account_dimensions():
    from apps.tenant.accounting.models import Account
    top = Account.objects.filter(tree_id=OuterRef('account__tree_id'), level=1, lft__lte=OuterRef('account__lft'),
                                 rght__gte=OuterRef('account__rght'))
    return {
        'account': Dimension('الحساب', 'account_id',
                             Concat(F('account__code'), Value(' - '), F('account__name'), output_field=CharField()),
                             drill_filter='account_id', order=('account__code',),
                             lookup=Lookup('accounting.Account', 'name', ('name', 'code')),
                             attributes={
                                 'code': Attribute('الكود', 'account__code'),
                                 'type': Attribute('النوع', 'account__account_type', choices=ACCOUNT_TYPES),
                                 'nature': Attribute('الطبيعة', _nature(), choices=NATURES),
                             }),
        'parent_account': Dimension('الحساب الرئيسي', Subquery(top.values('pk')[:1]),
                                    Subquery(top.annotate(t=Concat(F('code'), Value(' - '), F('name'),
                                                                   output_field=CharField())).values('t')[:1]),
                                    empty_label='حساب جذر',
                                    lookup=Lookup('accounting.Account', 'name', ('name', 'code'), small=True,
                                                  extra={'level': 1})),
        'account_type': Dimension('نوع الحساب', 'account__account_type', drill_filter='account__account_type',
                                  kind='text', choices=ACCOUNT_TYPES),
    }


LEDGER_MEASURES = {
    'debit': Measure('مدين', lambda: plain_sum(F('debit'))),
    'credit': Measure('دائن', lambda: plain_sum(F('credit'))),
    'net': Measure('الصافي (مدين − دائن)', lambda: plain_sum(F('debit') - F('credit'))),
    'net_by_nature': Measure('الصافي بطبيعة الحساب', lambda: signed_sum(F('debit') - F('credit'),
                                                                        Q(account__account_type__in=CREDIT_TYPES))),
    'entries': Measure('عدد القيود', lambda: Count('entry_id', distinct=True), 'count'),
}


def _posted_lines(request, allowed):
    """The posted journal lines — company-wide figures: none for a branch-restricted user (the general ledger's
    rule, BranchRestrictedDenyMixin)."""
    from apps.tenant.accounting.models import JournalEntry, JournalItem
    from apps.tenant.core.access import is_branch_restricted
    qs = JournalItem.objects.filter(entry__status=JournalEntry.POSTED)
    return qs if allowed and not is_branch_restricted(request) else qs.none()


class JournalLines(Dataset):
    key = 'journal_lines'
    label = 'سطور القيود'
    section = ACCOUNTS
    permission = ACCOUNTING_PERMISSION
    date_field = 'entry__date'
    search_fields = ('entry__reference', 'entry__description', 'description', 'account__name', 'account__code')
    default_dims = ('account_type',)
    default_measures = ('debit', 'credit', 'net', 'entries')
    drill_end = 'entry'
    measures = LEDGER_MEASURES
    ratios = {}
    options = {'closing': Option('اعرض قيود الإقفال', is_closing)}

    def base_queryset(self, request):
        return _posted_lines(request, self.allowed(request.user))

    @cached_property
    def dimensions(self):
        return {
            **dims.dates('entry__date'),
            **account_dimensions(),
            'branch': Dimension('الفرع', _document_branch('id', IntegerField()),
                                _document_branch('name', CharField()), empty_label='من غير فرع',
                                lookup=Lookup('core.Branch', 'name', small=True)),
            **document_dimensions(),
        }


class AccountBalances(Dataset):
    key = 'account_balances'
    label = 'أرصدة الحسابات'
    section = ACCOUNTS
    permission = ACCOUNTING_PERMISSION
    date_mode = 'as_of'
    default_period = 'today'
    date_field = 'entry__date'
    search_fields = ('account__name', 'account__code')
    default_dims = ('parent_account',)
    default_measures = ('debit', 'credit', 'net_by_nature')
    drill_end = 'entry'
    measures = LEDGER_MEASURES
    ratios = {}

    def base_queryset(self, request):
        return _posted_lines(request, self.allowed(request.user))

    def source(self, request, date_from, date_to):
        """Every posted line up to the end of the date — the trial balance's closing balance."""
        return self.base_queryset(request).filter(entry__date__lte=date_to), self.measures

    @cached_property
    def dimensions(self):
        return {
            **account_dimensions(),
            'branch': Dimension('الفرع', _document_branch('id', IntegerField()),
                                _document_branch('name', CharField()), empty_label='من غير فرع',
                                lookup=Lookup('core.Branch', 'name', small=True)),
            **document_dimensions(),
        }


# --- the money boxes ---------------------------------------------------------------------------------------------
def box_accounts(request, field='account_id'):
    """Q (on ``field``) of the money boxes' accounts the request may see: its branch's treasuries; the company-wide
    bank accounts and wallets for an unrestricted user only (the treasury statement's rule)."""
    from apps.tenant.accounting.models import BankAccount, EWallet, Treasury
    from apps.tenant.core.access import filter_by_branch, is_branch_restricted
    q = Q(**{f'{field}__in': filter_by_branch(Treasury.objects.exclude(account=None), request, 'branch')
             .values('account_id')})
    if not is_branch_restricted(request):
        q |= Q(**{f'{field}__in': BankAccount.objects.exclude(account=None).values('account_id')})
        q |= Q(**{f'{field}__in': EWallet.objects.exclude(account=None).values('account_id')})
    return q


@dataclass(frozen=True)
class BoxLookup(Lookup):
    """The money boxes (their accounts) the user may see."""

    def queryset(self, request):
        from apps.tenant.accounting.models import Account
        if request is None:
            return Account.objects.none()
        return Account.objects.filter(box_accounts(request, 'pk'))


def _boxes():
    from apps.tenant.accounting.models import BankAccount, EWallet, Treasury
    a = OuterRef('account_id')
    return Treasury.objects.filter(account_id=a), BankAccount.objects.filter(account_id=a), \
        EWallet.objects.filter(account_id=a)


def box_dimensions():
    from apps.tenant.invoicing.models import SalesRep
    treasury, bank, wallet = _boxes()
    kind = Case(When(Exists(treasury.filter(treasury_type='BANK')), then=Value('BANK')),
                When(Exists(treasury), then=Value('CASH')), When(Exists(bank), then=Value('BANK')),
                When(Exists(wallet), then=Value('WALLET')), default=Value(None), output_field=CharField())
    name = Coalesce(Subquery(treasury.values('name')[:1]), Subquery(bank.values('name')[:1]),
                    Subquery(wallet.values('name')[:1]), F('account__name'), output_field=CharField())
    rep_box = SalesRep.objects.filter(treasury__account_id=OuterRef('account_id'))
    handover = _handovers_of_entry()
    return {
        'treasury': Dimension('الخزنة', 'account_id', name, drill_filter='account_id',
                              lookup=BoxLookup('accounting.Account', 'name', ('name', 'code'), small=True),
                              attributes={
                                  'kind': Attribute('النوع', kind, choices=BOX_KINDS),
                                  'branch': Attribute('الفرع', Subquery(treasury.values('branch__name')[:1])),
                              }),
        'treasury_kind': Dimension('نوع الخزنة', kind, kind='text', choices=BOX_KINDS),
        'branch': Dimension('الفرع', Subquery(treasury.values('branch_id')[:1]),
                            Subquery(treasury.values('branch__name')[:1]), empty_label='على مستوى الشركة',
                            lookup=Lookup('core.Branch', 'name', small=True, branch_field='pk')),
        # a rep's own box (his collections), else the invoice's rep, else the rep of a hand-over
        'sales_rep': Dimension('المندوب',
                               Coalesce(Subquery(rep_box.values('pk')[:1]),
                                        _of_invoice('sales_rep_id', IntegerField()),
                                        Subquery(handover.values('rep_id')[:1]), output_field=IntegerField()),
                               Coalesce(Subquery(rep_box.values('employee__user__username')[:1]),
                                        _of_invoice('sales_rep__employee__user__username', CharField()),
                                        Subquery(handover.values('rep__employee__user__username')[:1]),
                                        output_field=CharField()),
                               label_fn=_username, empty_label='من غير مندوب',
                               lookup=Lookup('invoicing.SalesRep', 'employee__user__username',
                                             ('employee__user__username',), small=True)),
    }


class CashMovements(Dataset):
    key = 'cash_movements'
    label = 'حركة الخزن والبنوك'
    section = MONEY
    permission = ACCOUNTING_PERMISSION
    date_field = 'entry__date'
    search_fields = ('entry__reference', 'entry__description', 'description')
    default_dims = ('treasury',)
    default_measures = ('received', 'paid', 'net', 'movements')
    drill_end = 'entry'
    measures = {
        'received': Measure('المقبوض', lambda: plain_sum(F('debit'))),
        'paid': Measure('المدفوع', lambda: plain_sum(F('credit'))),
        'net': Measure('الصافي', lambda: plain_sum(F('debit') - F('credit'))),
        'movements': Measure('عدد الحركات', lambda: Count('id'), 'count'),
    }
    ratios = {}

    def base_queryset(self, request):
        from apps.tenant.accounting.models import JournalEntry, JournalItem
        qs = JournalItem.objects.filter(entry__status=JournalEntry.POSTED).filter(box_accounts(request))
        return qs if self.allowed(request.user) else qs.none()

    @cached_property
    def dimensions(self):
        doc = document_dimensions()
        return {
            **dims.dates('entry__date'),
            **box_dimensions(),
            'document_type': doc['document_type'], 'partner': doc['partner'], 'user': doc['user'],
            'entry': doc['entry'],
        }
