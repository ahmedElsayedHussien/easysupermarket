from decimal import Decimal

from django.db import migrations, models


def fill_values(apps, schema_editor):
    """Every existing movement's value = quantity × unit cost (4 places), in the database."""
    schema_editor.execute('UPDATE inventory_stockmovement SET value = ROUND(quantity * unit_cost, 4)')


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0035_stockmovement_document_date'),
    ]

    operations = [
        migrations.AddField(
            model_name='stockmovement',
            name='value',
            field=models.DecimalField(decimal_places=4, default=Decimal('0'), max_digits=20, verbose_name='القيمة'),
        ),
        migrations.AlterField(
            model_name='stockmovement',
            name='movement_type',
            field=models.CharField(choices=[
                ('IN', 'وارد - شراء'), ('OUT', 'صادر - بيع'), ('TRANSFER_IN', 'تحويل وارد'),
                ('TRANSFER_OUT', 'تحويل صادر'), ('ADJUSTMENT_IN', 'تسوية زيادة'), ('ADJUSTMENT_OUT', 'تسوية نقص'),
                ('OPENING_BALANCE', 'رصيد افتتاحي'), ('RETURN_IN', 'مرتجع وارد'), ('RETURN_OUT', 'مرتجع صادر'),
                ('CANCEL_IN', 'إلغاء بيع — رجوع للدفعة الأصلية'), ('CANCEL_OUT', 'إلغاء مرتجع — خروج من دفعة المرتجع'),
                ('OPENING_ADJ_IN', 'تعديل رصيد أول المدة — زيادة'), ('OPENING_ADJ_OUT', 'تعديل رصيد أول المدة — نقص'),
                ('COST_ADJ_IN', 'تسوية تكلفة — زيادة'), ('COST_ADJ_OUT', 'تسوية تكلفة — نقص')],
                max_length=20, verbose_name='نوع الحركة'),
        ),
        migrations.RunPython(fill_values, migrations.RunPython.noop),
    ]
