"""«التسويات»: a cheque settles invoices like a voucher — DocumentAllocation.cheque, exactly one source."""
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounting', '0063_document_allocation'),
    ]

    operations = [
        migrations.RemoveConstraint(model_name='documentallocation', name='allocation_one_source'),
        migrations.AddField(
            model_name='documentallocation', name='cheque',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name='allocations', to='accounting.cheque', verbose_name='الشيك'),
        ),
        migrations.AddConstraint(
            model_name='documentallocation',
            constraint=models.CheckConstraint(
                condition=(models.Q(cheque__isnull=True, source_invoice__isnull=True, voucher__isnull=False)
                           | models.Q(cheque__isnull=True, source_invoice__isnull=False, voucher__isnull=True)
                           | models.Q(cheque__isnull=False, source_invoice__isnull=True, voucher__isnull=True)),
                name='allocation_one_source'),
        ),
    ]
