"""
The drawer cash of the e-payment services (Fawry / Aman / bank POS): the SQL twin of
``EServiceTransaction.cash_effect`` and the net of a POS shift — used by the dashboard and the shift reconciliation.
"""
from decimal import Decimal

from django.db.models import Case, DecimalField, F, Q, Sum, Value, When
from django.db.models.functions import Coalesce

from .models import EServiceTransaction

ZERO = Decimal('0.00')
_DEC = DecimalField(max_digits=18, decimal_places=4)


# ---------------------------------------------------------------------------
# Drawer cash effect in SQL (mirror of EServiceTransaction.cash_effect)
# ---------------------------------------------------------------------------

def eservice_cash_effect_expression():
    """
    Signed cash effect on the treasury / drawer, per row, in SQL. Must stay
    identical to the ``EServiceTransaction.cash_effect`` property:
      CASH_OUT                      -> -(principal - commission_revenue)
      CASH_IN                       -> +(principal + commission_revenue)
      MERCHANT_RECHARGE (paid now)  -> -(principal + commission_expense)
      MERCHANT_RECHARGE (on credit) -> 0
      anything not POSTED           -> 0
    """
    T = EServiceTransaction
    posted = Q(status=T.POSTED)
    return Case(
        When(posted & Q(transaction_type=T.CASH_OUT),
             then=F('commission_revenue') - F('principal_amount')),
        When(posted & Q(transaction_type=T.CASH_IN),
             then=F('principal_amount') + F('commission_revenue')),
        When(posted & Q(transaction_type=T.MERCHANT_RECHARGE, paid_on_credit=False),
             then=Value(Decimal('0')) - F('principal_amount') - F('commission_expense')),
        default=Value(Decimal('0')),
        output_field=_DEC,
    )


def eservice_cash_for_session(session):
    """Net drawer cash of the POSTED e-service operations recorded on a POS shift."""
    if session is None or not getattr(session, 'pk', None):
        return ZERO
    agg = EServiceTransaction.objects.filter(pos_session=session, status=EServiceTransaction.POSTED).aggregate(
        s=Coalesce(Sum(eservice_cash_effect_expression()), Value(Decimal('0')), output_field=_DEC))
    return agg['s'] or ZERO
