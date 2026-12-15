"""The taxes of a document's lines — written from ONE place, by the engine (accounting.taxes.compute_line_taxes).

Every screen builds its lines, then calls apply_invoice_taxes / apply_quotation_taxes before the totals: each line
gets its InvoiceLineTax / QuotationLineTax rows (a return line copies its original line's taxes at their rates).

The summary (each line's and the header's tax_amount / wht_amount / total_amount) is written HERE only —
write_summary, from the tax lines; nothing else in apps/ writes those fields (a test greps for it).
"""
from decimal import Decimal

from apps.tenant.accounting.taxes import DEFAULT, TaxLine, compute_line_taxes, tax_at_rate
from apps.tenant.core.money import money

ZERO = Decimal('0')
DOC_KIND = {'SALE': 'SALE', 'SERVICE': 'SALE', 'PURCHASE': 'PURCHASE', 'RETURN_SALE': 'RETURN_SALE',
            'RETURN_SERVICE': 'RETURN_SALE', 'RETURN_PURCHASE': 'RETURN_PURCHASE'}


def _copied(original_line, base):
    """The original line's taxes at their own rates on the return's ``base``."""
    return [TaxLine(tax_type=t.tax_type, kind=t.kind, rate=t.rate, base=money(base),
                    amount=tax_at_rate(base, t.rate), account_code=t.account_code,
                    eta_type=t.eta_type, eta_subtype=t.eta_subtype) for t in original_line.taxes.all()]


def _write(line, rows, tax_model):
    line.taxes.all().delete()
    tax_model.objects.bulk_create([tax_model(line=line, tax_type=r.tax_type, kind=r.kind, rate=r.rate, base=r.base,
                                             amount=r.amount, account_code=r.account_code, eta_type=r.eta_type,
                                             eta_subtype=r.eta_subtype) for r in rows])
    return rows


def write_summary(document):
    """THE writer of the summary: each line's tax_amount (Σ «تُضاف») / wht_amount (Σ «تُخصم») / total_amount
    (subtotal + tax − wht) from its tax lines, then the header's subtotal / discount / tax / wht / total as the sum
    of its lines (each already 2 places: exact). An Invoice or a Quotation."""
    lines = list(document.lines.prefetch_related('taxes'))
    for line in lines:
        rows = list(line.taxes.all())
        line.tax_amount = sum((t.amount for t in rows if t.kind == 'ADD'), ZERO)
        line.wht_amount = sum((t.amount for t in rows if t.kind == 'DEDUCT'), ZERO)
        line.total_amount = (line.subtotal or ZERO) + line.tax_amount - line.wht_amount
    if lines:
        type(lines[0]).objects.bulk_update(lines, ['tax_amount', 'wht_amount', 'total_amount'])
    document.subtotal = sum((l.subtotal or ZERO for l in lines), ZERO)
    document.discount_amount = sum((l.discount_amount or ZERO for l in lines), ZERO)
    document.tax_amount = sum((l.tax_amount for l in lines), ZERO)
    document.wht_amount = sum((l.wht_amount for l in lines), ZERO)
    document.total_amount = document.subtotal + document.tax_amount - document.wht_amount
    document.save(update_fields=['subtotal', 'discount_amount', 'tax_amount', 'wht_amount', 'total_amount',
                                 'updated_at'])
    return document


def write_service_summary(owner):
    """THE writer of a maintenance ticket's / a rental contract's vat_amount: its service document's (SRV) added
    taxes — 0 without one (the customer not «خاضع»). Returns it."""
    doc = owner.service_invoice if owner.service_invoice_id else None
    owner.vat_amount = (doc.tax_amount or ZERO) if doc is not None else ZERO
    type(owner).objects.filter(pk=owner.pk).update(vat_amount=owner.vat_amount)
    return owner.vat_amount


def document_tax_postings(invoice):
    """[(account, amount, names)] of a document's «تُضاف» taxes — its InvoiceLineTax rows grouped by each type's
    account (as saved on the row), through ربط الحسابات: what a ticket's / a contract's entries book, one line per
    tax account. Empty for no document."""
    from collections import OrderedDict
    from apps.tenant.services.journal_service import _get_system_account
    from .models import InvoiceLineTax
    if invoice is None:
        return []
    groups = OrderedDict()
    for t in (InvoiceLineTax.objects.filter(line__invoice=invoice, kind='ADD').select_related('tax_type')
              .order_by('tax_type__sequence', 'tax_type_id', 'id')):
        g = groups.setdefault(t.account_code, [ZERO, []])
        g[0] += t.amount
        if t.tax_type.name not in g[1]:
            g[1].append(t.tax_type.name)
    return [(_get_system_account(code), amount, names) for code, (amount, names) in groups.items() if amount]


