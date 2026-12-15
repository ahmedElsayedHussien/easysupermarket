"""
PricingEngineService:
Resolves effective selling price for products using a strict hierarchy:
  1. CUSTOMER: the customer's own active price list.
  2. SECTOR: his sector's active price list.
  3. GENERAL: a general / seasonal active price list — any customer, the walk-in one (or none) too.
  4. DEFAULT: the branch price, else the product card's sale price.
A list limited to branches (PriceList.branches) counts only when one of them is selling.

Units of measure:
  - PriceListItem.uom is an inventory.UnitOfMeasure. An item with uom=NULL (or the product's base unit) is a
    base-unit price.
  - Without a uom only base-unit items are considered.
  - With a uom, a uom-specific item wins; otherwise the base-unit item is used and scaled by the
    product's ProductUoM.conversion_factor. Percentage discounts of uom-specific items are applied
    to (base price x conversion factor).
  - min_quantity is in the item's own unit: a base-unit item compares with quantity x factor, a uom-specific
    item with the quantity as it is.
"""
from decimal import Decimal
from django.utils import timezone
from django.db.models import F, Q
from apps.tenant.pricing.models import PriceList, PriceListItem
from apps.tenant.core.money import money, unit


CUSTOMER, SECTOR, GENERAL = PriceList.CUSTOMER, PriceList.SECTOR, PriceList.GENERAL
TIER_ORDER = (CUSTOMER, SECTOR, GENERAL)          # pos.js applyTierPrice goes in the same order


def _active_lists(qs, as_of_date, branch=None):
    """The lists in force on the date for the selling branch (no branch: only those of every branch)."""
    in_branch = Q(branches__isnull=True)
    if branch is not None:
        in_branch |= Q(branches=branch)
    return qs.filter(is_active=True).filter(
        Q(start_date__isnull=True) | Q(start_date__lte=as_of_date),
        Q(end_date__isnull=True) | Q(end_date__gte=as_of_date)
    ).filter(in_branch)


def _tier_lists(partner, branch, as_of_date):
    """[(tier, its active lists)] for the customer (None: the walk-in), the strongest tier first."""
    out = []
    if partner and getattr(partner, 'partner_type', None) in ('CUSTOMER', 'BOTH'):
        out.append((CUSTOMER, PriceList.objects.filter(list_type=CUSTOMER, partner=partner)))
    sector = getattr(partner, 'sector', None) if partner else None
    if sector and getattr(sector, 'is_active', True):
        out.append((SECTOR, PriceList.objects.filter(list_type=SECTOR, sector=sector)))
    out.append((GENERAL, PriceList.objects.filter(list_type=GENERAL)))
    return [(tier, _active_lists(qs, as_of_date, branch)) for tier, qs in out]


def _tier_look(tier, partner, price_list_name):
    """(tier_display, colour, badge text, badge class) of a tier."""
    if tier == CUSTOMER:
        return f'سعر خاص للعميل ({partner.name})', '#ff7300', 'سعر عميل خاص ⭐', 'badge-orange'
    if tier == SECTOR:
        return f'سعر قطاع: {partner.sector.name}', '#00e5ff', f'قطاع {partner.sector.name} 🏢', 'badge-info'
    return f'قايمة عامة: {price_list_name}', '#b388ff', 'قايمة عامة 🌐', 'badge-success'


def _normalize_uom(product, uom):
    """
    Accepts a UnitOfMeasure, a ProductUoM, or None.
    Returns (UnitOfMeasure|None, conversion factor Decimal).
    """
    if uom is None:
        return None, Decimal('1')
    # ProductUoM instance (has .uom and .conversion_factor)
    if hasattr(uom, 'conversion_factor') and hasattr(uom, 'uom_id'):
        factor = Decimal(str(uom.conversion_factor or 1))
        return uom.uom, (factor if factor > 0 else Decimal('1'))
    # an error here comes out: swallowing it priced a carton as one piece (factor 1) without anyone noticing
    from apps.tenant.inventory.models import ProductUoM
    factor = Decimal('1')
    puom = ProductUoM.objects.filter(product=product, uom=uom).only('conversion_factor').first()
    if puom and puom.conversion_factor and puom.conversion_factor > 0:
        factor = Decimal(str(puom.conversion_factor))
    return uom, factor


