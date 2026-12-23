"""
متبقي كل فاتورة آجلة، والتسويات (ربط المستندات بالفواتير) — the one place.

For a partner and a kind (SALE = what customers owe us, PURCHASE = what we owe suppliers):

  the invoices   a kind's documents: SALE = the sales and the service invoices (SERVICE: maintenance tickets, rentals),
                 its returns RETURN_SALE and RETURN_SERVICE (INVOICE_TYPES_OF / RETURN_TYPES_OF — every reading)
  credit part    CREDIT invoice: its total · SPLIT invoice: its paid_credit
  remaining      credit part - what its posted linked returns closed on it (Invoice.closed_on_parent)
                 - the net of its settlement movements (DocumentAllocation) from live sources
  a linked return closes on its own invoice min(its credit part, what was left on the invoice when it was posted) —
                 close_on_parent writes that figure once, every reading uses it; the excess is on account
  on account     «تحت الحساب»: the unallocated part of the partner's posted vouchers, of his live cheques (received /
                 issued and not bounced or cancelled) and of his posted returns — a return without an invoice with
                 its whole credit part, a linked one with its excess only
  not on invoices  the rest of his balance (opening balance, manual entries…)

  open on invoices - on account + not on invoices = the partner's statement balance.

Nothing closes an invoice by itself: only a linked return or a settlement (allocate). A settlement is undone by a
negative movement with its reason (unallocate). Both are logged (who, when) in the movements and the audit log.
Everything is computed with a few grouped queries for any number of partners.
"""
import datetime
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Case, DateField, DecimalField, ExpressionWrapper, F, OuterRef, Q, Subquery, Sum, Value, When
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from apps.tenant.core.money import money

ZERO = Decimal('0')
MONEY = DecimalField(max_digits=18, decimal_places=2)
KINDS = ('SALE', 'PURCHASE')
INVOICE_TYPES_OF = {'SALE': ('SALE', 'SERVICE'), 'PURCHASE': ('PURCHASE',)}
RETURN_TYPES_OF = {'SALE': ('RETURN_SALE', 'RETURN_SERVICE'), 'PURCHASE': ('RETURN_PURCHASE',)}
KIND_OF_INVOICE = {t: k for k, types in INVOICE_TYPES_OF.items() for t in types}
KIND_OF_RETURN = {t: k for k, types in RETURN_TYPES_OF.items() for t in types}
KIND_OF_VOUCHER = {'RECEIPT': 'SALE', 'PAYMENT': 'PURCHASE'}
VOUCHER_OF_KIND = {v: k for k, v in KIND_OF_VOUCHER.items()}
KIND_OF_CHEQUE = {'RECEIVABLE': 'SALE', 'PAYABLE': 'PURCHASE'}
CHEQUE_OF_KIND = {v: k for k, v in KIND_OF_CHEQUE.items()}

STATUS_OPEN, STATUS_PARTIAL, STATUS_FULL = 'OPEN', 'PARTIAL', 'FULL'
STATUS_LABELS = {STATUS_OPEN: 'مفتوحة', STATUS_PARTIAL: 'متسوّاة جزئيًا', STATUS_FULL: 'متسوّاة بالكامل'}

CLOSED_PERIOD_MSG = 'المستند في فترة مقفولة — التسوية / الفك هيغيّر أعمار الديون والاستحقاقات للفترة دي'


def _credit_part(prefix=''):
    return Case(When(**{f'{prefix}payment_type': 'CREDIT'}, then=F(f'{prefix}total_amount')),
                When(**{f'{prefix}payment_type': 'SPLIT'}, then=F(f'{prefix}paid_credit')),
                default=Value(ZERO), output_field=MONEY)


def credit_of(invoice):
    if invoice.payment_type == 'CREDIT':
        return money(invoice.total_amount or ZERO)
    if invoice.payment_type == 'SPLIT':
        return money(invoice.paid_credit or ZERO)
    return ZERO


def _live_cheque_q(prefix=''):
    """A cheque whose money stands on the partner's account: received and not bounced / cancelled, or issued and not
    cancelled (accounting.models.Cheque)."""
    return Q(**{f'{prefix}entry_receive_issue__isnull': False}) & (
        Q(**{f'{prefix}cheque_type': 'RECEIVABLE', f'{prefix}status__in': ('UNDER_COLLECTION', 'IN_PORTFOLIO', 'COLLECTED')})
        | Q(**{f'{prefix}cheque_type': 'PAYABLE', f'{prefix}status__in': ('ISSUED', 'CLEARED')}))


def _cheque_dated_q(as_of, prefix=''):
    """On the account by ``as_of``: from its re-presentation when it was re-presented, else from its receipt / issue."""
    return (Q(**{f'{prefix}entry_represent__date__lte': as_of})
            | Q(**{f'{prefix}entry_represent__isnull': True, f'{prefix}received_date__lte': as_of}))


def cheque_branch_q(branch_ids, prefix=''):
    """The cheques of these branches: a received one by its treasury, an issued one by the bank account it is drawn on.
    None of the two / a bank without a branch = outside every branch-limited reading."""
    ids = list(branch_ids)
    return (Q(**{f'{prefix}cheque_type': 'RECEIVABLE', f'{prefix}treasury__branch_id__in': ids})
            | Q(**{f'{prefix}cheque_type': 'PAYABLE', f'{prefix}bank_account__branch_id__in': ids}))


