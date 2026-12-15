"""
The sale rules shared by every screen and service that sells — POS, the office sale, the rep's van, maintenance:
the server's unit price, the discount cap and its message, and «is there a real customer».

Imported by the views AND the services (never the other way round: a service never imports a views module).
"""
from decimal import Decimal

from apps.tenant.core.decorators import is_admin_user
from apps.tenant.core.models import SystemSetting
from apps.tenant.core.money import unit

# Tolerance for browser float rounding when comparing discounts with the cap.
DISCOUNT_CAP_TOLERANCE = Decimal('0.01')


def max_discount_pct_for(user, setting=None):
    """
    SystemSetting.max_pos_discount_percentage for non-admins (None = no cap:
    admins, or a cap of 100%).
    """
    if is_admin_user(user):
        return None
    if setting is None:
        setting = SystemSetting.get_settings()
    try:
        cap = Decimal(str(getattr(setting, 'max_pos_discount_percentage', 100)))
    except Exception:
        cap = Decimal('100')
    return None if cap >= Decimal('100') else cap


def unit_price_for(product, puom, partner, branch, quantity):
    """
    Server-side price for one unit of `puom` (or of the base unit when puom is None),
    using the same PricingEngineService call as the barcode API.
    Returns (unit_price, min_unit_price).
    """
    from apps.tenant.pricing.services import PricingEngineService
    factor = Decimal(str(puom.conversion_factor or 1)) if puom else Decimal('1')
    # The engine resolves customer -> sector -> general -> default tiers (highest min_quantity
    # reached) and returns the price of ONE requested uom in `unit_price`.
    info = PricingEngineService.get_effective_price(
        product=product, partner=partner, branch=branch, uom=puom, quantity=quantity,
        price_per_uom=True,
    )
    price = Decimal(str(info.get('unit_price', info['price']) or 0))

    min_price = product.min_sale_price or Decimal('0')
    if branch:
        pb = product.branch_prices.filter(branch=branch).first()
        if pb and pb.min_sale_price is not None:
            min_price = pb.min_sale_price
    min_price = Decimal(str(min_price or 0)) * factor
    return unit(price), unit(min_price)


def normal_unit_price(product, puom, branch):
    """«السعر العادي» of ONE ``puom`` (None = the base unit): the branch's price, else the product's — no price list."""
    factor = Decimal(str(puom.conversion_factor or 1)) if puom else Decimal('1')
    return unit(Decimal(str(product.get_price_for_branch(branch) or 0)) * factor)


def return_unit_price(product, puom, partner, branch, quantity=None, original_line=None, already=None):
    """THE price of goods a customer gives back: (unit_price, discount_fixed, discount_pct) of the return line.

    - From an invoice (``original_line``): the line's own price with its discounts (the line's and its share of the
      invoice's) — never today's price. A fixed discount goes back pro rata to ``quantity``; it is worked out on what
      was returned before (``already``, default the line's returned_quantity), so the parts add up to the line exactly.
    - Without an invoice: the last net price (after the discounts, before tax) this customer bought the product at, in
      ``puom``; never bought: the normal price. Never above the normal price."""
    if original_line is not None:
        pct = original_line.discount_pct or Decimal('0')
        sold = original_line.quantity or Decimal('0')
        if original_line.discount_fixed is None or not sold:
            return original_line.unit_price, None, pct
        from apps.tenant.core.money import money
        before = original_line.returned_quantity if already is None else already
        quantity = sold - before if quantity is None else quantity
        net = money(original_line.subtotal * (before + quantity) / sold) - money(original_line.subtotal * before / sold)
        return original_line.unit_price, unit(max(quantity * original_line.unit_price - net, Decimal('0'))), pct
    from .models import Invoice, InvoiceLine
    normal = normal_unit_price(product, puom, branch)
    last = None
    if not is_generic_cash_customer(partner):
        last = (InvoiceLine.objects.filter(invoice__partner=partner, invoice__status=Invoice.POSTED,
                                           invoice__invoice_type=Invoice.SALE, product=product, is_bonus=False,
                                           quantity__gt=0)
                .select_related('uom').order_by('-invoice__date', '-invoice_id', '-id').first())
    if last is None:
        return normal, None, Decimal('0')
    factor = Decimal(str(puom.conversion_factor or 1)) if puom else Decimal('1')
    return min(unit(last.subtotal / last.base_quantity * factor), normal), None, Decimal('0')


def shortage_unit_price(product, branch):
    """The price of ONE base unit on a rep's shortage invoice (REP_SHORTAGE): the rep's branch price, else the
    product's — never a price list (customer, sector or general): an offer for the customers is not the rep's.
    The shortage invoice prices with this only (rep_shortage)."""
    return normal_unit_price(product, None, branch)


def is_generic_cash_customer(partner):
    """True when there is no real customer: no partner, or the walk-in «عميل نقدي» (Partner.is_cash_customer)."""
    from apps.tenant.partners.models import is_generic_cash_partner
    return is_generic_cash_partner(partner)


def discount_cap_error(user, header_pct, lines):
    """
    Core discount-cap rule (same tolerance/messages as complete_sale).
    ``lines`` is an iterable of (product_name, discount_pct). Returns an Arabic
    error message or None. Admins / a 100% cap are never limited.
    """
    max_discount_pct = max_discount_pct_for(user)
    if max_discount_pct is None:
        return None
    header_pct = Decimal(str(header_pct or 0))
    if header_pct > max_discount_pct + DISCOUNT_CAP_TOLERANCE:
        return (
            f'نسبة خصم الفاتورة ({header_pct:.2f}%) تتجاوز الحد الأقصى المسموح ({max_discount_pct:.2f}%). '
            'يتطلب ذلك صلاحية مدير.'
        )
    for product_name, line_pct in lines:
        line_pct = Decimal(str(line_pct or 0))
        if line_pct > max_discount_pct + DISCOUNT_CAP_TOLERANCE:
            return (
                f'الخصم على الصنف "{product_name}" ({line_pct:.2f}%) يتجاوز الحد الأقصى المسموح ({max_discount_pct:.2f}%). '
                'يتطلب ذلك صلاحية مدير.'
            )
    return None
