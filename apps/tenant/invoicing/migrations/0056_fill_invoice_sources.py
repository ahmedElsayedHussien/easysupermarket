"""Old invoices get their source — in its own migration (its own transaction): filling the rows in the same
transaction that adds the indexed column made PostgreSQL refuse to build the index («pending trigger events»)."""
from django.db import migrations


def fill_sources(apps, schema_editor):
    """Old invoices get their source (historical models, fields only): a POS shift -> POS; the reps' shortage
    customer -> REP_SHORTAGE; a rep's van warehouse -> REP_APP; the rest (purchases included) -> OFFICE; then every
    return takes the source of its original invoice."""
    from django.db.models import OuterRef, Subquery
    Invoice = apps.get_model('invoicing', 'Invoice')
    SalesRep = apps.get_model('invoicing', 'SalesRep')
    Invoice.objects.filter(pos_session__isnull=False).update(source='POS')
    Invoice.objects.filter(source='UNKNOWN', partner__is_rep_shortage=True).update(source='REP_SHORTAGE')
    for rep_id, van_id in SalesRep.objects.exclude(van_warehouse__isnull=True).values_list('pk', 'van_warehouse_id'):
        Invoice.objects.filter(source='UNKNOWN', sales_rep_id=rep_id, warehouse_id=van_id).update(source='REP_APP')
    Invoice.objects.filter(source='UNKNOWN').update(source='OFFICE')
    parent_source = Invoice.objects.filter(pk=OuterRef('parent_invoice_id')).values('source')[:1]
    Invoice.objects.filter(parent_invoice__isnull=False).update(source=Subquery(parent_source))



class Migration(migrations.Migration):

    dependencies = [
        ('invoicing', '0055_invoice_source_bonus_lines'),
    ]

    operations = [
        migrations.RunPython(fill_sources, migrations.RunPython.noop),
    ]
