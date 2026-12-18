"""The stock sources.

stock_movements: every StockMovement on its DOCUMENT date — in (+) / out (−) by its type (the item card's own
lists), the value is the movement's own (cost adjustments: value only).

stock_balance: a picture on one date ('as_of'). Today: the batches (InventoryBatch, negative ones included) AND
the serial-numbered units in a warehouse (a serial has no batch: each at its own cost) — the figure that matches
account 1140 (inventory.stock_value.stock_on_hand_value). An earlier date: the movements up to it (the quantity exact, the value = 1140 up to
that date)."""
from decimal import Decimal

from django.db.models import Count, F, Q, Value
from django.utils import timezone
from django.utils.functional import cached_property

from apps.tenant.inventory.stock_value import VALUE_IN_TYPES, VALUE_OUT_TYPES

from ..engine import dimensions as dims
from ..engine.datasets import Dataset, Dimension, Measure, Ratio, safe_div
from ..engine.expressions import plain_sum, signed_sum

COST_PERMISSION = 'core.view_cost_figures'
INVENTORY_PERMISSION = 'core.view_inventory_reports'

# the directions (inventory.stock_value — the item card's too); a cost adjustment moves value only (quantity 0)
IS_OUT = Q(movement_type__in=VALUE_OUT_TYPES)
IS_IN = Q(movement_type__in=VALUE_IN_TYPES)
MOVEMENT_TYPES = {
    'IN': 'شراء (وارد)', 'OUT': 'بيع (صادر)', 'RETURN_IN': 'مرتجع بيع (وارد)', 'RETURN_OUT': 'مرتجع شراء (صادر)',
    'TRANSFER_IN': 'تحويل وارد', 'TRANSFER_OUT': 'تحويل صادر', 'ADJUSTMENT_IN': 'تسوية جرد — زيادة',
    'ADJUSTMENT_OUT': 'تسوية جرد — عجز', 'OPENING_BALANCE': 'رصيد افتتاحي',
    'OPENING_ADJ_IN': 'تعديل رصيد أول المدة — زيادة', 'OPENING_ADJ_OUT': 'تعديل رصيد أول المدة — نقص',
    'CANCEL_IN': 'إلغاء بيع (رجوع للمخزن)', 'CANCEL_OUT': 'إلغاء مرتجع (خروج)',
    'COST_ADJ_IN': 'تسوية تكلفة — زيادة', 'COST_ADJ_OUT': 'تسوية تكلفة — نقص',
    'DISPOSAL_OUT': 'إعدام تالف', 'DISPOSAL_CANCEL': 'إلغاء محضر إعدام (رجوع)', 'SCRAP_OUT': 'بيع تالف / خردة',
}
VALUE = F('value')          # the movement's own value: the subsidiary ledger of 1140


def _branch_scoped(qs, request, allowed):
    from apps.tenant.core.access import filter_by_branch
    qs = filter_by_branch(qs, request, 'warehouse__branch')            # the user's branch scope, always
    return qs if allowed else qs.none()


def _stock_dimensions():
    return {
        'product': dims.product(),
        'category': dims.category(),
        'parent_category': dims.parent_category(),
        'brand': dims.brand(),
        'warehouse': dims.warehouse('warehouse'),
        'branch': dims.branch('warehouse__branch'),
        'warehouse_kind': dims.warehouse_kind('warehouse'),
    }