def cheque_branch(cheque):
    """The branch of a cheque — the same rule as cheque_branch_q."""
    holder = cheque.bank_account if cheque.cheque_type == 'PAYABLE' else cheque.treasury
    return holder.branch if holder is not None else None


def scope_cheques(qs, user):
    """``qs`` (Cheque) limited to what this user may see or act on — the one rule of every cheque screen, report, alert
    and attachment: admins every cheque, a branch user his branch's (cheque_branch_q), without a branch none."""
    from apps.tenant.core.access import get_employee, is_tenant_admin
    if is_tenant_admin(user):
        return qs
    employee = get_employee(user)
    if employee is None or not employee.branch_id:
        return qs.none()
    return qs.filter(cheque_branch_q([employee.branch_id]))


def cheque_date(cheque):
    return cheque.entry_represent.date if cheque.entry_represent_id else cheque.received_date


def _live_source_q():
    """movements whose source still stands: a posted voucher / a posted return / a live cheque."""
    return (Q(voucher__status='POSTED') | Q(source_invoice__status='POSTED')
            | (Q(cheque__isnull=False) & _live_cheque_q('cheque__')))


def _source_dated_q(as_of):
    return (Q(voucher__date__lte=as_of) | Q(source_invoice__date__lte=as_of)
            | (Q(cheque__isnull=False) & _cheque_dated_q(as_of, 'cheque__')))


def excess_of(return_invoice):
    """What a return has to settle with: its credit part less what it closed on its own invoice."""
    return credit_of(return_invoice) - money(return_invoice.closed_on_parent or ZERO)


def close_on_parent(return_invoice):
    """The one writer of Invoice.closed_on_parent: when a linked return is posted (or its payment changes), it closes
    on its invoice min(its credit part, what is left on it now, after the returns and settlements before it). The
    invoice is locked. The excess stays on account, from the return itself."""
    from apps.tenant.invoicing.models import Invoice
    closed = ZERO
    if return_invoice.parent_invoice_id and return_invoice.invoice_type in KIND_OF_RETURN:
        parent = Invoice.objects.select_for_update(of=('self',)).get(pk=return_invoice.parent_invoice_id)
        if parent.partner_id == return_invoice.partner_id and parent.status == Invoice.POSTED:
            others = (parent.return_invoices.filter(status=Invoice.POSTED).exclude(pk=return_invoice.pk)
                      .aggregate(s=Sum('closed_on_parent'))['s'] or ZERO)
            left = credit_of(parent) - others - settled_total(parent)
            closed = max(min(credit_of(return_invoice), left), ZERO)
    if closed != (return_invoice.closed_on_parent or ZERO):
        return_invoice.closed_on_parent = closed
        return_invoice.save(update_fields=['closed_on_parent'])
    return closed


def status_of(credit, outstanding):
    if outstanding <= 0:
        return STATUS_FULL
    return STATUS_PARTIAL if outstanding < credit else STATUS_OPEN


