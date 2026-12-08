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


MONEY = DecimalField(max_digits=24, decimal_places=8)
ZERO = Decimal('0')


def sign(negative):
    """−1 where ``negative`` (a Q: a return, an outgoing movement), else +1."""
    from django.db.models import Case, When
    return Case(When(negative, then=Value(Decimal('-1'))), default=Value(Decimal('1')), output_field=MONEY)


def signed_sum(expr, negative, flt=None):
    """Σ ±expr — the ONE sign expression every quantity / money measure of a source is multiplied by."""
    from django.db.models import ExpressionWrapper, Sum
    return Coalesce(Sum(ExpressionWrapper(sign(negative) * expr, output_field=MONEY), filter=flt), Value(ZERO),
                    output_field=MONEY)


def plain_sum(expr, flt=None):
    from django.db.models import ExpressionWrapper, Sum
    return Coalesce(Sum(ExpressionWrapper(expr, output_field=MONEY), filter=flt), Value(ZERO), output_field=MONEY)
