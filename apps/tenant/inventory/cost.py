"""THE rule of a product's unit cost where no batch tells it (a surplus, a return without its sale, an opening
balance without a cost, a deficit sold below zero …):

    cost_of(product, warehouse)
        1. the warehouse's own average (its batches in stock)
        2. else the company's average over the SOUND warehouses (the damaged ones never price sound goods)
        3. else the last purchase price
        4. else 0
    a damaged-goods warehouse: ITS OWN batches' average only (0 when it has none) — never a substitute.

average_cost(product, warehouse=None): the weighted average of the batches in stock (None = the sound warehouses,
like Product.get_stock), 0 when there are none.
"""
from decimal import Decimal

from django.db import models
from django.db.models import F, Sum

from apps.tenant.core.money import unit

ZERO = Decimal('0')


def average_cost(product, warehouse=None):
    from .models import InventoryBatch
    qs = InventoryBatch.objects.filter(product=product, quantity_remaining__gt=ZERO)
    qs = qs.filter(warehouse=warehouse) if warehouse is not None else qs.exclude(warehouse__is_damaged=True)
    agg = qs.aggregate(q=Sum('quantity_remaining'),
                       v=Sum(F('quantity_remaining') * F('unit_cost'),
                             output_field=models.DecimalField(max_digits=30, decimal_places=8)))
    qty = agg['q'] or ZERO
    return unit((agg['v'] or ZERO) / qty) if qty else ZERO


def cost_of(product, warehouse=None):
    from .inventory_account import is_damaged_store
    if warehouse is not None and is_damaged_store(warehouse):
        return average_cost(product, warehouse)
    if warehouse is not None:
        cost = average_cost(product, warehouse)
        if cost:
            return cost
    return average_cost(product) or Decimal(str(product.last_purchase_price or 0)) or ZERO


def _averages(product_ids, warehouse=None):
    from .models import InventoryBatch
    qs = InventoryBatch.objects.filter(product_id__in=product_ids, quantity_remaining__gt=ZERO)
    qs = qs.filter(warehouse=warehouse) if warehouse is not None else qs.exclude(warehouse__is_damaged=True)
    rows = qs.order_by().values('product_id').annotate(
        q=Sum('quantity_remaining'),
        v=Sum(F('quantity_remaining') * F('unit_cost'), output_field=models.DecimalField(max_digits=30, decimal_places=8)))
    return {r['product_id']: unit(r['v'] / r['q']) for r in rows if r['q']}


def costs_of(products, warehouse=None):
    """{product id: cost_of(product, warehouse)} for many products in a few queries (a list's cost column).
    ``products``: Product objects or dicts with 'id' and 'last_purchase_price'."""
    from .inventory_account import is_damaged_store
    def get(p, key):
        return p[key] if isinstance(p, dict) else getattr(p, key)
    products = list(products)
    ids = [get(p, 'id') for p in products]
    if warehouse is not None and is_damaged_store(warehouse):
        own = _averages(ids, warehouse)
        return {i: own.get(i, ZERO) for i in ids}
    out = _averages(ids, warehouse) if warehouse is not None else {}
    missing = [i for i in ids if not out.get(i)]
    if missing:
        out.update(_averages(missing))
    for p in products:
        if not out.get(get(p, 'id')):
            out[get(p, 'id')] = Decimal(str(get(p, 'last_purchase_price') or 0)) or ZERO
    return out