# ---------------------------------------------------------------------------------------------------- reading
def open_invoices(partners, kind, as_of=None, include_closed=False, invoice_ids=None):
    """{partner_id: {'partner', 'rows', 'balance', 'open_total', 'on_account', 'not_on_invoices'}}.

    rows (oldest first): invoice, credit, returned, allocated, paid, outstanding, due, days_overdue, status,
    status_label. Only the open ones unless ``include_closed``.
    ``as_of``: as it stood at the end of that day — invoices, returns and settling documents dated up to it, the
    partner's balance at the end of it, days overdue counted to it.
    balance = open_total - on_account + not_on_invoices (the statement balance, this side)."""
    from apps.tenant.invoicing.models import Invoice
    from apps.tenant.partners.models import Partner
    from apps.tenant.partners.services import batch_get_partners_balances
    from .models import DocumentAllocation

    partners = list(partners)
    if not partners:
        return {}
    today = as_of or timezone.localdate()
    returned = Invoice.objects.filter(parent_invoice=OuterRef('pk'), status=Invoice.POSTED,
                                      invoice_type__in=RETURN_TYPES_OF[kind])
    if as_of is not None:
        returned = returned.filter(date__lte=as_of)
    returned_sq = returned.order_by().values('parent_invoice').annotate(s=Sum('closed_on_parent')).values('s')
    allocs = DocumentAllocation.objects.filter(_live_source_q(), invoice=OuterRef('pk'))
    if as_of is not None:
        allocs = allocs.filter(_source_dated_q(as_of))
    alloc_sq = allocs.order_by().values('invoice').annotate(s=Sum('amount')).values('s')
    invoices = Invoice.objects.filter(partner__in=partners, status=Invoice.POSTED, invoice_type__in=INVOICE_TYPES_OF[kind])
    if as_of is not None:
        invoices = invoices.filter(date__lte=as_of)
    if invoice_ids is not None:
        invoices = invoices.filter(pk__in=list(invoice_ids))
    invoices = (invoices.select_related('partner', 'branch', 'sales_rep')
                .annotate(credit=_credit_part(),
                          returned=Coalesce(Subquery(returned_sq, output_field=MONEY), Value(ZERO), output_field=MONEY),
                          allocated=Coalesce(Subquery(alloc_sq, output_field=MONEY), Value(ZERO), output_field=MONEY))
                .filter(credit__gt=0).order_by('date', 'id'))
    by_partner = {}
    for inv in invoices:
        by_partner.setdefault(inv.partner_id, []).append(inv)

    balances = batch_get_partners_balances(partner_qs=Partner.objects.filter(pk__in=[p.pk for p in partners]),
                                           as_of=as_of)
    on_account = on_account_map([p.pk for p in partners], kind, as_of=as_of)
    out = {}
    for p in partners:
        final = (balances.get(p.pk) or {}).get('final_balance') or ZERO
        side = final if kind == 'SALE' else -final                 # what is owed on this side
        rows = []
        for inv in by_partner.get(p.pk, []):
            remaining = max(inv.credit - inv.returned - inv.allocated, ZERO)
            due = inv.due_date or inv.date
            status = status_of(inv.credit - inv.returned, remaining)
            rows.append({'invoice': inv, 'credit': inv.credit, 'returned': inv.returned, 'allocated': inv.allocated,
                         'paid': inv.allocated, 'outstanding': remaining, 'due': due,
                         'days_overdue': max((today - due).days, 0) if remaining > 0 else 0,
                         'status': status, 'status_label': STATUS_LABELS[status]})
        open_rows = [r for r in rows if r['outstanding'] > 0]
        open_total = sum((r['outstanding'] for r in open_rows), ZERO)
        acc = on_account.get(p.pk, ZERO)
        out[p.pk] = {'partner': p, 'rows': rows if include_closed else open_rows, 'balance': side,
                     'open_total': open_total, 'on_account': acc,
                     'not_on_invoices': side - open_total + acc}
    return out


def annotate_settlement(qs, as_of=None):
    """Invoices with the same figures as open_invoices, in the database (for lists, filters and sorting; ``as_of`` as
    there): s_credit, s_returned, s_paid (net settlements from live sources), s_remaining, s_status ('' when the
    invoice is not a posted credit sale / service / purchase)."""
    from apps.tenant.invoicing.models import Invoice
    from .models import DocumentAllocation
    returned = Invoice.objects.filter(parent_invoice=OuterRef('pk'), status=Invoice.POSTED,
                                      invoice_type__in=list(KIND_OF_RETURN))
    allocs = DocumentAllocation.objects.filter(_live_source_q(), invoice=OuterRef('pk'))
    if as_of is not None:
        returned, allocs = returned.filter(date__lte=as_of), allocs.filter(_source_dated_q(as_of))
    returned_sq = returned.order_by().values('parent_invoice').annotate(s=Sum('closed_on_parent')).values('s')
    alloc_sq = allocs.order_by().values('invoice').annotate(s=Sum('amount')).values('s')
    qs = qs.annotate(
        s_credit=_credit_part(),
        s_returned=Coalesce(Subquery(returned_sq, output_field=MONEY), Value(ZERO), output_field=MONEY),
        s_paid=Coalesce(Subquery(alloc_sq, output_field=MONEY), Value(ZERO), output_field=MONEY),
    ).annotate(s_left=F('s_credit') - F('s_returned') - F('s_paid'))
    eligible = Q(status='POSTED', invoice_type__in=list(KIND_OF_INVOICE), s_credit__gt=0)
    from django.db.models import CharField
    return qs.annotate(
        s_remaining=Case(When(s_left__gt=0, then=F('s_left')), default=Value(ZERO), output_field=MONEY),
        s_status=Case(When(~eligible, then=Value('')),
                      When(s_left__lte=0, then=Value(STATUS_FULL)),
                      When(s_left__lt=F('s_credit') - F('s_returned'), then=Value(STATUS_PARTIAL)),
                      default=Value(STATUS_OPEN), output_field=CharField()),
    )


def invoice_state(invoice):
    """One posted credit invoice: {credit, returned, paid, outstanding, status, status_label, due, days_overdue}
    from open_invoices itself (None when it has no credit part)."""
    kind = KIND_OF_INVOICE.get(invoice.invoice_type)
    if kind is None or invoice.partner_id is None or invoice.status != 'POSTED' or credit_of(invoice) <= 0:
        return None
    data = open_invoices([invoice.partner], kind, include_closed=True, invoice_ids=[invoice.pk])[invoice.partner_id]
    return next((r for r in data['rows'] if r['invoice'].pk == invoice.pk), None)


