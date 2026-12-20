from django.db import migrations, models

# every optional module of the day the modules were added
ALL = ['pos', 'quotations', 'pricelists', 'promotions', 'sales_reps', 'cheques', 'custody', 'intermediaries',
       'einvoicing', 'hr_payroll', 'attendance', 'purchase_orders', 'damaged', 'maintenance', 'rentals',
       'bank_reconciliation', 'fixed_assets_loans', 'multi_branch']


def existing_company(apps, schema_editor):
    """A company already at work: «مخصص» with every module on — nothing disappears. A new one (no user, no branch yet)
    gets no row: its admin chooses the activity on the first login."""
    Setup = apps.get_model('core', 'CompanySetup')
    if apps.get_model('core', 'Employee').objects.exists() or apps.get_model('core', 'Branch').objects.exists():
        Setup.objects.get_or_create(pk=1, defaults={'activity': 'custom', 'enabled_modules': ALL})


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0057_systemsetting_show_nav_damaged_goods'),
    ]

    operations = [
        migrations.CreateModel(
            name='CompanySetup',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('activity', models.CharField(blank=True, default='', max_length=30, verbose_name='النشاط')),
                ('enabled_modules', models.JSONField(blank=True, default=list, verbose_name='الوحدات المفعّلة')),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'verbose_name': 'النشاط والمميزات',
                'verbose_name_plural': 'النشاط والمميزات',
            },
        ),
        migrations.RunPython(existing_company, migrations.RunPython.noop),
    ]
