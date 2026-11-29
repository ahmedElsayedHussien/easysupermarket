import django.db.models.deletion
from django.db import migrations, models


def pending_take_damaged_from_the_van(apps, schema_editor):
    """Requests still open keep the old behaviour: their damaged quantities come from the van itself."""
    UnloadingOrder = apps.get_model('invoicing', 'UnloadingOrder')
    for order in UnloadingOrder.objects.filter(status='PENDING', damaged_from_warehouse__isnull=True):
        order.damaged_from_warehouse_id = order.from_warehouse_id
        order.save(update_fields=['damaged_from_warehouse'])


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0031_warehouse_is_damaged'),
        ('invoicing', '0039_invoiceline_return_condition'),
    ]

    operations = [
        migrations.AddField(
            model_name='unloadingorder',
            name='damaged_from_warehouse',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name='+', to='inventory.warehouse', verbose_name='التالف من'),
        ),
        migrations.RunPython(pending_take_damaged_from_the_van, migrations.RunPython.noop),
    ]