def _unallocated_querysets(kinds, partner_ids=None, as_of=None, branch_ids=None, treasury_ids=None):
    """(vouchers, cheques, returns) not all settled, each with ``left``, its money still «تحت الحساب» — the one
    definition, read by unallocated_sources (a list) and debt_annotations (in the database)."""
    from apps.tenant.invoicing.models import Invoice
    from .models import Cheque, DocumentAllocation, Voucher
    net_v = (DocumentAllocation.objects.filter(voucher=OuterRef('pk')).order_by().values('voucher')
             .annotate(s=Sum('amount')).values('s'))
    net_r = (DocumentAllocation.objects.filter(source_invoice=OuterRef('pk')).order_by().values('source_invoice')
             .annotate(s=Sum('amount')).values('s'))
    vouchers = Voucher.objects.filter(status=Voucher.POSTED, partner__isnull=False,
                                      voucher_type__in=[VOUCHER_OF_KIND[k] for k in kinds])
    returns = Invoice.objects.filter(status=Invoice.POSTED, partner__isnull=False,
                                     invoice_type__in=[t for k in kinds for t in RETURN_TYPES_OF[k]])
    net_c = (DocumentAllocation.objects.filter(cheque=OuterRef('pk')).order_by().values('cheque')
             .annotate(s=Sum('amount')).values('s'))
    cheques = Cheque.objects.filter(_live_cheque_q(), cheque_type__in=[CHEQUE_OF_KIND[k] for k in kinds])
    if partner_ids is not None:
        vouchers = vouchers.filter(partner_id__in=list(partner_ids))
        returns = returns.filter(partner_id__in=list(partner_ids))
        cheques = cheques.filter(partner_id__in=list(partner_ids))
    if as_of is not None:
        cheques = cheques.filter(_cheque_dated_q(as_of))
        vouchers = vouchers.filter(date__lte=as_of)
        returns = returns.filter(date__lte=as_of)
    if branch_ids is not None:
        vouchers = vouchers.filter(branch_id__in=list(branch_ids))
        returns = returns.filter(branch_id__in=list(branch_ids))
        cheques = cheques.filter(cheque_branch_q(branch_ids))
    if treasury_ids is not None:
        vouchers = vouchers.filter(treasury_id__in=list(treasury_ids))
        returns, cheques = returns.none(), cheques.none()
    vouchers = vouchers.annotate(net=Coalesce(Subquery(net_v, output_field=MONEY), Value(ZERO), output_field=MONEY),
                                 left=F('amount') - F('net')).filter(left__gt=0)
    cheques = (cheques.annotate(net=Coalesce(Subquery(net_c, output_field=MONEY), Value(ZERO), output_field=MONEY))
               .annotate(left=F('amount') - F('net')).filter(left__gt=0))
    returns = (returns.annotate(credit=ExpressionWrapper(_credit_part() - F('closed_on_parent'), output_field=MONEY),
                                net=Coalesce(Subquery(net_r, output_field=MONEY), Value(ZERO), output_field=MONEY))
               .annotate(left=F('credit') - F('net')).filter(left__gt=0))
    return vouchers, cheques, returns


def debt_annotations(kind, as_of, branch_ids=None):
    """open_invoices and «تحت الحساب» of a kind as annotations of a Partner queryset (the composite reports: every
    partner in one query) — from the same querysets: debt_open (left on his invoices), debt_overdue (due by
    ``as_of``), debt_oldest (the due date of his oldest invoice past it), debt_on_account (his documents not settled
    yet). ``branch_ids``: the documents of these branches (None: all)."""
    from apps.tenant.invoicing.models import Invoice
    invoices = Invoice.objects.filter(partner=OuterRef('pk'), status=Invoice.POSTED, date__lte=as_of,
                                      invoice_type__in=INVOICE_TYPES_OF[kind])
    if branch_ids is not None:
        invoices = invoices.filter(branch_id__in=list(branch_ids))
    invoices = (annotate_settlement(invoices, as_of).annotate(s_due=Coalesce('due_date', 'date'))
                .filter(s_credit__gt=0).order_by())
    left = Greatest(F('s_left'), Value(ZERO), output_field=MONEY)         # read once per invoice: never in a filter too

    def total(qs, field):
        rows = qs.order_by().values('partner').annotate(_t=Sum(field)).values('_t')
        return Coalesce(Subquery(rows, output_field=MONEY), Value(ZERO), output_field=MONEY)
    vouchers, cheques, returns = _unallocated_querysets([kind], as_of=as_of, branch_ids=branch_ids)
    on_account = [total(qs.filter(partner=OuterRef('pk')), 'left') for qs in (vouchers, cheques, returns)]
    return {
        'debt_open': total(invoices, left),
        'debt_overdue': total(invoices.filter(s_due__lte=as_of), left),
        'debt_oldest': Subquery(invoices.filter(s_due__lt=as_of, s_left__gt=0).order_by('s_due').values('s_due')[:1],
                                output_field=DateField()),
        'debt_on_account': ExpressionWrapper(on_account[0] + on_account[1] + on_account[2], output_field=MONEY),
    }


def credit_total(kind, date_from, date_to, branch_ids=None):
    """الآجل of a period: the credit part of the kind's posted invoices less that of its posted returns."""
    from apps.tenant.invoicing.models import Invoice
    qs = Invoice.objects.filter(status=Invoice.POSTED, date__gte=date_from, date__lte=date_to,
                                invoice_type__in=INVOICE_TYPES_OF[kind] + RETURN_TYPES_OF[kind])
    if branch_ids is not None:
        qs = qs.filter(branch_id__in=list(branch_ids))
    sums = qs.annotate(credit=_credit_part()).aggregate(
        sold=Sum('credit', filter=Q(invoice_type__in=INVOICE_TYPES_OF[kind])),
        back=Sum('credit', filter=Q(invoice_type__in=RETURN_TYPES_OF[kind])))
    return (sums['sold'] or ZERO) - (sums['back'] or ZERO)


