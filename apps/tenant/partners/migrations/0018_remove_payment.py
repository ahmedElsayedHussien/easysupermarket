"""partners.Payment removed: receipts / payments are accounting.Voucher. Nothing created it any more and no company
had a row — but a database that still holds rows refuses this migration (never a silent loss)."""
from django.db import migrations


def refuse_if_rows(apps, schema_editor):
    Payment = apps.get_model('partners', 'Payment')
    count = Payment.objects.count()
    if count:
        raise RuntimeError(
            f'partners.Payment still has {count} row(s) in schema {getattr(schema_editor.connection, "schema_name", "")}'
            ' — keep the model (read only) for this database instead of removing it.')


class Migration(migrations.Migration):

    dependencies = [
        ('partners', '0017_encrypt_identity_numbers'),
    ]

    operations = [
        migrations.RunPython(refuse_if_rows, migrations.RunPython.noop),
        migrations.DeleteModel(name='Payment'),
    ]
