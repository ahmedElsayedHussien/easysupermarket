"""«غلط في جرد العربية»: why a rep's shortage invoice is corrected (تصحيح فاتورة عجز)."""
from django.db import migrations


def seed(apps, schema_editor):
    ReasonCode = apps.get_model('core', 'ReasonCode')
    code, kind, name = 'RET_VAN_COUNT', 'RETURN', 'غلط في جرد العربية'
    if not ReasonCode.objects.filter(code=code).exists() and \
            not ReasonCode.objects.filter(kind=kind, name=name).exists():
        ReasonCode.objects.create(code=code, kind=kind, name=name, sort=19)


class Migration(migrations.Migration):

    dependencies = [('core', '0055_van_surplus_reason')]

    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
