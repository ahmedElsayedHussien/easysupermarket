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
        ln.bonus_buy_qty, ln.bonus_free_qty, ln.bonus_max = promo.buy_qty, promo.free_qty, promo.max_free_per_invoice
        ln.save(update_fields=['bonus_buy_qty', 'bonus_free_qty', 'bonus_max'])


def _floor(x):
    from decimal import ROUND_FLOOR
    return x.to_integral_value(rounding=ROUND_FLOOR)


def bonus_position(parent, return_lines=()):
    """For each promotion that gave a bonus on ``parent`` (a posted SALE): {promotion_id: {promotion, line, given,
    back, held, due, need}} after its posted returns AND ``return_lines`` (the lines of a return being made).
    The rule is the one snapshotted on the bonus line at posting (bonus_buy_qty / bonus_free_qty / bonus_max) — never
    the promotion as it is now. due = floor(paid still with the customer / buy) × free, capped; need = what the
    customer still holds beyond it and must give back with this return."""
    bonus_lines = list(parent.lines.filter(is_bonus=True).select_related('promotion', 'uom'))
    if not bonus_lines:
        return {}
    paid = list(parent.lines.filter(is_bonus=False).select_related('uom'))
    returned = list(InvoiceLine.objects.filter(invoice__parent_invoice=parent, invoice__status=Invoice.POSTED,
                                               invoice__invoice_type=Invoice.RETURN_SALE).select_related('uom'))
    extra = [ln for ln in return_lines if ln.pk is None or ln.invoice.status != Invoice.POSTED]
    out = {}
    for pid in {ln.promotion_id for ln in bonus_lines}:
        mine = [ln for ln in bonus_lines if ln.promotion_id == pid]
        first = mine[0]
        buy_product = first.promotion.buy_product_id
        sold = sum((_base_qty(ln) for ln in paid if ln.product_id == buy_product), ZERO)
        paid_back = sum((_base_qty(ln) for ln in returned + extra if not ln.is_bonus and ln.product_id == buy_product),
                        ZERO)
        given = sum((_base_qty(ln) for ln in mine), ZERO)
        back = sum((_base_qty(ln) for ln in returned + extra if ln.is_bonus and ln.promotion_id == pid), ZERO)
        buy, free = first.bonus_buy_qty or first.promotion.buy_qty, first.bonus_free_qty or first.promotion.free_qty
        due = _floor(max(sold - paid_back, ZERO) / buy) * free
        if first.bonus_max is not None:
            due = min(due, first.bonus_max)
        due = min(due, given)
        held = given - back
        out[pid] = {'promotion': first.promotion, 'line': first, 'given': given, 'back': back, 'held': held,
                    'due': due, 'need': max(held - due, ZERO)}
    return out


def add_required_bonus_returns(return_invoice, customer_has_bonus=True):
    """On a draft return of a sale that carried a bonus: add the bonus lines the customer must give back with it (the
    screens add them by themselves). When the customer no longer has the bonus, the return is refused — the decision
    is to refuse, not to take its value off the return."""
    parent = return_invoice.parent_invoice if return_invoice.parent_invoice_id else None
    if parent is None:
        return []
    lines = list(return_invoice.lines.select_related('uom'))
    added = []
    for pid, pos in bonus_position(parent, lines).items():
        if pos['need'] <= 0:
            continue
        if not customer_has_bonus:
            raise ValidationError(f'المرتجع ده لازم يرجّع معاه {pos["need"].normalize():f} بونص («{pos["promotion"].name}») '
                                  '— والعميل مش معاه البونص، فالمرتجع مرفوض.')
        src = pos['line']
        added.append(InvoiceLine.objects.create(
            invoice=return_invoice, original_line=src, product=src.product, quantity=pos['need'],
            unit_price=src.unit_price, discount_pct=Decimal('100'), tax_rate=src.tax_rate, wht_rate=src.wht_rate,
            is_bonus=True, promotion=src.promotion, bonus_buy_qty=src.bonus_buy_qty, bonus_free_qty=src.bonus_free_qty,
            bonus_max=src.bonus_max, return_condition=(lines[0].return_condition if lines else InvoiceLine.SOUND)))
        InvoiceLine.objects.filter(pk=src.pk).update(returned_quantity=src.returned_quantity + pos['need'])
    return added


def check_unattached_return(invoice, lines):
    """A return WITHOUT invoice of a product that is the buy product of a promotion: refused when the customer got a
    bonus on it in a posted sale of the last SystemSetting.bonus_return_lookback_days days that he still holds —
    it must go back on that invoice (else the bonus stays with him). Older invoices: the return goes through."""
    import datetime
    from django.utils import timezone
    from apps.tenant.core.models import SystemSetting
    days = int(getattr(SystemSetting.get_settings(), 'bonus_return_lookback_days', 30) or 0)
    products = {ln.product_id for ln in lines if not ln.is_bonus}
    if not products or not invoice.partner_id or days <= 0:
        return
    since = timezone.localdate() - datetime.timedelta(days=days)
    sales = (Invoice.objects.filter(partner_id=invoice.partner_id, invoice_type=Invoice.SALE, status=Invoice.POSTED,
                                    date__gte=since, lines__is_bonus=True,
                                    lines__promotion__buy_product_id__in=list(products))
             .distinct().order_by('-date', '-id'))
    for sale in sales:
        for pos in bonus_position(sale).values():
            if pos['held'] > 0 and pos['promotion'].buy_product_id in products:
                raise ValidationError(f'الصنف ده عليه بونص في الفاتورة {sale.invoice_number} — رجّعه على الفاتورة.')


def check_bonus_returns(invoice, lines):
    """A return posted: bonus lines only against their sale and never more than given; a return of a sale with a
    bonus must give back what the customer would hold beyond what he still earns; a return WITHOUT invoice of a
    promotion's product is checked against the customer's recent bonuses."""
    parent = invoice.parent_invoice if invoice.parent_invoice_id else None
    if parent is None:
        if any(ln.is_bonus for ln in lines):
            raise ValidationError('مرتجع البونص لازم يكون على فاتورته.')
        check_unattached_return(invoice, lines)
        return
    for ln in lines:
        if ln.is_bonus and (not ln.promotion_id or Decimal(str(ln.discount_pct or 0)) != Decimal('100')):
            raise ValidationError(f'سطر مرتجع البونص "{ln.product.name}" لازم يكون مجاني ومن عرض.')
    for pid, pos in bonus_position(parent, lines).items():
        if pos['back'] > pos['given']:
            raise ValidationError(f'البونص الراجع أكتر من اللي اتسلم («{pos["promotion"].name}»).')
        if pos['need'] > 0:
            raise ValidationError(f'المرتجع ده لازم يرجّع معاه {pos["need"].normalize():f} بونص («{pos["promotion"].name}»).')
    if any(ln.is_bonus for ln in lines) and not bonus_position(parent):
        raise ValidationError('الفاتورة دي مفيهاش بونص يرجع.')
