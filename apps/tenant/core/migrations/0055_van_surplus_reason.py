"""«زيادة جرد عربية»: why goods counted in a rep's van are above the books (قفل يوم المندوب)."""
from django.db import migrations


def seed(apps, schema_editor):
    ReasonCode = apps.get_model('core', 'ReasonCode')
    code, kind, name = 'ADJ_VAN_SURPLUS', 'STOCK_ADJ', 'زيادة جرد عربية'
    if not ReasonCode.objects.filter(code=code).exists() and \
            not ReasonCode.objects.filter(kind=kind, name=name).exists():
        ReasonCode.objects.create(code=code, kind=kind, name=name, sort=18)


class Migration(migrations.Migration):

    dependencies = [('core', '0054_systemsetting_show_nav_rep_days')]

    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
