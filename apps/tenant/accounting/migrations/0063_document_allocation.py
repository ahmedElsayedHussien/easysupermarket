"""VoucherAllocation -> DocumentAllocation: an append-only log of settlement movements (+ settle / - undo, with
who, when and why). The existing links move in as positive movements, dated and signed by their voucher."""
import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


def stamp_existing(apps, schema_editor):
    DocumentAllocation = apps.get_model('accounting', 'DocumentAllocation')
    for a in DocumentAllocation.objects.select_related('voucher'):
        DocumentAllocation.objects.filter(pk=a.pk).update(created_at=a.voucher.created_at,
                                                          created_by_id=a.voucher.created_by_id)


class Migration(migrations.Migration):

    dependencies = [
        ('accounting', '0062_account_reactivation'),
        ('invoicing', '0064_fill_purchase_due_dates'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RenameModel('VoucherAllocation', 'DocumentAllocation'),
        migrations.AlterUniqueTogether(name='documentallocation', unique_together=set()),
        migrations.AlterModelOptions(
            name='documentallocation',
            options={'ordering': ('created_at', 'id'), 'verbose_name': 'حركة تسوية',
                     'verbose_name_plural': 'حركات التسوية'},
        ),
        migrations.AlterField(
            model_name='documentallocation', name='voucher',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name='allocations', to='accounting.voucher', verbose_name='السند'),
        ),
        migrations.AlterField(
            model_name='documentallocation', name='invoice',
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='settlements',
                                    to='invoicing.invoice', verbose_name='الفاتورة'),
        ),
        migrations.AddField(
            model_name='documentallocation', name='source_invoice',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name='allocations_given', to='invoicing.invoice', verbose_name='المرتجع'),
        ),
        migrations.AddField(
            model_name='documentallocation', name='reason',
            field=models.CharField(blank=True, default='', max_length=255, verbose_name='السبب'),
        ),
        migrations.AddField(
            model_name='documentallocation', name='created_by',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                    related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='بواسطة'),
        ),
        migrations.AddField(
            model_name='documentallocation', name='created_at',
            field=models.DateTimeField(db_index=True, default=django.utils.timezone.now, verbose_name='التوقيت'),
        ),
        migrations.RunPython(stamp_existing, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name='documentallocation',
            constraint=models.CheckConstraint(
                condition=(models.Q(('source_invoice__isnull', True), ('voucher__isnull', False))
                           | models.Q(('source_invoice__isnull', False), ('voucher__isnull', True))),
                name='allocation_one_source'),
        ),
    ]
