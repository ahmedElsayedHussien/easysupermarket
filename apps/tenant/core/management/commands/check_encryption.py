"""Does the encryption key in .env open the stored encrypted values? A sample of every encrypted field (the first 20
of each), in every company — start_server.bat runs it on every start.

    python manage.py check_encryption
"""
from django.core.management.base import BaseCommand

from apps.tenant.core.crypto import check_encryption_keys
from apps.tenant.core.management.commands.rotate_field_key import _schemas

WARNING = ('مفتاح التشفير في .env مش بيفتح {n} قيمة{where} — رجّع المفتاح الصح قبل ما تعدّل أي بيانات '
           '(القيم دي محفوظة زي ما هي ومش هتتمسح).')


class Command(BaseCommand):
    help = 'التأكد إن مفتاح التشفير في .env بيفتح البيانات المتشفرة'

    def handle(self, *args, **options):
        bad = 0
        for schema in _schemas():
            if schema is None:
                n = check_encryption_keys()
            else:
                from django_tenants.utils import schema_context
                with schema_context(schema):
                    n = check_encryption_keys()
            if n:
                bad += n
                self.stderr.write(self.style.ERROR('[ENCRYPTION] ' + WARNING.format(
                    n=n, where=f' في «{schema}»' if schema else '')))
        if not bad:
            self.stdout.write(self.style.SUCCESS('مفتاح التشفير سليم.'))
