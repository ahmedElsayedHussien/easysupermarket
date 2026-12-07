"""أنواع الضرايب (accounting.TaxType) as the rest of the program reads them.

``tax_type(code)`` — the type, cached for the current request (a page listing many products asks once); outside a
request (services, tests) it is read each time, so a rate changed in the settings shows at once.
"""
from decimal import Decimal

ZERO = Decimal('0')
VAT_EXEMPT_SUBTYPE = 'V003'          # ETA: «سلعة أو خدمة معفاة» — a product not subject to the tax


def _cache():
    from apps.tenant.core.audit import _request
    request = _request.get()
    if request is None:
        return None
    if not hasattr(request, '_tax_types'):
        request._tax_types = {}
    return request._tax_types


def tax_type(code):
    """The TaxType ``code`` (VAT / WHT) or None."""
    from .models import TaxType
    cache = _cache()
    if cache is not None and code in cache:
        return cache[code]
    found = TaxType.objects.filter(code=code).first()
    if cache is not None:
        cache[code] = found
    return found


def active_rate(code):
    """The rate of the active type ``code``; 0 when it is off or missing."""
    t = tax_type(code)
    return t.rate if t is not None and t.is_active else ZERO


def product_vat_subtype(product):
    """The ETA VAT sub-type of a product: the VAT type's for a taxable one, else V003 (exempt)."""
    if not product.is_taxable:
        return VAT_EXEMPT_SUBTYPE
    t = tax_type('VAT')
    return (t.eta_subtype if t is not None else '') or 'V009'
