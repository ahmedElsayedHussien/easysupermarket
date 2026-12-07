"""
Posting a multi-item stock transfer (one StockTransfer document, FIFO cost per line, all lines or none).
Used by the stock-transfer screen and by van loading / unloading (invoicing.van_services).
"""
from django.utils import timezone
import datetime
from decimal import Decimal

from django.db import transaction
from django.db.models import DecimalField, F, Sum

from .models import StockMovement, StockTransfer, StockTransferLine


def post_transfer(from_wh, to_wh, items, user=None, notes='', date=None, skip_expired=False, van_movement=False):
    """items: [{'product', 'uom' (ProductUoM|None), 'factor', 'qty' (in uom), 'base_qty'}].
    Raises ValueError('"<product>": <reason>') and moves nothing when one line can't move. A rep's van (or its
    damaged store) is moved only by van_services (``van_movement=True``: loading / unloading / damaged moves)."""
    from apps.tenant.services.fifo_engine import transfer_stock
    from .models import VAN_WAREHOUSE_MESSAGE, van_warehouse_ids
    if from_wh.pk == to_wh.pk:
        raise ValueError('لا يمكن التحويل من وإلى نفس المستودع.')
    if not van_movement and {from_wh.pk, to_wh.pk} & van_warehouse_ids():
        raise ValueError(VAN_WAREHOUSE_MESSAGE)
    from apps.tenant.services.fifo_engine import lock_order
    items = lock_order([i for i in items if i['base_qty'] > 0], key=lambda i: i['product'].pk)
    if not items:
        raise ValueError('مفيش كميات تتحوّل.')
    from .movement_date import stock_document_date
    date = date or timezone.localdate()
    with transaction.atomic(), stock_document_date(date):
        doc = StockTransfer.objects.create(date=date, from_warehouse=from_wh,
                                           to_warehouse=to_wh, notes=notes or '', created_by=user)
        total = Decimal('0')
        for item in items:
            product = item['product']
            try:
                transfer_stock(product, from_wh, to_wh, item['base_qty'], reference=doc.number,
                               skip_expired=skip_expired)
            except ValueError as e:
                raise ValueError(f'"{product.name}": {e}')
            cost = StockMovement.objects.filter(reference=doc.number, product=product,
                                                movement_type='TRANSFER_OUT').aggregate(
                c=Sum(F('quantity') * F('unit_cost'), output_field=DecimalField(max_digits=30, decimal_places=8))
            )['c'] or Decimal('0')
            StockTransferLine.objects.create(
                transfer=doc, product=product, uom=item.get('uom'), quantity=item['qty'],
                conversion_factor=item.get('factor') or Decimal('1'), base_quantity=item['base_qty'],
                unit_cost=(cost / item['base_qty']) if item['base_qty'] else Decimal('0'),
            )
            total += cost
        doc.total_cost = total
        doc.save(update_fields=['total_cost'])
    return doc


def post_van_transfer(*args, **kwargs):
    """post_transfer for van_services only: its loading / unloading / damaged moves may touch a rep's van."""
    return post_transfer(*args, van_movement=True, **kwargs)
