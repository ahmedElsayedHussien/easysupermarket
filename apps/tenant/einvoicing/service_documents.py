"""فاتورة الخدمة: the tax document of a maintenance ticket / an equipment rental, for the e-invoice system.

The ticket / the contract books its own entry (revenue + output VAT); the e-invoice system is built on ``Invoice``, so
every delivery / contract, of any customer, also gets an ``Invoice`` of type SERVICE (a refund: RETURN_SERVICE
referencing it) — taxed or not: it is what the customer's account is settled on. It goes to the e-invoice system by the
sales' own rule (signals.create_einvoice_log: with tax only). A document only: no journal entry, no stock, never in the
sales figures (they all read type SALE), and never cancelled / returned from the invoices screens (only by its ticket /
contract).

Its lines are service products (``مصنعية صيانة`` / ``إيجار معدات`` / ``غرامة إيجار معدات``, created on first use
under the category «خدمات») and the ticket's parts; each needs an EGS code (registered from «تسجيل أكواد الأصناف»)
before the document can be sent.
"""
from decimal import Decimal

ZERO = Decimal('0')

SERVICE_PRODUCTS = {
    'MAINT_LABOR': ('SRV-MAINT-LABOR', 'مصنعية صيانة'),
    'RENT': ('SRV-RENT', 'إيجار معدات'),
    'RENT_PENALTY': ('SRV-RENT-PENALTY', 'غرامة إيجار معدات'),
}
SERVICES_CATEGORY = 'خدمات'


def einvoicing_on():
    from .models import TaxIntegrationSettings
    s = TaxIntegrationSettings.objects.first()
    return bool(s and s.enable_einvoicing)


def service_product(key):
    """The service product of ``key`` (SERVICE_PRODUCTS), created on first use."""
    from apps.tenant.inventory.models import Category, Product
    sku, name = SERVICE_PRODUCTS[key]
    product = Product.objects.filter(sku=sku).first()
    if product is None:
        category = Category.objects.filter(name=SERVICES_CATEGORY, parent=None).first() or \
            Category.objects.create(name=SERVICES_CATEGORY)
        product = Product.objects.create(sku=sku, name=name, category=category, product_type='SERVICE',
                                         sale_price=ZERO, is_taxable=True)
    elif not product.is_taxable:                          # a service is «خاضع» (the tax engine's one rule)
        Product.objects.filter(pk=product.pk).update(is_taxable=True)
        product.is_taxable = True
    return product


def _warehouse(branch, preferred=None):
    from apps.tenant.inventory.models import Warehouse
    if preferred is not None:
        return preferred
    found = (Warehouse.objects.filter(branch=branch).order_by('id').first()
             or Warehouse.objects.order_by('id').first())
    if found is None:
        from django.core.exceptions import ValidationError
        raise ValidationError('ضيف مخزن واحد على الأقل الأول — فاتورة الخدمة بتتسجّل على مخزن الفرع.')
    return found


def issue(*, invoice_type, partner, branch, date, lines, notes, payment_type='CREDIT', parent=None, warehouse=None,
          original_lines=None, split=None):
    """A posted service document with ``lines`` [(product, quantity, unit_price, _)] — its taxes the tax engine's
    (line_taxes; a credit note's line copies ``original_lines``' taxes at their rates) — queued for the e-invoice
    system when it is on. ``split``: a SPLIT document's parts {'paid_credit': …, 'paid_cash': …}. Its credit part is
    settled like a sale's (accounting.allocation_services): its due date from the customer's terms; a refund closes on
    its contract's invoice, the excess on account. Any customer, taxed or not; None only when its lines are worth nothing (a free warranty ticket)."""
    from apps.tenant.invoicing.line_taxes import apply_invoice_taxes
    from apps.tenant.invoicing.models import Invoice, InvoiceLine
    lines = [ln for ln in lines if Decimal(str(ln[1])) > 0]
    if partner is None or not any(Decimal(str(ln[2])) > 0 for ln in lines):
        return None
    inv = Invoice.objects.create(invoice_type=invoice_type, partner=partner, branch=branch,
                                 warehouse=_warehouse(branch, warehouse), date=date, payment_type=payment_type,
                                 parent_invoice=parent, notes=notes, source=Invoice.SOURCE_OFFICE)
    originals = list(original_lines or [])
    for n, (product, qty, price, _rate) in enumerate(lines):
        InvoiceLine.objects.create(invoice=inv, product=product, quantity=Decimal(str(qty)),
                                   unit_price=Decimal(str(price)),
                                   original_line=originals[n] if n < len(originals) else None)
    apply_invoice_taxes(inv, deduct_tax=None)             # no «الخصم والإضافة» on a service document
    if payment_type == 'SPLIT':
        for field, amount in (split or {}).items():
            setattr(inv, field, amount)
        inv.save(update_fields=list(split or {}))
    from apps.tenant.accounting.allocation_services import close_on_parent
    from apps.tenant.services.invoice_service import fill_due_date
    fill_due_date(inv)
    inv.status = Invoice.POSTED
    inv.save(update_fields=['status', 'updated_at'])
    close_on_parent(inv)
    from .signals import create_einvoice_log
    create_einvoice_log(Invoice, inv)
    return inv


def cancel(invoice):
    """Its ticket / contract was reverted: the document is cancelled (dropped from the queue if not sent yet);
    refused while a settlement stands on it (undone first, from its page) or the ETA holds it — its cancellation is asked from the e-invoice screen first."""
    from django.core.exceptions import ValidationError
    from apps.tenant.invoicing.models import Invoice
    from .models import EInvoiceLog
    if invoice is None or invoice.status == Invoice.CANCELLED:
        return
    # locked like an allocation locks it: no settlement slips in meanwhile
    invoice = Invoice.objects.select_for_update(of=('self',)).get(pk=invoice.pk)
    from apps.tenant.accounting.allocation_services import assert_no_live_allocation
    assert_no_live_allocation(invoice)
    if EInvoiceLog.held_by_eta(invoice):
        raise ValidationError(EInvoiceLog.HELD_MESSAGE)
    Invoice.objects.filter(pk=invoice.pk).update(status=Invoice.CANCELLED)
    invoice.status = Invoice.CANCELLED
    from .signals import create_einvoice_log
    create_einvoice_log(Invoice, invoice)


def payment_type_of(paid, remaining):
    if remaining > 0:
        return 'SPLIT' if paid > 0 else 'CREDIT'
    return 'CASH'
