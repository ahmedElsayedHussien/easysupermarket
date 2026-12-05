"""
سطور البونص («🎁 بونص») on a sale — the rep app and the office only (Invoice.source REP_APP / OFFICE); never the POS,
a rep shortage invoice or an invoice whose source is not known.

- bonus_price: the price the bonus line shows — the paid line's price of the same product on the invoice, else the
  customer's sale price for this channel (the pricing engine, never the POS margin).
- make_bonus_line: a free line of a promotion (discount 100% → net 0, tax 0; the invoice discount never applies).
- check_bonus_lines (confirm_invoice): re-computes the bonus on the invoice's date and branch — more than earned is
  refused, a bonus line without its promotion too — and snapshots the rule on each bonus line.
- check_bonus_returns (confirm_invoice): until returns of bonus exist, a return of a bonus line, or from an invoice
  carrying a bonus, is refused (it would break the promotion's condition).
"""
from decimal import Decimal

from django.core.exceptions import ValidationError

from apps.tenant.pricing.promotions import OFFICE, REP_APP, compute_bonus

from .models import Invoice, InvoiceLine

ZERO = Decimal('0')
CHANNEL_OF_SOURCE = {Invoice.SOURCE_OFFICE: OFFICE, Invoice.SOURCE_REP_APP: REP_APP}


def channel_of(invoice):
    """The promotions' channel of an invoice, or None (POS, rep shortage, unknown: no bonus)."""
    return CHANNEL_OF_SOURCE.get(invoice.source)


def bonus_price(invoice, product):
    """Price of ONE base unit of ``product`` for its bonus line: the paid line of the same product on the invoice
    (its price per base unit), else the customer's sale price from the pricing engine (no POS margin)."""
    paid = (InvoiceLine.objects.filter(invoice=invoice, product=product, is_bonus=False).select_related('uom')
            .order_by('id').first())
    if paid is not None:
        factor = Decimal(str(paid.factor or 1))
        return (paid.unit_price / factor) if factor else paid.unit_price
    from .views import _pos_unit_price
    return _pos_unit_price(product, None, invoice.partner, invoice.branch, Decimal('1'))[0]


def make_bonus_line(invoice, promotion, qty):
    """A free bonus line of ``promotion`` (``qty`` in base units) on a draft ``invoice``."""
    product = promotion.free_product
    return InvoiceLine.objects.create(
        invoice=invoice, product=product, quantity=Decimal(str(qty)), unit_price=bonus_price(invoice, product),
        discount_pct=Decimal('100'), tax_rate=product.tax_rate or ZERO, is_bonus=True, promotion=promotion,
        bonus_buy_qty=promotion.buy_qty, bonus_free_qty=promotion.free_qty)


def _base_qty(line):
    return (line.quantity or ZERO) * Decimal(str(line.factor or 1))


def check_bonus_lines(invoice, lines):
    """The bonus lines of a SALE about to be posted: allowed source, each with its promotion and free, not more than
    the invoice earns (per product) on its date and branch. Snapshots buy / free quantity on each bonus line."""
    bonus = [ln for ln in lines if ln.is_bonus]
    if not bonus:
        return
    channel = channel_of(invoice)
    if channel is None:
        raise ValidationError('البونص لتطبيق المندوب وفاتورة المكتب بس — مش لنقطة البيع ولا فواتير العجز.')
    for ln in bonus:
        if not ln.promotion_id:
            raise ValidationError(f'سطر بونص "{ln.product.name}" من غير عرض.')
        if (ln.subtotal or ZERO) != ZERO or Decimal(str(ln.discount_pct or 0)) != Decimal('100'):
            raise ValidationError(f'سطر البونص "{ln.product.name}" لازم يكون مجاني (خصم 100%).')
    earned_by_product, promos = {}, {}
    for e in compute_bonus(lines, invoice.branch_id, channel, invoice.date):
        earned_by_product[e['free_product'].pk] = earned_by_product.get(e['free_product'].pk, ZERO) + e['free_qty']
        promos[e['promotion'].pk] = e['promotion']
    given = {}
    for ln in bonus:
        given[ln.product_id] = given.get(ln.product_id, ZERO) + _base_qty(ln)
        if ln.promotion_id not in promos or promos[ln.promotion_id].free_product_id != ln.product_id:
            raise ValidationError(f'البونص أكتر من المستحق: "{ln.product.name}".')
    for pid, qty in given.items():
        if qty > earned_by_product.get(pid, ZERO):
            name = next(ln.product.name for ln in bonus if ln.product_id == pid)
            raise ValidationError(f'البونص أكتر من المستحق: "{name}" — المستحق '
                                  f'{earned_by_product.get(pid, ZERO).normalize():f} والمكتوب {qty.normalize():f}.')
    from apps.tenant.accounting.promotions_account import promotions_account
    promotions_account()                         # mapped, or the clear error — never to cost of sales unnoticed
    for ln in bonus:
        promo = promos[ln.promotion_id]
        ln.bonus_buy_qty, ln.bonus_free_qty = promo.buy_qty, promo.free_qty
        ln.save(update_fields=['bonus_buy_qty', 'bonus_free_qty'])


def check_bonus_returns(invoice, lines):
    """Until returns of bonus exist: no return of a bonus line, and no return from an invoice carrying a bonus."""
    if any(ln.original_line_id and ln.original_line.is_bonus for ln in lines) or any(ln.is_bonus for ln in lines):
        raise ValidationError('مرتجع البونص لسه مش متاح.')
    parent = invoice.parent_invoice if invoice.parent_invoice_id else None
    if parent is not None and parent.lines.filter(is_bonus=True).exists():
        raise ValidationError('المرتجع من فاتورة فيها بونص لسه مش متاح — هيتاح مع مرتجع البونص.')
