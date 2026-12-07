"""Query expressions shared by the engine's sources and the older reports."""
from decimal import Decimal

from django.db.models import DecimalField, F, Value
from django.db.models.functions import Coalesce

QTY = DecimalField(max_digits=24, decimal_places=8)


def base_qty(prefix=''):
    """An invoice line's quantity in the product's BASE unit: quantity × the factor saved on the line, else its
    unit's (an old line), else 1 — the same rule as returns and cancellations (InvoiceLine.factor). ``prefix``
    reaches the line through a relation (e.g. 'lines__')."""
    return F(f'{prefix}quantity') * Coalesce(F(f'{prefix}conversion_factor'), F(f'{prefix}uom__conversion_factor'),
                                             Value(Decimal('1')), output_field=QTY)
