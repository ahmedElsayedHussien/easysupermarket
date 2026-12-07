"""StockMovement.document_date: the date of the document that moved the stock. Filled from the invoice / transfer /
stock adjustment the movement references, any other movement from its creation day in Cairo time."""
from django.db import migrations, models

FILL = [
    """UPDATE inventory_stockmovement m SET document_date = i.date FROM invoicing_invoice i
       WHERE m.document_date IS NULL AND m.reference <> '' AND i.invoice_number = m.reference""",
    """UPDATE inventory_stockmovement m SET document_date = t.date FROM inventory_stocktransfer t
       WHERE m.document_date IS NULL AND m.reference <> '' AND t.number = m.reference""",
    """UPDATE inventory_stockmovement m SET document_date = a.date FROM inventory_stockadjustment a
       WHERE m.document_date IS NULL AND m.reference = 'تسوية ' || a.id""",
    """UPDATE inventory_stockmovement SET document_date = (created_at AT TIME ZONE 'Africa/Cairo')::date
       WHERE document_date IS NULL""",
]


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
        migrations.RunSQL(FILL, migrations.RunSQL.noop),
        migrations.AlterField(
            model_name='stockmovement', name='document_date',
            field=models.DateField(db_index=True, verbose_name='تاريخ المستند'),
        ),
    ]
