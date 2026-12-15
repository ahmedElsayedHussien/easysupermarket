"""
How much of a return may be paid back in MONEY (cash / card / wallet / bank).

A return gives back what was really paid. For an invoice sold (or bought) on credit,
refunding cash would hand over money that never came in, while the customer still
owes the full invoice. So:

    refundable money = money paid on the original invoice
                       - money already refunded by earlier returns of it
                       + the part of its credit that has since been settled
                         (credit - credit already returned - what the partner still owes, >= 0)

Anything above that goes back as partner credit (reduces the balance / store credit),
which can then be paid out with a payment voucher if needed.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError

ZERO = Decimal('0')


def money_part(inv):
    """Cash + card + wallet + bank part of an invoice."""
    if inv.payment_type == 'SPLIT':
        return sum((inv.paid_cash or ZERO, inv.paid_card or ZERO, inv.paid_ewallet or ZERO,
                    inv.paid_bank or ZERO), ZERO)
    if inv.payment_type == 'CREDIT':
        return ZERO
    return inv.total_amount or ZERO


def credit_part(inv):
    if inv.payment_type == 'SPLIT':
        return inv.paid_credit or ZERO
    if inv.payment_type == 'CREDIT':
        return inv.total_amount or ZERO
    return ZERO


def money_refund_allowance(original, exclude_return_id=None):
    """Max money that may still be refunded on returns of ``original``."""
    from apps.tenant.invoicing.models import Invoice
    previous = original.return_invoices.filter(status=Invoice.POSTED)
    if exclude_return_id:
        previous = previous.exclude(pk=exclude_return_id)
    money_back = sum((money_part(r) for r in previous), ZERO)
    credit_back = sum((credit_part(r) for r in previous), ZERO)

    credit = credit_part(original)
    settled = ZERO
    if credit > 0 and original.partner_id:
        partner = original.partner
        owed = partner.customer_balance if original.invoice_type == Invoice.SALE else partner.supplier_balance
        open_credit = max(ZERO, credit - credit_back)
        settled = min(open_credit, max(ZERO, open_credit - max(owed or ZERO, ZERO)))
    return max(ZERO, money_part(original) - money_back + settled)

# ---------------------------------------------------------------- a return line against its invoice line
def left_to_return(line):
    """What may still come back of a posted line, in the line's own unit."""
    return max((line.quantity or ZERO) - (line.returned_quantity or ZERO), ZERO)


def check_left_to_return(line, quantity, already=None):
    """Refuse more than what is left on the line (``already``: returned before, default its returned_quantity)."""
    room = (line.quantity or ZERO) - (line.returned_quantity if already is None else already)
    if quantity > room:
        raise ValidationError(f'الكمية المرتجعة للسطر {line.product.name} تتجاوز الكمية المسموحة '
                              f'(المتبقي {max(room, ZERO).normalize():f}).')


def add_return_line(return_invoice, line_id, quantity, condition=None):
    """THE way a return gives back a line of its invoice (the office and the rep): locks the original line, refuses
    more than what is left on it, adds to its returned_quantity (a cancel takes it off again) and creates the return
    line linked to it (original_line) at the line's own price (sale_rules.return_unit_price)."""
    from .models import Invoice, InvoiceLine
    from .sale_rules import return_unit_price
    original = (InvoiceLine.objects.select_for_update(of=('self',))
                .filter(id=line_id, invoice_id=return_invoice.parent_invoice_id).select_related('product', 'uom').first())
    if original is None:
        raise ValidationError('سطر الفاتورة المحدد غير موجود.')
    check_left_to_return(original, quantity)
    price, discount_fixed, discount_pct = return_unit_price(original.product, original.uom, return_invoice.partner,
                                                            return_invoice.branch, quantity, original_line=original)
    original.returned_quantity += quantity
    original.save(update_fields=['returned_quantity'])
    damaged = condition == InvoiceLine.DAMAGED and return_invoice.invoice_type == Invoice.RETURN_SALE
    return InvoiceLine.objects.create(
        invoice=return_invoice, original_line=original, product=original.product, serial_item=original.serial_item,
        quantity=quantity, unit_price=price, discount_fixed=discount_fixed, discount_pct=discount_pct, uom=original.uom,
        # SOUND goes back to be sold; DAMAGED to the damaged-goods warehouse (invoice_service)
        return_condition=InvoiceLine.DAMAGED if damaged else InvoiceLine.SOUND)