# highest quantity break first, then the list's priority, then the newest start date (none = the oldest), then the
# newest created. get_customer_price_tiers sends the items in this order and pos.js keeps it (a stable sort).
_LIST_ORDER = ('-priority', F('start_date').desc(nulls_last=True), '-created_at', '-id')
_ITEM_ORDER = ('-min_quantity', '-price_list__priority', F('price_list__start_date').desc(nulls_last=True),
               '-price_list__created_at', '-price_list_id')


def _base_uom_id(product):
    from apps.tenant.inventory.models import ProductUoM
    return ProductUoM.objects.filter(product=product, is_base=True).values_list('uom_id', flat=True).first()


def _match_item(item_qs, uom, quantity, factor, base_uom_id=None):
    """Pick the best item for ``quantity`` of the requested unit. Returns (item, is_uom_specific)."""
    if uom is not None and uom.pk != base_uom_id:
        uom_item = item_qs.filter(uom=uom, min_quantity__lte=quantity).order_by(*_ITEM_ORDER).first()
        if uom_item:
            return uom_item, True
    base_unit = Q(uom__isnull=True)
    if base_uom_id:
        base_unit |= Q(uom_id=base_uom_id)
    return item_qs.filter(base_unit, min_quantity__lte=quantity * factor).order_by(*_ITEM_ORDER).first(), False


def overlapping_lists(price_list):
    """(others, winner): the other lists in force of the same type, for the same customer / sector, in a shared
    period and branch — and the one that wins a product priced in all of them at the same quantity."""
    today = timezone.localdate()
    if not price_list.is_active or (price_list.end_date and price_list.end_date < today):
        return [], price_list
    qs = PriceList.objects.filter(is_active=True, list_type=price_list.list_type, partner_id=price_list.partner_id,
                                  sector_id=price_list.sector_id)
    qs = qs.filter(Q(end_date__isnull=True) | Q(end_date__gte=max(today, price_list.start_date or today)))
    if price_list.end_date:
        qs = qs.filter(Q(start_date__isnull=True) | Q(start_date__lte=price_list.end_date))
    mine = {b.pk for b in price_list.branches.all()}
    ranked = []
    for other in qs.order_by(*_LIST_ORDER).prefetch_related('branches'):
        theirs = {b.pk for b in other.branches.all()}
        if other.pk == price_list.pk or not mine or not theirs or mine & theirs:
            ranked.append(other)
    return [o for o in ranked if o.pk != price_list.pk], (ranked[0] if ranked else price_list)