def unallocated_sources(kind=None, partner_ids=None, as_of=None, branch_ids=None, treasury_ids=None):
    """Posted vouchers (receipt / payment), live cheques and posted returns (a linked one: its excess over its own
    invoice) whose amount is not all settled: [{'source', 'type' ('voucher' | 'return' | 'cheque'), 'kind',
    'partner_id', 'branch', 'date', 'total', 'allocated', 'unallocated'}], oldest first. The pending settlements and
    «تحت الحساب» read this. A cheque's branch: cheque_branch_q (none = outside a branch-limited reading).
    ``treasury_ids``: only the vouchers of these cash boxes (a rep's collections)."""
    vouchers, cheques, returns = _unallocated_querysets([kind] if kind else list(KINDS), partner_ids, as_of,
                                                        branch_ids, treasury_ids)
    vouchers = vouchers.select_related('partner', 'branch')
    cheques = cheques.select_related('partner', 'treasury__branch', 'bank_account__branch', 'entry_represent')
    returns = returns.select_related('partner', 'branch')
    out = [{'source': v, 'type': 'voucher', 'kind': KIND_OF_VOUCHER[v.voucher_type], 'partner_id': v.partner_id,
            'partner': v.partner, 'branch': v.branch, 'number': v.voucher_number, 'date': v.date, 'total': money(v.amount),
            'allocated': money(v.net), 'unallocated': money(v.left)} for v in vouchers]
    out += [{'source': r, 'type': 'return', 'kind': KIND_OF_RETURN[r.invoice_type], 'partner_id': r.partner_id,
             'partner': r.partner, 'branch': r.branch, 'number': r.invoice_number, 'date': r.date, 'total': money(r.credit),
             'allocated': money(r.net), 'unallocated': money(r.left)} for r in returns]
    out += [{'source': c, 'type': 'cheque', 'kind': KIND_OF_CHEQUE[c.cheque_type], 'partner_id': c.partner_id,
             'partner': c.partner, 'branch': cheque_branch(c),
             'number': cheque_label(c), 'date': cheque_date(c), 'total': money(c.amount),
             'allocated': money(c.net), 'unallocated': money(c.left)} for c in cheques]
    out.sort(key=lambda d: (d['date'], d['number']))
    return out


def on_account_map(partner_ids, kind, as_of=None):
    """{partner_id: «تحت الحساب»} — the unallocated part of his posted vouchers, live cheques and returns."""
    out = {}
    for d in unallocated_sources(kind, partner_ids=partner_ids, as_of=as_of):
        out[d['partner_id']] = out.get(d['partner_id'], ZERO) + d['unallocated']
    return out


def source_type(source):
    """'voucher' | 'cheque' | 'return' — the source's kind in the links and the screens' urls."""
    from .models import Cheque, Voucher
    return 'voucher' if isinstance(source, Voucher) else 'cheque' if isinstance(source, Cheque) else 'return'


SOURCE_FIELD = {'voucher': 'voucher', 'cheque': 'cheque', 'return': 'source_invoice'}


def cheque_label(cheque):
    return f'شيك {cheque.cheque_number}'


def _source_q(source):
    return Q(**_source_kwargs(source))


def links(source):
    """{invoice_id: live net amount} of a source (only the links still standing)."""
    from .models import DocumentAllocation
    rows = (DocumentAllocation.objects.filter(_source_q(source)).order_by().values('invoice')
            .annotate(s=Sum('amount')))
    return {r['invoice']: money(r['s']) for r in rows if r['s'] and r['s'] > 0}


def allocated_of(source):
    return sum(links(source).values(), ZERO)


def settled_on(invoice):
    """{(source kind, source id): net} still standing on an invoice — from live sources only."""
    from .models import DocumentAllocation
    rows = (DocumentAllocation.objects.filter(_live_source_q(), invoice=invoice).order_by()
            .values(*SOURCE_FIELD.values()).annotate(s=Sum('amount')))
    return {next((t, r[f]) for t, f in SOURCE_FIELD.items() if r[f]): money(r['s'])
            for r in rows if r['s'] and r['s'] > 0}


def settled_total(invoice):
    return sum(settled_on(invoice).values(), ZERO)


