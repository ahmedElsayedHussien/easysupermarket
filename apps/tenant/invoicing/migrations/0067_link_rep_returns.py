"""The rep's returns made before each line was tied to its invoice line: tie them (original_line) and count them in the
invoice line's returned_quantity — so that what came back once cannot come back again. Only where the return's own
invoice has a line of the same product in the same unit with enough left on it; anything else stays as it was."""
from django.db import migrations
from django.db.models import F


def link(apps, schema_editor):
    Line = apps.get_model('invoicing', 'InvoiceLine')
    old = (Line.objects.filter(invoice__source='REP_APP', invoice__invoice_type='RETURN_SALE', invoice__status='POSTED',
                               invoice__parent_invoice__isnull=False, original_line__isnull=True, is_bonus=False)
           .select_related('invoice').order_by('id'))
    for ret in old.iterator():
        for sold in Line.objects.filter(invoice_id=ret.invoice.parent_invoice_id, product_id=ret.product_id,
                                        is_bonus=False).order_by('id'):
            if ((sold.conversion_factor or 1) == (ret.conversion_factor or 1)
                    and sold.quantity - sold.returned_quantity >= ret.quantity):
                Line.objects.filter(pk=ret.pk).update(original_line_id=sold.pk)
                Line.objects.filter(pk=sold.pk).update(returned_quantity=F('returned_quantity') + ret.quantity)
                break


class Migration(migrations.Migration):

    dependencies = [('invoicing', '0066_invoice_closed_on_parent')]

    operations = [migrations.RunPython(link, migrations.RunPython.noop)]
