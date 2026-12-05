"""
البونص والعروض: «اشتري X خد Y مجانًا» — for the rep app and the office sale only (never the POS).

- validate_promotion / save_promotion: quantities > 0, active non-serial products, at least one channel, and no two
  active promotions on the same buy product with overlapping dates on a shared channel and branch.
- compute_bonus(lines, branch, channel, date): the bonus an invoice earns, in base units, from ONE query.
"""
from decimal import ROUND_FLOOR, Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

ZERO = Decimal('0')
REP_APP, OFFICE = 'rep_app', 'office'
CHANNELS = {REP_APP: 'for_rep_app', OFFICE: 'for_office'}


def _overlaps(a_from, a_to, b_from, b_to):
    """Two date ranges (None = open end) share at least a day."""
    return (a_to is None or b_from <= a_to) and (b_to is None or a_from <= b_to)


def validate_promotion(promo, branch_ids):
    """Raise ValidationError when ``promo`` (with ``branch_ids``, empty = every branch) is not valid."""
    errors = []
    if not promo.name or not promo.name.strip():
        errors.append('اكتب اسم العرض.')
    if not promo.buy_qty or promo.buy_qty <= 0 or not promo.free_qty or promo.free_qty <= 0:
        errors.append('كمية الشرط وكمية البونص لازم يكونوا أكبر من صفر.')
    if promo.max_free_per_invoice is not None and promo.max_free_per_invoice <= 0:
        errors.append('أقصى بونص في الفاتورة لازم يكون أكبر من صفر (أو فاضي).')
    if not (promo.for_rep_app or promo.for_office):
        errors.append('اختار قناة واحدة على الأقل: تطبيق المندوب أو فاتورة المكتب.')
    if promo.date_to and promo.date_to < promo.date_from:
        errors.append('تاريخ النهاية قبل تاريخ البداية.')
    for label, product in (('صنف الشرط', promo.buy_product), ('صنف البونص', promo.free_product)):
        if product is None:
            errors.append(f'اختار {label}.')
        elif not product.is_active:
            errors.append(f'{label} "{product.name}" مش نشط.')
        elif product.product_type in ('SERIALIZED', 'SERVICE'):
            errors.append(f'{label} "{product.name}" سيريال أو خدمة — مالوش عروض.')
    if errors:
        raise ValidationError(errors)
    if promo.is_active:
        from .models import Promotion
        branch_ids = set(branch_ids)
        others = (Promotion.objects.filter(is_active=True, buy_product_id=promo.buy_product_id)
                  .exclude(pk=promo.pk).prefetch_related('branches'))
        for other in others:
            shared_channel = (promo.for_rep_app and other.for_rep_app) or (promo.for_office and other.for_office)
            other_branches = {b.pk for b in other.branches.all()}
            shared_branch = not branch_ids or not other_branches or bool(branch_ids & other_branches)
            if shared_channel and shared_branch and _overlaps(promo.date_from, promo.date_to,
                                                              other.date_from, other.date_to):
                raise ValidationError(f'فيه عرض شغّال تاني على نفس الصنف في نفس الفترة والقناة والفرع: '
                                      f'«{other.name}» — وقّفه أو غيّر الفترة.')


LOCKED_WHEN_USED = ('buy_product_id', 'buy_qty', 'free_product_id', 'free_qty', 'max_free_per_invoice')


def check_used_promotion(promo):
    """A promotion already used on a posted invoice keeps its rule: buy / free product and quantity. The name, the
    end date, stopping it, its branches and channels may still change (they only touch what comes next)."""
    if promo.pk is None or not promotion_used(promo):
        return
    from .models import Promotion
    saved = Promotion.objects.filter(pk=promo.pk).values(*LOCKED_WHEN_USED).first()
    if saved and any(saved[f] != getattr(promo, f) for f in LOCKED_WHEN_USED):
        raise ValidationError('العرض ده اتستخدم في فواتير — اعمل عرض جديد بالشرط الجديد.')


def stop_promotion(promo):
    """Stopping never needs the full validation (a product of it may have been stopped since): is_active only."""
    promo.is_active = False
    promo.save(update_fields=['is_active'])
    return promo


def save_promotion(promo, branch_ids, user=None):
    """Validate and save ``promo`` with its branches (one transaction)."""
    check_used_promotion(promo)
    validate_promotion(promo, branch_ids)
    with transaction.atomic():
        if promo.pk is None and user is not None:
            promo.created_by = user
        promo.save()
        promo.branches.set(list(branch_ids))
    return promo


def promotion_used(promo):
    """True when a posted invoice carries a bonus line of this promotion (then it is only stopped, never deleted)."""
    from apps.tenant.invoicing.models import Invoice, InvoiceLine
    if not hasattr(InvoiceLine, 'promotion'):
        return False
    return InvoiceLine.objects.filter(promotion=promo, invoice__status=Invoice.POSTED).exists()


def base_quantities(lines):
    """{product_id: quantity in base units} of the non-bonus lines. Each line: a dict with product_id and base_qty
    (or quantity and conversion_factor), or an InvoiceLine-like object (product_id, quantity, factor, is_bonus)."""
    totals = {}
    for line in lines:
        if isinstance(line, dict):
            if line.get('is_bonus'):
                continue
            pid = line['product_id']
            qty = line.get('base_qty')
            if qty is None:
                qty = Decimal(str(line.get('quantity') or 0)) * Decimal(str(line.get('conversion_factor') or 1))
        else:
            if getattr(line, 'is_bonus', False):
                continue
            pid = line.product_id
            factor = getattr(line, 'factor', None) or getattr(line, 'conversion_factor', None) or Decimal('1')
            qty = (line.quantity or ZERO) * Decimal(str(factor))
        totals[pid] = totals.get(pid, ZERO) + Decimal(str(qty))
    return totals


def compute_bonus(lines, branch, channel, date):
    """[{promotion, free_product, free_qty}] the lines earn on ``date`` in ``branch`` for ``channel`` (rep_app /
    office): free = floor(qty / buy_qty) × free_qty, capped by max_free_per_invoice. Bonus lines never count toward
    a condition. ONE query for the promotions."""
    from .models import Promotion
    if channel not in CHANNELS:
        return []
    qty = base_quantities(lines)
    if not qty:
        return []
    branch_id = getattr(branch, 'pk', branch)
    promos = (Promotion.objects.filter(is_active=True, buy_product_id__in=list(qty), date_from__lte=date,
                                       **{CHANNELS[channel]: True})
              .filter(Q(date_to__isnull=True) | Q(date_to__gte=date))
              .filter(Q(branches__isnull=True) | Q(branches=branch_id))
              .select_related('free_product').distinct().order_by('pk'))
    out = []
    for promo in promos:
        times = (qty.get(promo.buy_product_id, ZERO) / promo.buy_qty).to_integral_value(rounding=ROUND_FLOOR)
        free = times * promo.free_qty
        if promo.max_free_per_invoice is not None:
            free = min(free, promo.max_free_per_invoice)
        if free > 0:
            out.append({'promotion': promo, 'free_product': promo.free_product, 'free_qty': free})
    return out