# ---------------------------------------------------------------------------------------------------- the sources
def _source_info(source):
    """(kind, partner, total, date, number) of a settling document, or ValidationError."""
    from apps.tenant.invoicing.models import Invoice
    from .models import Cheque, Voucher
    if isinstance(source, Cheque):
        if not Cheque.objects.filter(_live_cheque_q(), pk=source.pk).exists():
            raise ValidationError(f'الشيك {source.cheque_number} «{source.get_status_display()}» — مش محسوب على حساب '
                                  'الشريك دلوقتي، فمينفعش يتسوّى.')
        return (KIND_OF_CHEQUE[source.cheque_type], source.partner, money(source.amount), cheque_date(source),
                cheque_label(source))
    if isinstance(source, Voucher):
        kind = KIND_OF_VOUCHER.get(source.voucher_type)
        if kind is None or source.partner_id is None:
            raise ValidationError('التسوية لسندات قبض العملاء وصرف الموردين بس.')
        if source.status == Voucher.CANCELLED:
            raise ValidationError(f'السند {source.voucher_number} ملغي.')
        return kind, source.partner, money(source.amount), source.date, source.voucher_number
    if isinstance(source, Invoice):
        kind = KIND_OF_RETURN.get(source.invoice_type)
        if kind is None or source.partner_id is None:
            raise ValidationError('التسوية من مرتجع بس (أو سند).')
        if source.status != Invoice.POSTED:
            raise ValidationError(f'المرتجع {source.invoice_number} مش مرحّل.')
        if source.parent_invoice_id and excess_of(source) <= 0:
            raise ValidationError('المرتجع ده اتقفل كله على فاتورته — مفيش منه حاجة تحت الحساب؛ بيتصحّح بإلغاء المرتجع.')
        return kind, source.partner, excess_of(source), source.date, source.invoice_number
    raise ValidationError('مستند مش معروف للتسوية.')


def _lock(source):
    return type(source).objects.select_for_update(of=('self',)).get(pk=source.pk)


def _check_period(date, confirm_closed):
    from apps.tenant.core.settings_helpers import is_date_locked
    if is_date_locked(date) and not confirm_closed:
        raise ValidationError(CLOSED_PERIOD_MSG, code='closed_period')


def _audit(source, invoice, amount, user, reason=''):
    from apps.tenant.core.audit import _write
    what = 'تسوية' if amount > 0 else 'فك تسوية'
    text = f'{invoice.invoice_number}: {amount}' + (f' — {reason}' if reason else '')
    _write('UPDATE', source, changes={what: ['', text]}, user=user)
    _write('UPDATE', invoice, changes={what: ['', f'{_source_info_number(source)}: {amount}'
                                               + (f' — {reason}' if reason else '')]}, user=user)


def _source_info_number(source):
    if source_type(source) == 'cheque':
        return cheque_label(source)
    return getattr(source, 'voucher_number', None) or getattr(source, 'invoice_number', '')


def _source_kwargs(source):
    return {SOURCE_FIELD[source_type(source)]: source}


def allocate(source, amounts, user=None, confirm_closed=False):
    """Settle ``amounts`` {invoice or invoice id: amount} from ``source`` (a voucher, a live cheque, or a
    return with an amount on account). Each amount ≤ what is open on its invoice; together ≤ the source's unallocated part. Positive
    movements, logged. Returns the movements created."""
    from apps.tenant.invoicing.models import Invoice
    from .models import DocumentAllocation
    clean = {}
    for k, v in (amounts or {}).items():
        amount = money(Decimal(str(v or 0)))
        if amount < 0:
            raise ValidationError('مبلغ التسوية لازم يكون موجب.')
        if amount > 0:
            key = getattr(k, 'pk', k)
            clean[int(key)] = clean.get(int(key), ZERO) + amount
    if not clean:
        return []
    with transaction.atomic():
        source = _lock(source)
        kind, partner, total, date, number = _source_info(source)
        _check_period(date, confirm_closed)
        left = total - allocated_of(source)
        if sum(clean.values()) > left:
            raise ValidationError(f'المبلغ اللي بتسوّيه ({sum(clean.values())}) أكبر من الباقي من {number} ({left}).')
        invoices = {i.pk: i for i in Invoice.objects.select_for_update(of=('self',)).filter(pk__in=list(clean))}
        state = {r['invoice'].pk: r for r in open_invoices([partner], kind, invoice_ids=list(clean))[partner.pk]['rows']}
        rows = []
        for inv_id, amount in clean.items():
            inv = invoices.get(inv_id)
            if inv is None or inv.partner_id != partner.pk or inv_id not in state:
                raise ValidationError('فيه فاتورة مختارة مش مفتوحة على الشريك ده.')
            _check_period(inv.date, confirm_closed)
            if amount > state[inv_id]['outstanding']:
                raise ValidationError(f'المبلغ على فاتورة {inv.invoice_number} ({amount}) أكبر من المتبقي '
                                      f'({state[inv_id]["outstanding"]}).')
            rows.append(DocumentAllocation.objects.create(invoice=inv, amount=amount, created_by=_user(user),
                                                          **_source_kwargs(source)))
            _audit(source, inv, amount, user)
        return rows


