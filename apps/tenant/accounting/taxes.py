"""أنواع الضرايب (accounting.TaxType) as the rest of the program reads them — an open list: «تُضاف» (ADD) taxes
apply together, ONE «تُخصم» (DEDUCT) per document (the partner's default, changeable).

The active types are cached for the current request (a page listing many products asks once); outside a request
(services, tests) they are read each time, so a change in the settings shows at once.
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


def active_types(kind):
    """The active types of ``kind`` (ADD / DEDUCT) in their order."""
    from .models import TaxType
    cache = _cache()
    if cache is not None and kind in cache:
        return cache[kind]
    found = list(TaxType.objects.filter(kind=kind, is_active=True).order_by('sequence', 'id'))
    if cache is not None:
        cache[kind] = found
    return found


def first_active(kind):
    types = active_types(kind)
    return types[0] if types else None


def active_rate(kind):
    """The rate of the first active type of ``kind``; 0 when none (the old per-product fields until phase 3)."""
    t = first_active(kind)
    return t.rate if t is not None else ZERO


def product_vat_subtype(product):
    """The ETA VAT sub-type of a product: the first active added tax's for a taxable one, else V003 (exempt)."""
    if not product.is_taxable:
        return VAT_EXEMPT_SUBTYPE
    t = first_active('ADD')
    return (t.eta_subtype if t is not None else '') or 'V009'


def deduct_tax_choice(value):
    """A «الخصم والإضافة» chosen on a screen: '' = none; else it must be an active «تُخصم» type (ValidationError)."""
    from django.core.exceptions import ValidationError
    from .models import TaxType
    if value in (None, ''):
        return None
    t = TaxType.objects.filter(pk=value if str(value).isdigit() else 0, kind=TaxType.DEDUCT, is_active=True).first()
    if t is None:
        raise ValidationError('الخصم والإضافة المختار مش ضريبة «تُخصم» مفعّلة.')
    return t


DEFAULT_TAX_TYPES = (
    # code, name, kind, rate, active, sales, purchase, eta type, eta sub-type, sequence — the migrations' seed
    ('VAT', 'قيمة مضافة 14%', 'ADD', Decimal('14'), True, '2130', '1190', 'T1', 'V009', 1),
    ('WHT', 'خصم وإضافة - توريدات 1%', 'DEDUCT', Decimal('1'), True, '1155', '2120', 'T4', 'W010', 2),
    ('', 'خصم وإضافة - خدمات 3%', 'DEDUCT', Decimal('3'), False, '1155', '2120', 'T4', 'W002', 3),
    ('', 'خصم وإضافة - مهن حرة 5%', 'DEDUCT', Decimal('5'), False, '1155', '2120', 'T4', 'W003', 4),
)


def ensure_default_tax_types():
    """The default list when the table is empty (a test database a TransactionTestCase truncated; the migrations
    seed it everywhere else). Never touches existing rows."""
    from .models import TaxType
    if TaxType.objects.exists():
        return
    TaxType.objects.bulk_create([
        TaxType(code=c, name=n, kind=k, rate=r, is_active=a, sales_account_code=sa, purchase_account_code=pa,
                eta_type=et, eta_subtype=es, sequence=sq) for c, n, k, r, a, sa, pa, et, es, sq in DEFAULT_TAX_TYPES])
