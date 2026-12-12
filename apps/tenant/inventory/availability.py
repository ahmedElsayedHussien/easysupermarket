"""
قاعدة المخزون من مكان واحد — what may be sold and how much is there, for every screen and service:

    negative_allowed(product)   a service always; else the company's «البيع بالسالب» or the product's own flag
    available_qty(product, warehouse, *, exclude_expired=True, minus_reserved=False)
                                the quantity in the base unit: the batches (expired ones left out unless asked) and
                                the unsold serials; ``minus_reserved``: less what open (PENDING) unloading requests
                                hold in the warehouse (a rep's van)
    available_map(products, warehouse, …)   the same for many products in a few queries ({product id: qty})

The invoice service, the office sale, the rep's van and the point of sale all ask here (never their own sums).
"""
from decimal import Decimal

ZERO = Decimal('0')


def global_negative_stock_allowed():
    """The company's «السماح بالبيع بالسالب» — read it ONCE per document and pass it down (allow_global=…)."""
    from apps.tenant.core.models import SystemSetting
    return bool(getattr(SystemSetting.get_settings(), 'allow_negative_stock', False))


def negative_allowed(product, allow_global=None):
    """May ``product`` be sold beyond its stock: a service always (it has none); else the company's setting or the
    product's own flag."""
    if getattr(product, 'product_type', None) == 'SERVICE':
        return True
    if allow_global is None:
        allow_global = global_negative_stock_allowed()
    return bool(allow_global or getattr(product, 'allow_negative_stock', False))


def available_map(products, warehouse, *, exclude_expired=True, minus_reserved=False):
    """{product id: available quantity (base unit)} in ``warehouse`` — see the module's docstring. A service or a
    product with nothing there is simply absent (0)."""
    from django.db.models import Count, Sum
    from django.utils import timezone
    from apps.tenant.inventory.models import InventoryBatch, SerialItem
    if warehouse is None:
        return {}
    serial_ids = {p.pk for p in products if p.product_type == 'SERIALIZED'}
    other_ids = {p.pk for p in products if p.product_type not in ('SERIALIZED', 'SERVICE')}
    out = {}
    if other_ids:
        batches = InventoryBatch.objects.filter(product_id__in=other_ids, warehouse=warehouse)
        whole = dict(batches.order_by().values('product_id').annotate(t=Sum('quantity_remaining'))
                     .values_list('product_id', 't'))
        if exclude_expired:
            expired = dict(batches.filter(quantity_remaining__gt=0, expiry_date__lt=timezone.localdate())
                           .order_by().values('product_id').annotate(t=Sum('quantity_remaining'))
                           .values_list('product_id', 't'))
        else:
            expired = {}
        held = {}
        if minus_reserved:
            from apps.tenant.invoicing.van_services import held_in
            held = held_in(warehouse.pk, list(whole))
        for pid, total in whole.items():
            total = total or ZERO
            good = total - (expired.get(pid) or ZERO)
            # what open unloading requests hold may be the expired goods themselves: never below what's free
            out[pid] = min(good, total - (held.get(pid) or ZERO)) if minus_reserved else good
    if serial_ids:
        out.update((pid, Decimal(n)) for pid, n in SerialItem.objects.filter(
            product_id__in=serial_ids, warehouse=warehouse, is_sold=False)
            .order_by().values('product_id').annotate(n=Count('id')).values_list('product_id', 'n'))
    return out


def available_qty(product, warehouse, *, exclude_expired=True, minus_reserved=False):
    """One product's available quantity (base unit) in ``warehouse`` (available_map)."""
    return available_map([product], warehouse, exclude_expired=exclude_expired,
                         minus_reserved=minus_reserved).get(product.pk, ZERO)