def unallocate(source, invoice, amount=None, user=None, reason='', confirm_closed=False, check_perm=True):
    """Undo (part of) the live link between ``source`` and ``invoice``: a negative movement with its reason
    (required). ``amount`` None = all of it. Needs «تعديل سند» (accounting.change_voucher)."""
    from .models import DocumentAllocation
    reason = (reason or '').strip()
    if not reason:
        raise ValidationError('اكتب سبب فك التسوية.')
    if check_perm and user is not None and not user.has_perm('accounting.change_voucher'):
        raise PermissionDenied('فك التسوية محتاج صلاحية تعديل السندات.')
    with transaction.atomic():
        source = _lock(source)
        _kind, _partner, _total, date, number = _source_info(source) if not _is_cancelled(source) else (None,) * 5
        inv_id = getattr(invoice, 'pk', invoice)
        live = links(source).get(inv_id, ZERO)
        if live <= 0:
            raise ValidationError('مفيش تسوية قائمة بين المستند ده والفاتورة دي.')
        amount = live if amount in (None, '') else money(Decimal(str(amount)))
        if amount <= 0 or amount > live:
            raise ValidationError(f'المبلغ اللي بتفكه لازم يكون بين 0 و {live}.')
        from apps.tenant.invoicing.models import Invoice
        inv = Invoice.objects.get(pk=inv_id)
        if date is not None:
            _check_period(date, confirm_closed)
        _check_period(inv.date, confirm_closed)
        row = DocumentAllocation.objects.create(invoice=inv, amount=-amount, reason=reason[:255],
                                                created_by=_user(user), **_source_kwargs(source))
        _audit(source, inv, -amount, user, reason)
        return row


def set_allocation(source, invoice, new_amount, user=None, reason='', confirm_closed=False):
    """«تعديل المبلغ»: the live link becomes ``new_amount`` — more = allocate the difference, less = unallocate it
    (with the reason)."""
    new_amount = money(Decimal(str(new_amount or 0)))
    inv_id = getattr(invoice, 'pk', invoice)
    live = links(source).get(inv_id, ZERO)
    if new_amount > live:
        return allocate(source, {inv_id: new_amount - live}, user, confirm_closed=confirm_closed)
    if new_amount < live:
        return unallocate(source, inv_id, live - new_amount, user, reason, confirm_closed=confirm_closed)
    return None


def _is_cancelled(source):
    return getattr(source, 'status', '') == 'CANCELLED'


def _user(user):
    return user if getattr(user, 'pk', None) else None


# ---------------------------------------------------------------------------------------------------- the guards
def live_allocation_lines(document):
    """[(label, number, amount, url)] of every live settlement on / from ``document`` (an invoice, a return, a
    voucher or a cheque)."""
    from django.urls import reverse
    from apps.tenant.invoicing.models import Invoice
    from .models import Cheque, Voucher
    out = []
    if isinstance(document, (Voucher, Cheque)):
        invs = Invoice.objects.in_bulk(list(links(document)))
        for inv_id, amount in links(document).items():
            inv = invs[inv_id]
            out.append(('فاتورة', inv.invoice_number, amount, reverse('invoicing:invoice_detail', args=[inv_id])))
        return out
    for (typ, pk), amount in settled_on(document).items():
        if typ == 'voucher':
            v = Voucher.objects.only('voucher_number').get(pk=pk)
            out.append(('سند', v.voucher_number, amount, reverse('accounting:voucher_detail', args=[pk])))
        elif typ == 'cheque':
            c = Cheque.objects.only('cheque_number').get(pk=pk)
            out.append(('شيك', c.cheque_number, amount, reverse('accounting:cheque_detail', args=[pk])))
        else:
            r = Invoice.objects.only('invoice_number').get(pk=pk)
            out.append(('مرتجع', r.invoice_number, amount, reverse('invoicing:invoice_detail', args=[pk])))
    if document.invoice_type in KIND_OF_RETURN:
        invs = Invoice.objects.in_bulk(list(links(document)))
        for inv_id, amount in links(document).items():
            out.append(('فاتورة', invs[inv_id].invoice_number, amount,
                        reverse('invoicing:invoice_detail', args=[inv_id])))
    return out


def _fmt(amount):
    text = f'{amount:,.2f}'
    return text[:-3] if text.endswith('.00') else text


def live_allocation_message(document):
    lines = live_allocation_lines(document)
    if not lines:
        return ''
    if source_type(document) == 'voucher':
        what, where = 'السند عليه', 'السند'
    elif source_type(document) == 'cheque':
        what, where = 'الشيك عليه', 'الشيك'
    elif document.invoice_type in KIND_OF_RETURN:
        what, where = 'المرتجع عليه', 'المرتجع'
    else:
        what, where = 'الفاتورة عليها', 'الفاتورة'
    parts = '، و'.join(f'{label} {number} بـ {_fmt(amount)}' for label, number, amount, _ in lines)
    return f'{what} تسويات: {parts} — فك التسويات الأول من صفحة {where}'


def assert_no_live_allocation(document):
    """No cancelling a document that still has a live settlement — the message names each linked document."""
    msg = live_allocation_message(document)
    if msg:
        raise ValidationError(msg, code='live_allocation')


def assert_voucher_edit(voucher, new_amount, new_partner_id):
    """A voucher edit: its amount can't go below what is settled from it, its partner can't change while linked."""
    allocated = allocated_of(voucher)
    if allocated <= 0:
        return
    if new_partner_id != voucher.partner_id:
        raise ValidationError('السند عليه تسويات — مينفعش يتغيّر الشريك. ' + live_allocation_message(voucher))
    if money(Decimal(str(new_amount or 0))) < allocated:
        raise ValidationError(f'السند متسوّي منه {allocated:,.2f} — المبلغ الجديد مينفعش يقل عن كده. '
                              'فك جزء من التسويات الأول من صفحة السند.')


