"""Payment terms from a fixed list (partners.terms.PAYMENT_TERMS_DAYS) + the basis (from the invoice date / from
the invoice month's end). A stored term not in the list goes up to the nearest larger one (above 60 -> 60); every
change is printed."""
from django.db import migrations, models

TERMS = (0, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60)        # a copy: migrations never import app code


def round_terms(apps, schema_editor):
    Partner = apps.get_model('partners', 'Partner')
    schema = getattr(schema_editor.connection, 'schema_name', '')
    for p in Partner.objects.exclude(payment_terms_days__in=TERMS).only('id', 'name', 'payment_terms_days'):
        old = max(int(p.payment_terms_days or 0), 0)
        new = next((d for d in TERMS if d >= old), TERMS[-1])
        Partner.objects.filter(pk=p.pk).update(payment_terms_days=new)
        print(f'  [{schema}] مدة سداد «{p.name}» (#{p.pk}): {p.payment_terms_days} -> {new}')


class Migration(migrations.Migration):

    dependencies = [
        ('partners', '0018_remove_payment'),
    ]

    operations = [
        migrations.AddField(
            model_name='partner',
            name='payment_terms_basis',
            field=models.CharField(choices=[('INVOICE_DATE', 'من تاريخ الفاتورة'), ('MONTH_END', 'من نهاية شهر الفاتورة')],
                                   default='INVOICE_DATE', max_length=20, verbose_name='الاستحقاق محسوب'),
        ),
        migrations.RunPython(round_terms, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='partner',
            name='payment_terms_days',
            field=models.IntegerField(choices=[(0, 'فوري'), (10, '10 يوم'), (15, '15 يوم'), (20, '20 يوم'), (25, '25 يوم'),
                                               (30, '30 يوم'), (35, '35 يوم'), (40, '40 يوم'), (45, '45 يوم'), (50, '50 يوم'),
                                               (55, '55 يوم'), (60, '60 يوم')],
                                      default=30, verbose_name='مدة السداد (أيام)'),
        ),
    ]
