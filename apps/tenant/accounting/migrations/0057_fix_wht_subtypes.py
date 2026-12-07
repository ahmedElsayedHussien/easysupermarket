from decimal import Decimal

from django.db import migrations

# the deducted defaults were seeded with the wrong ETA sub-types: corrected by kind and rate, only where the code is
# still the old wrong one (a code someone changed by hand is left alone)
FIXES = ((Decimal('1'), 'W010', 'W002'), (Decimal('3'), 'W002', 'W004'), (Decimal('5'), 'W003', 'W010'))


def fix(apps, schema_editor):
    TaxType = apps.get_model('accounting', 'TaxType')
    ids = {}
    for rate, old, new in FIXES:              # matched first, then updated: the 5% row's new W010 is the 1% old code
        ids[new] = list(TaxType.objects.filter(kind='DEDUCT', rate=rate, eta_subtype=old).values_list('pk', flat=True))
    for new, pks in ids.items():
        TaxType.objects.filter(pk__in=pks).update(eta_subtype=new)


class Migration(migrations.Migration):
    dependencies = [('accounting', '0056_tax_type_eta_choices')]
    operations = [migrations.RunPython(fix, migrations.RunPython.noop)]