def assert_credit_floor(invoice, new_credit, partner_changed=False):
    """An invoice's credit part can't drop below what is settled on it, nor change partner while settled. A return's:
    below what it closed on its invoice and what is settled from it."""
    if invoice.invoice_type in KIND_OF_RETURN:
        given = allocated_of(invoice)
        if given > 0 and (partner_changed or money(Decimal(str(new_credit or 0))) - invoice.closed_on_parent < given):
            raise ValidationError(live_allocation_message(invoice))
        return
    settled = settled_total(invoice)
    if settled <= 0:
        return
    if partner_changed:
        raise ValidationError('الفاتورة عليها تسويات — مينفعش يتغيّر الشريك. ' + live_allocation_message(invoice))
    if money(Decimal(str(new_credit or 0))) < settled:
        raise ValidationError(f'الفاتورة متسوّي عليها {settled:,.2f} — الآجل الجديد مينفعش يقل عن كده. '
                              + live_allocation_message(invoice))


# ---------------------------------------------------------------------------------------------------- aging
AGE_BUCKETS = [(0, 30, '0-30 يوم'), (31, 60, '31-60 يوم'), (61, 90, '61-90 يوم'), (91, None, 'أكتر من 90')]


def add_legacy_rows(data, kind, as_of=None):
    """The old program's invoices still owed (partners.LegacyInvoice, moved in with the opening balance) as rows of
    ``data`` (open_invoices' result), in place. They have no allocation of their own, so:

    * what the partner owes beyond its open invoices (``not_on_invoices``: the opening balance, net of anything booked
      on it since) is laid on them, the newest first — an older one is taken as paid first;
    * what was paid and never settled on an invoice (``on_account``) then pays them, the oldest first.

    The balance is unchanged (open_total + legacy − on_account + not_on_invoices); a row carries ``legacy`` (the
    LegacyInvoice) and ``invoice`` None."""
    from apps.tenant.partners.models import LegacyInvoice
    if not data:
        return data
    qs = (LegacyInvoice.objects.filter(partner_id__in=list(data), kind=kind, data_import__reverted_at__isnull=True,
                                       total__gt=F('paid'))
          .select_related('partner').order_by('date', 'id'))
    if as_of is not None:
        qs = qs.filter(date__lte=as_of)
    by_partner = {}
    for inv in qs:
        by_partner.setdefault(inv.partner_id, []).append(inv)
    today = as_of or timezone.localdate()
    for pid, invoices in by_partner.items():
        d = data[pid]
        left = d['not_on_invoices']
        pieces = []
        for inv in reversed(invoices):                        # the newest first
            if left <= 0:
                break
            take = min(money(inv.remaining), left)
            pieces.append([inv, take])
            left -= take
        if not pieces:
            continue
        pieces.reverse()
        pay = min(d['on_account'], sum((t for _, t in pieces), ZERO))
        paid_on_them = pay
        for piece in pieces:                                  # the oldest paid first
            used = min(piece[1], pay)
            piece[1] -= used
            pay -= used
        rows = []
        for inv, outstanding in pieces:
            if outstanding <= 0:
                continue
            due = inv.due()
            status = status_of(inv.total, outstanding)
            rows.append({'invoice': None, 'legacy': inv, 'number': inv.number, 'date': inv.date,
                         'credit': inv.total, 'returned': ZERO, 'allocated': inv.total - outstanding,
                         'paid': inv.total - outstanding, 'outstanding': outstanding, 'due': due,
                         'days_overdue': max((today - due).days, 0), 'status': status,
                         'status_label': STATUS_LABELS[status]})
        d['rows'] = sorted(d['rows'] + rows, key=lambda r: (r['invoice'].date if r['invoice'] else r['date'],
                                                             r['invoice'] is not None))
        d['open_total'] += sum((r['outstanding'] for r in rows), ZERO)
        d['on_account'] -= paid_on_them
        d['not_on_invoices'] = left
    return data


def aging(partners, kind, as_of=None):
    """Per partner: open total split into age buckets (by days past the due date), with «تحت الحساب» — the old
    program's invoices still owed included (add_legacy_rows)."""
    data = add_legacy_rows(open_invoices(partners, kind, as_of=as_of), kind, as_of=as_of)
    result = []
    for pid, d in data.items():
        if d['open_total'] <= 0 and d['not_on_invoices'] == 0 and d['on_account'] <= 0:
            continue
        buckets = [ZERO] * len(AGE_BUCKETS)
        for r in d['rows']:
            for i, (lo, hi, _) in enumerate(AGE_BUCKETS):
                if r['days_overdue'] >= lo and (hi is None or r['days_overdue'] <= hi):
                    buckets[i] += r['outstanding']
                    break
        result.append({**d, 'buckets': buckets, 'net': d['open_total'] - d['on_account'],
                       'oldest': max((r['days_overdue'] for r in d['rows']), default=0)})
    result.sort(key=lambda x: (-x['open_total'], x['partner'].name))
    return result
