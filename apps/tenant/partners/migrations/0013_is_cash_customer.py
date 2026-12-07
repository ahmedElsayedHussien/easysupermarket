from django.db import migrations, models

# the walk-in partners the code used to recognise by name (exact names only: «مطعم النقدي» is a real customer)
CASH_NAMES = ('عميل نقدي', 'مورد نقدي', 'نقدي', 'طياري')


def flag(apps, schema_editor):
    Partner = apps.get_model('partners', 'Partner')
    for p in Partner.objects.all().only('pk', 'name'):
        if (p.name or '').strip() in CASH_NAMES:
            Partner.objects.filter(pk=p.pk).update(is_cash_customer=True)


class Migration(migrations.Migration):

    dependencies = [
        ('partners', '0012_opening_balance_perm'),
    ]

    operations = [
        migrations.AddField(
            model_name='partner',
            name='is_cash_customer',
            field=models.BooleanField(db_index=True, default=False, verbose_name='عميل / مورد نقدي (عام)'),
        ),
        migrations.RunPython(flag, migrations.RunPython.noop),
    ]