def check_service_summary(owner, entry, preview=None):
    """Test-only (settings.TAX_POSTING_STRICT): the ticket's / contract's vat_amount is the sum of its service
    document's «تُضاف» tax lines and what the screen showed before (``preview``); ``entry`` booked, account by account,
    exactly its document's taxes of that account (check_document_postings)."""
    from django.conf import settings
    if not getattr(settings, 'TAX_POSTING_STRICT', False):
        return
    from django.db.models import Sum
    from .models import InvoiceLineTax
    doc_add = ZERO
    if owner.service_invoice_id:
        doc_add = InvoiceLineTax.objects.filter(line__invoice_id=owner.service_invoice_id, kind='ADD').aggregate(
            s=Sum('amount'))['s'] or ZERO
    if owner.vat_amount != doc_add or (preview is not None and preview != doc_add):
        raise AssertionError(f'{owner}: vat_amount {owner.vat_amount} / preview {preview} != service document {doc_add}')
    check_document_postings(owner.service_invoice if owner.service_invoice_id else None, entry)


def check_document_postings(invoice, entry):
    """Test-only (settings.TAX_POSTING_STRICT): on every added tax's account, ``entry`` booked exactly ``invoice``'s
    tax lines of that account (nothing when there is no document)."""
    from django.conf import settings
    if not getattr(settings, 'TAX_POSTING_STRICT', False) or entry is None:
        return
    from django.db.models import Sum
    from apps.tenant.accounting.models import TaxType
    from apps.tenant.services.journal_service import _get_system_account
    expected = {acc.pk: amount for acc, amount, _n in document_tax_postings(invoice)}
    for code in set(TaxType.objects.filter(kind=TaxType.ADD).values_list('sales_account_code', flat=True)):
        acc = _get_system_account(code)
        got = entry.items.filter(account=acc).aggregate(d=Sum('debit'), c=Sum('credit'))
        booked = abs((got['d'] or ZERO) - (got['c'] or ZERO))
        if booked != expected.get(acc.pk, ZERO):
            raise AssertionError(f'{entry.reference}: account {code} booked {booked}, '
                                 f'document {expected.get(acc.pk, ZERO)}')


def resolve_deduct(partner, deduct_tax, pos):
    """The document's deducted tax: the one given (None = none); not given — none at the POS, else the partner's
    default."""
    if deduct_tax is not DEFAULT:
        return deduct_tax
    return None if pos else getattr(partner, 'default_deduct_tax', None)


def apply_invoice_taxes(invoice, pos_choice=None, deduct_tax=DEFAULT):
    """The taxes of every line of ``invoice`` (a draft being built), then its totals. ``pos_choice``: None (not the
    POS) or a function line → the cashier's «ضريبة» switch for that line (it may take the added taxes off only)."""
    partner = invoice.partner
    doc_kind = DOC_KIND.get(invoice.invoice_type, 'SALE')
    deduct = resolve_deduct(partner, deduct_tax, pos_choice is not None)
    from .models import InvoiceLineTax
    for line in invoice.lines.select_related('product', 'original_line').prefetch_related('original_line__taxes'):
        if line.original_line_id:
            rows = _copied(line.original_line, line.subtotal or ZERO)
        else:
            rows = compute_line_taxes(line.product, partner, doc_kind, line.subtotal or ZERO,
                                      pos_vat_choice=pos_choice(line) if pos_choice else None, deduct_tax=deduct)
        _write(line, rows, InvoiceLineTax)
    invoice.deduct_tax = deduct
    type(invoice).objects.filter(pk=invoice.pk).update(deduct_tax=deduct)
    invoice.recalculate_totals()
    return invoice


def apply_quotation_taxes(quotation, deduct_tax=DEFAULT):
    """The same for a quotation (its customer, his default «الخصم والإضافة» unless one is given)."""
    from .models import QuotationLineTax
    deduct = resolve_deduct(quotation.partner, deduct_tax, False)
    for line in quotation.lines.select_related('product'):
        rows = compute_line_taxes(line.product, quotation.partner, 'SALE', line.subtotal or ZERO, deduct_tax=deduct)
        _write(line, rows, QuotationLineTax)
    quotation.deduct_tax = deduct
    type(quotation).objects.filter(pk=quotation.pk).update(deduct_tax=deduct)
    quotation.recalculate_totals()
    return quotation


def engine_amounts(product, partner, doc_kind, net, pos_vat_choice=None, deduct_tax=DEFAULT, original_line=None):
    """(add rate, add amount, deduct rate, deduct amount) of a line — what a screen shows before saving.
    ``original_line``: a return of it — its own taxes, as apply_invoice_taxes copies them."""
    rows = (_copied(original_line, net) if original_line is not None else
            compute_line_taxes(product, partner, doc_kind, net, pos_vat_choice=pos_vat_choice, deduct_tax=deduct_tax))
    add = [r for r in rows if r.kind == 'ADD']
    ded = [r for r in rows if r.kind == 'DEDUCT']
    return (sum((r.rate for r in add), ZERO), sum((r.amount for r in add), ZERO),
            sum((r.rate for r in ded), ZERO), sum((r.amount for r in ded), ZERO))