class PricingEngineService:
    @classmethod
    def get_effective_price(
        cls,
        product,
        partner=None,
        branch=None,
        uom=None,
        quantity=Decimal('1'),
        as_of_date=None,
        price_per_uom=False,
    ) -> dict:
        """
        Calculates and returns the effective price for a product.

        Returns a dictionary with:
          - price: Decimal final unit price (see note below)
          - unit_price: Decimal price of ONE requested uom (base unit when uom is None)
          - base_unit_price: Decimal unit_price / uom_factor
          - uom_factor: Decimal conversion factor of the requested uom (1 for base unit)
          - price_is_per_uom: bool, whether `price` is per requested uom (True) or per base unit
          - tier: 'CUSTOMER' | 'SECTOR' | 'GENERAL' | 'DEFAULT'
          - tier_display: Human-readable Arabic label of the price source
          - price_list_name: Name of the active price list applied (or None)
          - original_price: Decimal base price of the product (same unit as `price`)
          - discount_amount: Decimal savings per unit compared to default price (same unit as `price`)
          - discount_percentage: Decimal percentage saved
          - badge_color: Color hint for UI display

        Note on `price` (backward compatibility): with price_per_uom=False (default) `price`
        keeps its historical meaning: per base unit, except for a uom-specific FIXED item where it
        is the custom price of that uom. New callers should pass price_per_uom=True or use
        `unit_price`, which is always the price of one requested uom.
        """
        if as_of_date is None:
            as_of_date = timezone.localdate()

        try:
            quantity = Decimal(str(quantity or 1))
        except Exception:
            quantity = Decimal('1')
        if not quantity.is_finite() or quantity <= Decimal('0'):
            quantity = Decimal('1')

        uom, factor = _normalize_uom(product, uom)

        # Determine base product price (branch price if available, else product.sale_price)
        if branch and hasattr(product, 'get_price_for_branch'):
            base_price = Decimal(str(product.get_price_for_branch(branch) or 0))
        else:
            base_price = Decimal(str(getattr(product, 'sale_price', Decimal('0')) or 0))

        unit_original = base_price * factor

        def _result(tier, tier_display, item, unit_price, uom_specific, badge_color, badge_text, badge_class):
            unit_price = Decimal(str(unit_price))
            if price_per_uom:
                price, original, is_per_uom = unit_price, unit_original, True
            elif uom_specific and item is not None and item.pricing_method == PriceListItem.FIXED:
                # historical behaviour: custom price of the specific uom returned as-is
                price, original, is_per_uom = unit_price, unit_original, True
            else:
                price = (unit_price / factor) if factor != 1 else unit_price
                price = unit(price)
                original, is_per_uom = base_price, False
            discount_amount = max(Decimal('0'), original - price)
            discount_pct = money((discount_amount / original) * Decimal('100')) if original > 0 else Decimal('0')
            return {
                'price': price,
                'unit_price': unit(unit_price),
                'base_unit_price': unit(unit_price / factor) if factor else unit_price,
                'uom_factor': factor,
                'price_is_per_uom': is_per_uom,
                'tier': tier,
                'tier_display': tier_display,
                'price_list_name': item.price_list.name if item is not None else None,
                'price_list_id': item.price_list.id if item is not None else None,
                'original_price': original,
                'discount_amount': discount_amount,
                'discount_percentage': discount_pct,
                'badge_color': badge_color,
                'badge_text': badge_text,
                'badge_class': badge_class,
            }

        def _unit_price_for(item, uom_specific):
            if uom_specific:
                return item.calculate_price(unit_original)
            return item.calculate_price(base_price) * factor

        # CUSTOMER -> SECTOR -> GENERAL: the first tier with a matching item wins
        base_uom_id = _base_uom_id(product)
        for tier, lists_qs in _tier_lists(partner, branch, as_of_date):
            item_qs = PriceListItem.objects.filter(price_list__in=lists_qs, product=product).select_related('price_list')
            item, uom_specific = _match_item(item_qs, uom, quantity, factor, base_uom_id)
            if item:
                display, color, badge, badge_class = _tier_look(tier, partner, item.price_list.name)
                return _result(tier, display, item, _unit_price_for(item, uom_specific), uom_specific,
                               color, badge, badge_class)

        # ---------------------------------------------------------------------
        # DEFAULT: the branch / product card price (السعر الافتراضي للصنف)
        # ---------------------------------------------------------------------
        res = _result(
            'DEFAULT', 'سعر الصنف الافتراضي', None, unit_original, False,
            '#94a3b8', 'سعر افتراضي 📦', 'badge-secondary',
        )
        res['discount_amount'] = Decimal('0.00')
        res['discount_percentage'] = Decimal('0.00')
        return res

    @classmethod
    def get_customer_price_tiers(cls, partner, branch=None, as_of_date=None) -> dict:
        """
        Returns product_id (str) -> list of tiers, each:
            {
              'tier': 'CUSTOMER' | 'SECTOR' | 'GENERAL',
              'uom_id': UnitOfMeasure id or None (None = base unit),
              'min_quantity': float,
              'price': float   # price of ONE unit of uom_id (base unit when None)
              'base_price': float  # product base price of one unit of uom_id
              'pricing_method': 'FIXED' | 'DISCOUNT',
              'discount_percentage': float | None,
              'price_list_name': str, 'priority': int,
              'badge_text': str, 'badge_color': str,
            }
        ``partner`` None (the walk-in customer): the GENERAL tiers only.
        Selection rule (same as get_effective_price): for a cart line with quantity q of unit u (factor f):
        CUSTOMER tiers, then SECTOR, then GENERAL; within a tier prefer uom_id == u with min_quantity <= q, else
        uom_id None with min_quantity <= q x f (scaled by the factor); pick the highest min_quantity — on a tie the
        first in the list (_ITEM_ORDER: the priority, then the newest).
        """
        if as_of_date is None:
            as_of_date = timezone.localdate()
        from apps.tenant.inventory.models import Product, ProductUoM

        # All items first, then branch prices and unit factors for their products in
        # 2 queries (not one query per product / per unit).
        sources = [(tier, list(PriceListItem.objects.filter(price_list__in=lists_qs)
                               .select_related('product', 'price_list').order_by('product_id', *_ITEM_ORDER)))
                   for tier, lists_qs in _tier_lists(partner, branch, as_of_date)]
        product_ids = {item.product_id for _, items in sources for item in items}
        branch_prices = Product.branch_price_map(product_ids, branch) if branch else {}
        factor_cache, base_units = {}, set()
        for pid, uom_id, f, is_base in ProductUoM.objects.filter(product_id__in=product_ids).values_list(
                'product_id', 'uom_id', 'conversion_factor', 'is_base'):
            if is_base:
                base_units.add((pid, uom_id))
            factor_cache[(pid, uom_id)] = Decimal(str(f)) if f and f > 0 else Decimal('1')

        tiers = {}
        for tier_name, items in sources:
            for item in items:
                pid = item.product_id
                base = Decimal(str(branch_prices.get(pid, item.product.sale_price) or 0))
                uom_id = None if (pid, item.uom_id) in base_units else item.uom_id      # the base unit = no unit
                factor = factor_cache.get((pid, uom_id), Decimal('1')) if uom_id else Decimal('1')
                _, color, badge, _ = _tier_look(tier_name, partner, item.price_list.name)
                unit_base = base * factor
                tiers.setdefault(str(pid), []).append({
                    'tier': tier_name,
                    'uom_id': uom_id,
                    'min_quantity': float(item.min_quantity or 0),
                    'price': float(item.calculate_price(unit_base)),
                    'base_price': float(unit_base),
                    'pricing_method': item.pricing_method,
                    'discount_percentage': float(item.discount_percentage) if item.discount_percentage is not None else None,
                    'price_list_name': item.price_list.name,
                    'priority': item.price_list.priority,
                    'badge_text': badge,
                    'badge_color': color,
                })
        return tiers

    @classmethod
    def get_customer_price_map(cls, partner, branch=None, as_of_date=None, include_tiers=True, tiers=None) -> dict:
        """
        Returns a dictionary mapping product_id (str) -> {
            'price': float,            # price for quantity 1 of the BASE unit (legacy meaning)
            'original_price': float,
            'tier': 'CUSTOMER' | 'SECTOR' | 'GENERAL',
            'badge_text': str,
            'badge_color': str,
            'price_list_name': str,
            'tiers': [...],            # all tiers of the product (see get_customer_price_tiers)
        }
        Only products that have a base-unit (uom NULL) item applicable at quantity 1 get an entry
        in this map; quantity-break and unit-specific prices are exposed via 'tiers' (and via
        get_customer_price_tiers for products without a qty-1 base price).
        CUSTOMER items override SECTOR items, and those override GENERAL items.
        """
        if tiers is None:   # callers that already have the tiers pass them (no second computation)
            tiers = cls.get_customer_price_tiers(partner, branch=branch, as_of_date=as_of_date)
        if not tiers:
            return {}

        sector_name = getattr(getattr(partner, 'sector', None), 'name', '')
        prices_map = {}
        for pid, product_tiers in tiers.items():
            best = None
            for t in product_tiers:
                if t['uom_id'] is not None or t['min_quantity'] > 1:
                    continue
                if best is None:
                    best = t
                    continue
                # the strongest tier; within it the highest min_quantity (<= 1), on a tie the first (_ITEM_ORDER)
                rank = (-TIER_ORDER.index(t['tier']), t['min_quantity'])
                best_rank = (-TIER_ORDER.index(best['tier']), best['min_quantity'])
                if rank > best_rank:
                    best = t
            if best is None:
                continue
            badge_text, badge_color = {
                CUSTOMER: ('سعر خاص ⭐', '#ff7300'), SECTOR: (f'{sector_name} 🏢', '#00e5ff'),
                GENERAL: (best['badge_text'], best['badge_color'])}[best['tier']]
            entry = {
                'price': best['price'],
                'original_price': best['base_price'],
                'tier': best['tier'],
                'badge_text': badge_text,
                'badge_color': badge_color,
                'price_list_name': best['price_list_name'],
            }
            if include_tiers:
                entry['tiers'] = product_tiers
            prices_map[pid] = entry
        return prices_map
