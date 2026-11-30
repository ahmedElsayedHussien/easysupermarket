import django.db.models.deletion
from django.db import migrations, models


def create_van_damaged_warehouses(apps, schema_editor):
    """Every rep who already has a van gets his «توالف العربية» (same rule as van_services.ensure_rep_setup)."""
    SalesRep = apps.get_model('invoicing', 'SalesRep')
    Warehouse = apps.get_model('inventory', 'Warehouse')
    for rep in SalesRep.objects.filter(van_warehouse__isnull=False, van_damaged_warehouse__isnull=True).select_related(
            'van_warehouse', 'employee__user'):
        user = rep.employee.user if rep.employee_id else None
        # historical models have no methods (no get_full_name): build the name from the fields
        full = f'{user.first_name} {user.last_name}'.strip() if user else ''
        name = (full or (user.username if user else '')) or f'#{rep.pk}'
        if '__' in name:
            name = name.split('__', 1)[1]          # the internal tenant prefix is never shown
        code, n = f'VDMG-{rep.pk}', 1
        while Warehouse.objects.filter(code=code).exists():
            n += 1
            code = f'VDMG-{rep.pk}-{n}'
        rep.van_damaged_warehouse = Warehouse.objects.create(
            branch_id=rep.van_warehouse.branch_id, name=f'توالف عربية {name}'[:200], code=code, is_damaged=True,
            is_active=True, description='مرتجعات تالفة مع المندوب — لحد ما تتسلّم لمخزن التوالف وتتعدم')
        rep.save(update_fields=['van_damaged_warehouse'])


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0031_warehouse_is_damaged'),
        ('invoicing', '0037_rep_commission_net_before_tax'),
    ]

    operations = [
        migrations.AddField(
            model_name='salesrep',
            name='van_damaged_warehouse',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                    related_name='+', to='inventory.warehouse', verbose_name='توالف العربية'),
        ),
        migrations.RunPython(create_van_damaged_warehouses, migrations.RunPython.noop),
    ]
