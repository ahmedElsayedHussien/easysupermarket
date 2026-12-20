"""StockMovement.document_date: the date of the document that moved the stock. Filled from the invoice / transfer /
stock adjustment the movement references, any other movement from its creation day in Cairo time."""
from datetime import timezone
from zoneinfo import ZoneInfo

from django.db import migrations, models

# "UPDATE table AS m ... FROM" runs on PostgreSQL and on SQLite alike
FILL = [
    """UPDATE inventory_stockmovement AS m SET document_date = i.date FROM invoicing_invoice i
       WHERE m.document_date IS NULL AND m.reference <> '' AND i.invoice_number = m.reference""",
    """UPDATE inventory_stockmovement AS m SET document_date = t.date FROM inventory_stocktransfer t
       WHERE m.document_date IS NULL AND m.reference <> '' AND t.number = m.reference""",
    """UPDATE inventory_stockmovement AS m SET document_date = a.date FROM inventory_stockadjustment a
       WHERE m.document_date IS NULL AND m.reference = 'تسوية ' || a.id""",
]
CREATION_DAY = """UPDATE inventory_stockmovement SET document_date = (created_at AT TIME ZONE 'Africa/Cairo')::date
                  WHERE document_date IS NULL"""


def fill(apps, schema_editor):
    for sql in FILL:
        schema_editor.execute(sql)
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute(CREATION_DAY)
        return
    # SQLite has no time zones: the day in Cairo is worked out here
    movements = apps.get_model('inventory', 'StockMovement').objects.using(schema_editor.connection.alias)
    cairo, batch = ZoneInfo('Africa/Cairo'), []
    for m in movements.filter(document_date=None).only('id', 'created_at'):
        created = m.created_at if m.created_at.tzinfo else m.created_at.replace(tzinfo=timezone.utc)
        m.document_date = created.astimezone(cairo).date()
        batch.append(m)
    movements.bulk_update(batch, ['document_date'], batch_size=300)


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0034_tax_engine_phase1'),
        ('invoicing', '0061_tax_engine_phase5'),
    ]

    operations = [
        migrations.AddField(
            model_name='stockmovement', name='document_date',
            field=models.DateField(null=True, verbose_name='تاريخ المستند'),
        ),
        migrations.RunPython(fill, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='stockmovement', name='document_date',
            field=models.DateField(db_index=True, verbose_name='تاريخ المستند'),
        ),
    ]