class StockMovements(Dataset):
    key = 'stock_movements'
    label = 'حركة المخزون'
    section = 'المخزون'
    permission = INVENTORY_PERMISSION
    date_field = 'document_date'
    search_fields = ('product__name', 'product__barcode', 'reference')
    default_dims = ('movement_type',)
    default_measures = ('qty_in', 'qty_out', 'net_qty', 'net_value', 'movements')

    def base_queryset(self, request):
        from apps.tenant.inventory.models import StockMovement
        return _branch_scoped(StockMovement.objects.all(), request, self.allowed(request.user))

    @cached_property
    def dimensions(self):
        return {
            **dims.dates('document_date'),
            **_stock_dimensions(),
            'movement_type': Dimension('نوع الحركة', 'movement_type', drill_filter='movement_type', kind='text',
                                       choices=MOVEMENT_TYPES),
            'user': dims.user('created_by', 'المستخدم'),
            'reason': dims.reason('reason__code', 'reason__name', ('STOCK_ADJ', 'RETURN')),
        }

    measures = {
        'qty_in': Measure('كمية وارد', lambda: plain_sum(F('quantity'), IS_IN), 'qty'),
        'qty_out': Measure('كمية صادر', lambda: plain_sum(F('quantity'), IS_OUT), 'qty'),
        'net_qty': Measure('صافي الكمية', lambda: signed_sum(F('quantity'), IS_OUT), 'qty'),
        'value_in': Measure('قيمة الوارد', lambda: plain_sum(VALUE, IS_IN), permission=COST_PERMISSION),
        'value_out': Measure('قيمة الصادر', lambda: plain_sum(VALUE, IS_OUT), permission=COST_PERMISSION),
        'net_value': Measure('صافي القيمة', lambda: signed_sum(VALUE, IS_OUT), permission=COST_PERMISSION),
        'movements': Measure('عدد الحركات', lambda: Count('id'), 'count'),
    }
    ratios = {}


# the balance from the batches (today) and from the movements (an earlier date): the same keys and labels
BATCH_VALUE = F('quantity_remaining') * F('unit_cost')
PRODUCTS = Measure('عدد الأصناف', format='count', nonzero_of='product', nonzero_by='qty')
FROM_BATCHES = {
    'qty': Measure('الكمية', lambda: plain_sum(F('quantity_remaining')), 'qty'),
    'value': Measure('القيمة', lambda: plain_sum(BATCH_VALUE), permission=COST_PERMISSION),
    'products': PRODUCTS,
}
FROM_SERIALS = {                       # a serial-numbered unit in a warehouse: quantity 1, its own cost
    'qty': Measure('الكمية', lambda: plain_sum(Value(Decimal('1'))), 'qty'),
    'value': Measure('القيمة', lambda: plain_sum(F('actual_cost')), permission=COST_PERMISSION),
    'products': PRODUCTS,
}
FROM_MOVEMENTS = {
    'qty': Measure('الكمية', lambda: signed_sum(F('quantity'), IS_OUT), 'qty'),
    'value': Measure('القيمة', lambda: signed_sum(VALUE, IS_OUT), permission=COST_PERMISSION),
    'products': PRODUCTS,
}


class StockBalance(Dataset):
    key = 'stock_balance'
    label = 'رصيد المخزون'
    section = 'المخزون'
    permission = INVENTORY_PERMISSION
    date_mode = 'as_of'
    default_period = 'today'
    date_field = 'document_date'
    search_fields = ('product__name', 'product__barcode')
    default_dims = ('category',)
    default_measures = ('qty', 'value', 'products')
    measures = FROM_BATCHES

    def base_queryset(self, request):
        from apps.tenant.inventory.models import InventoryBatch
        return _branch_scoped(InventoryBatch.objects.exclude(quantity_remaining=0), request,
                              self.allowed(request.user))

    def movements_until(self, request, day):
        from apps.tenant.inventory.models import StockMovement
        return _branch_scoped(StockMovement.objects.filter(document_date__lte=day), request,
                              self.allowed(request.user))

    def serials_in_stock(self, request):
        from apps.tenant.inventory.models import SerialItem
        return _branch_scoped(SerialItem.objects.filter(warehouse__isnull=False, is_sold=False, is_returned=False),
                              request, self.allowed(request.user))

    def source(self, request, date_from, date_to):
        """Today (or later): the batches. An earlier date: the movements up to the end of it."""
        if date_to >= timezone.localdate():
            return self.base_queryset(request), FROM_BATCHES
        return self.movements_until(request, date_to), FROM_MOVEMENTS

    def sources(self, request, date_from, date_to):
        """Today (or later): the batches AND the serial-numbered units in stock (a serialized product has no
        batch, so the two never share a product). An earlier date: the movements."""
        if date_to >= timezone.localdate():
            return [(self.base_queryset(request), FROM_BATCHES), (self.serials_in_stock(request), FROM_SERIALS)]
        return [self.source(request, date_from, date_to)]

    @cached_property
    def dimensions(self):
        return _stock_dimensions()

    ratios = {
        'avg_cost': Ratio('متوسط التكلفة', lambda v: safe_div(v['value'], v['qty']), ('value', 'qty'),
                          permission=COST_PERMISSION),
    }
