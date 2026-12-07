"""فاتورة الخدمة: the tax document of a maintenance ticket / an equipment rental, for the e-invoice system.

The ticket / the contract books its own entry (revenue + output VAT); the e-invoice system is built on ``Invoice``, so
each taxed delivery / contract also gets an ``Invoice`` of type SERVICE (a refund: RETURN_SERVICE referencing it) —
a document only: no journal entry, no stock, never in the sales figures (they all read type SALE), and never
cancelled / returned from the invoices screens (only by its ticket / contract).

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
                                         sale_price=ZERO, is_taxable=False)
    return product


def _warehouse(branch, preferred=None):
    from apps.tenant.inventory.models import Warehouse
    if preferred is not None:
        return preferred
    return (Warehouse.objects.filter(branch=branch).order_by('id').first()
            or Warehouse.objects.order_by('id').first())


def issue(*, invoice_type, partner, branch, date, lines, notes, payment_type='CREDIT', parent=None, warehouse=None):
    """A posted service document with ``lines`` [(product, quantity, unit_price, tax_rate)] — the tax document of
    the VAT the ticket / contract charged (the tax report reads it) — queued for the e-invoice system when it is on.
    None when nothing is taxed."""
    from apps.tenant.invoicing.models import Invoice, InvoiceLine
    lines = [ln for ln in lines if Decimal(str(ln[1])) > 0]
    if not lines or not any(Decimal(str(ln[3] or 0)) > 0 for ln in lines):
        return None
    inv = Invoice.objects.create(invoice_type=invoice_type, partner=partner, branch=branch,
                                 warehouse=_warehouse(branch, warehouse), date=date, payment_type=payment_type,
                                 parent_invoice=parent, notes=notes, source=Invoice.SOURCE_OFFICE)
    for product, qty, price, rate in lines:
        InvoiceLine.objects.create(invoice=inv, product=product, quantity=Decimal(str(qty)),
                                   unit_price=Decimal(str(price)), tax_rate=Decimal(str(rate or 0)))
    inv.recalculate_totals()
    inv.status = Invoice.POSTED
    inv.save(update_fields=['status', 'updated_at'])
    from .signals import create_einvoice_log
    create_einvoice_log(Invoice, inv)
    return inv


def cancel(invoice):
    """Its ticket / contract was reverted: the document is cancelled (dropped from the queue if not sent yet, a
    cancellation request at the ETA if it was)."""
    from apps.tenant.invoicing.models import Invoice
    if invoice is None or invoice.status == Invoice.CANCELLED:
        return
    Invoice.objects.filter(pk=invoice.pk).update(status=Invoice.CANCELLED)
    invoice.status = Invoice.CANCELLED
    from .signals import create_einvoice_log
    create_einvoice_log(Invoice, invoice)


def payment_type_of(paid, remaining):
    if remaining > 0:
        return 'SPLIT' if paid > 0 else 'CREDIT'
    return 'CASH'
