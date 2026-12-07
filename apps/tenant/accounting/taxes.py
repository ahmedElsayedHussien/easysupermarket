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


# ---------------------------------------------------------------------------------------------------- the engine
from dataclasses import dataclass

DEFAULT = object()                   # «deduct_tax not given»: the partner's default (none at the POS)
PURCHASE_SIDE = ('PURCHASE', 'RETURN_PURCHASE')


@dataclass(frozen=True)
class TaxLine:
    """One tax of one document line, as the engine applies it."""
    tax_type: object
    kind: str                        # ADD / DEDUCT
    rate: Decimal
    base: Decimal
    amount: Decimal
    account_code: str                # the type's sales or purchase account (by doc_kind)
    eta_type: str
    eta_subtype: str


def _line(t, net, purchase_side):
    from apps.tenant.core.money import money
    return TaxLine(tax_type=t, kind=t.kind, rate=t.rate, base=money(net),
                   amount=money(Decimal(str(net)) * t.rate / Decimal('100')),
                   account_code=t.purchase_account_code if purchase_side else t.sales_account_code,
                   eta_type=t.eta_type, eta_subtype=t.effective_eta_subtype)


def compute_line_taxes(product, partner, doc_kind, net_amount, pos_vat_choice=None, deduct_tax=DEFAULT):
    """The taxes of one document line: [TaxLine].

    ONE rule on every screen — nothing unless the product AND the partner are «خاضع للضريبة» (the walk-in never is):
      «تُضاف»  every active type, all on the same base (net_amount — no tax on a tax); at the POS (``pos_vat_choice``
               given) the cashier may take them off (False), never add them;
      «تُخصم»  ONE: ``deduct_tax`` (None = none) — not given: the partner's default; at the POS none unless given.
    Each amount is money(base × rate / 100), the line's own rounding; the account is the type's sales or purchase
    one by ``doc_kind`` (SALE / RETURN_SALE / PURCHASE / RETURN_PURCHASE)."""
    if not getattr(product, 'is_taxable', False) or partner is None or not getattr(partner, 'is_taxable', False):
        return []
    purchase_side = doc_kind in PURCHASE_SIDE
    lines = []
    if pos_vat_choice is not False:
        lines += [_line(t, net_amount, purchase_side) for t in active_types('ADD')]
    if deduct_tax is DEFAULT:
        deduct_tax = None if pos_vat_choice is not None else getattr(partner, 'default_deduct_tax', None)
    if deduct_tax is not None and deduct_tax.is_active and deduct_tax.kind == 'DEDUCT':
        lines.append(_line(deduct_tax, net_amount, purchase_side))
    return lines


def rates_of(lines):
    """(Σ «تُضاف» rate, Σ «تُخصم» rate) — the two figures an invoice line holds today."""
    add = sum((l.rate for l in lines if l.kind == 'ADD'), ZERO)
    deduct = sum((l.rate for l in lines if l.kind == 'DEDUCT'), ZERO)
    return add, deduct


# ---- phase 2 parity: the screens' own rates beside the engine's (tests only) ------------------------------------
class EngineMismatch(AssertionError):
    pass


def _expected_difference(where, product, partner, old):
    """The differences known before phase 3 (their figures change only then): the office invoice and the POS taxing
    a partner who is not taxable (the walk-in), and the rep app taking its rates from the customer's card."""
    if where in ('office', 'pos', 'rep_app') and partner is not None and not partner.is_taxable:
        return 'الطرف مش خاضع (العميل النقدي) — الشاشة بتحسب ضريبة'
    if where == 'rep_app' and partner is not None:
        card = ((partner.vat_rate or ZERO) if partner.subject_to_vat and product.is_taxable else ZERO,
                (partner.wht_rate or ZERO) if partner.subject_to_withholding_tax else ZERO)
        if old == card:
            return 'تطبيق المندوب بياخد النسب من كارت العميل'
    return None


def compare_with_engine(where, line_tax_rate, line_wht_rate, product, partner, doc_kind, **kw):
    """With settings.TAX_ENGINE_STRICT (tests only): a screen's own line rates against the engine's — an expected
    difference is written to settings.TAX_ENGINE_COMPARE_LOG (when set), any other fails the test by its name."""
    from django.conf import settings as dj_settings
    strict = getattr(dj_settings, 'TAX_ENGINE_STRICT', False)
    path = getattr(dj_settings, 'TAX_ENGINE_COMPARE_LOG', None)
    if not strict and not path:
        return
    add, deduct = rates_of(compute_line_taxes(product, partner, doc_kind, ZERO, **kw))
    old = (Decimal(str(line_tax_rate or 0)), Decimal(str(line_wht_rate or 0)))
    if old == (add, deduct):
        return
    why = _expected_difference(where, product, partner, old)
    text = (f'{where}|{getattr(product, "name", "")}|{getattr(partner, "name", None)}|old={old[0]}/{old[1]}|'
            f'engine={add}/{deduct}|{why or "UNEXPECTED"}')
    if path:
        with open(path, 'a', encoding='utf-8') as fh:
            fh.write(text + chr(10))
    if strict and why is None:
        raise EngineMismatch(f'المحرك مختلف عن الشاشة: {text}')
