"""Invoice.closed_on_parent: what a linked return closed on its own invoice — the excess is «تحت الحساب». For the
returns already posted: the oldest first, each up to what the invoice has left after its settlements — so every
invoice keeps the remaining it shows today, and what was lost over it appears on account."""
from decimal import Decimal

import apps.tenant.core.money
from django.db import migrations
from django.db.models import Sum

ZERO = Decimal('0')


def _credit(inv):
    if inv.payment_type == 'CREDIT':
        return inv.total_amount or ZERO
    if inv.payment_type == 'SPLIT':
        return inv.paid_credit or ZERO
    return ZERO


def fill(apps_, schema_editor):
    Invoice = apps_.get_model('invoicing', 'Invoice')
    DocumentAllocation = apps_.get_model('accounting', 'DocumentAllocation')
    returns = {}
    for r in (Invoice.objects.filter(status='POSTED', invoice_type__in=('RETURN_SALE', 'RETURN_PURCHASE'),
                                     parent_invoice__isnull=False, payment_type__in=('CREDIT', 'SPLIT'))
              .order_by('date', 'id')):
        returns.setdefault(r.parent_invoice_id, []).append(r)
    for parent in Invoice.objects.filter(pk__in=list(returns), status='POSTED'):
        settled = (DocumentAllocation.objects.filter(invoice=parent, voucher__status='POSTED')
                   .aggregate(s=Sum('amount'))['s'] or ZERO)
        settled += (DocumentAllocation.objects.filter(invoice=parent, source_invoice__status='POSTED')
                    .aggregate(s=Sum('amount'))['s'] or ZERO)
        left = _credit(parent) - settled
        for r in returns[parent.pk]:
            if r.partner_id != parent.partner_id:
                continue
            closed = max(min(_credit(r), left), ZERO)
            left -= closed
            if closed:
                Invoice.objects.filter(pk=r.pk).update(closed_on_parent=closed)


class Migration(migrations.Migration):

    dependencies = [
        ('invoicing', '0065_alter_invoice_options'),
        ('accounting', '0063_document_allocation'),
    ]

    operations = [
        migrations.AddField(
            model_name='invoice', name='closed_on_parent',
            field=apps.tenant.core.money.MoneyField(decimal_places=2, default=Decimal('0'), editable=False,
                                                    max_digits=18, verbose_name='اتقفل على فاتورته'),
        ),
        migrations.RunPython(fill, migrations.RunPython.noop),
    ]
