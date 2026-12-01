from decimal import Decimal

from django.db import migrations, models


def fill_factors(apps, schema_editor):
    """Existing quotation lines keep the factor their unit has now (fields only: historical models)."""
    QuotationLine = apps.get_model('invoicing', 'QuotationLine')
    for line in QuotationLine.objects.filter(conversion_factor__isnull=True).select_related('uom'):
        line.conversion_factor = (line.uom.conversion_factor if line.uom_id and line.uom.conversion_factor
                                  else Decimal('1'))
        line.save(update_fields=['conversion_factor'])


class Migration(migrations.Migration):

    dependencies = [
        ('invoicing', '0043_rep_shortage_report_perm'),
    ]

    operations = [
        migrations.AddField(
            model_name='quotationline',
            name='conversion_factor',
            field=models.DecimalField(blank=True, decimal_places=4, max_digits=18, null=True,
                                      verbose_name='معامل التحويل وقت العرض'),
        ),
        migrations.RunPython(fill_factors, migrations.RunPython.noop),
    ]
