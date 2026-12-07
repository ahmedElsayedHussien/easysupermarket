import apps.tenant.core.crypto
from django.db import migrations, models


def to_mode(apps, schema_editor):
    S = apps.get_model('einvoicing', 'TaxIntegrationSettings')
    S.objects.filter(is_production=True).update(mode='PRODUCTION')
    S.objects.filter(is_production=False).update(mode='PREPROD')


def to_flag(apps, schema_editor):
    S = apps.get_model('einvoicing', 'TaxIntegrationSettings')
    S.objects.update(is_production=False)
    S.objects.filter(mode='PRODUCTION').update(is_production=True)


class Migration(migrations.Migration):

    dependencies = [('einvoicing', '0017_tax_breakdown')]

    operations = [
        migrations.AddField(
            model_name='taxintegrationsettings', name='mode',
            field=models.CharField(choices=[('PRODUCTION', 'فعلي'), ('PREPROD', 'تجريبي (preprod)'),
                                            ('SIMULATION', 'محاكاة')], default='PREPROD', max_length=12,
                                   verbose_name='وضع التشغيل')),
        migrations.RunPython(to_mode, to_flag),
        migrations.RemoveField(model_name='taxintegrationsettings', name='is_production'),
        migrations.AlterField(
            model_name='taxintegrationsettings', name='client_id',
            field=models.CharField(blank=True, default='', max_length=255, verbose_name='معرف العميل (Client ID)')),
        migrations.AlterField(
            model_name='taxintegrationsettings', name='client_secret',
            field=apps.tenant.core.crypto.EncryptedCharField(blank=True, default='', max_length=500,
                                                             verbose_name='كلمة السر (Client Secret)')),
        migrations.AddField(
            model_name='einvoicelog', name='simulated',
            field=models.BooleanField(db_index=True, default=False, verbose_name='محاكاة')),
    ]
