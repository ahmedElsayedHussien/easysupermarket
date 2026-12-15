"""The service invoices (maintenance tickets, rentals) settle like the sales now: what their documents were missing —
the credit part of a split ticket, the papers of a rental return settled in cash, the due date from the customer's
terms, and what a refund closed on its contract's invoice (the excess is «تحت الحساب»)."""
from decimal import Decimal

from django.db import migrations

from apps.tenant.partners.terms import compute_due_date

ZERO = Decimal('0')


def _credit(inv):
    if inv.payment_type == 'CREDIT':
        return inv.total_amount or ZERO
    if inv.payment_type == 'SPLIT':
        return inv.paid_credit or ZERO
    return ZERO


def fill(apps, schema_editor):
    Invoice = apps.get_model('invoicing', 'Invoice')
    Ticket = apps.get_model('maintenance', 'MaintenanceTicket')
    Rental = apps.get_model('rentals', 'Rental')
    for t in Ticket.objects.filter(service_invoice__payment_type='SPLIT', service_invoice__status='POSTED',
                                   service_invoice__paid_credit=0):
        leg = ('paid_cash' if t.treasury_id else 'paid_bank' if t.bank_account_id
               else 'paid_ewallet' if t.ewallet_id else 'paid_cash')
        Invoice.objects.filter(pk=t.service_invoice_id).update(
            **{leg: t.paid_amount or ZERO, 'paid_credit': t.remaining_amount or ZERO})
    for r in Rental.objects.filter(settlement_journal_entry__isnull=False):
        ids = [i for i in (r.refund_invoice_id, r.penalty_invoice_id) if i]
        Invoice.objects.filter(pk__in=ids).update(payment_type='CASH')
    for inv in (Invoice.objects.filter(invoice_type='SERVICE', status='POSTED', due_date__isnull=True,
                                       payment_type__in=('CREDIT', 'SPLIT'), partner__isnull=False)
                .select_related('partner')):
        if _credit(inv) > 0:
            Invoice.objects.filter(pk=inv.pk).update(due_date=compute_due_date(
                inv.date, inv.partner.payment_terms_days, inv.partner.payment_terms_basis))
    left = {}                                     # nothing is settled on a service invoice yet: only the refunds
    for r in (Invoice.objects.filter(invoice_type='RETURN_SERVICE', status='POSTED', parent_invoice__status='POSTED')
              .select_related('parent_invoice').order_by('date', 'id')):
        parent = r.parent_invoice
        if r.partner_id != parent.partner_id:
            continue
        room = left.setdefault(parent.pk, _credit(parent))
        closed = max(min(_credit(r), room), ZERO)
        left[parent.pk] = room - closed
        if closed:
            Invoice.objects.filter(pk=r.pk).update(closed_on_parent=closed)


class Migration(migrations.Migration):

    dependencies = [
        ('invoicing', '0067_link_rep_returns'),
        ('maintenance', '0009_drop_vat_rate'),
        ('rentals', '0012_drop_vat_rate'),
        ('partners', '0020_partner_suspension'),
    ]

    operations = [migrations.RunPython(fill, migrations.RunPython.noop)]
