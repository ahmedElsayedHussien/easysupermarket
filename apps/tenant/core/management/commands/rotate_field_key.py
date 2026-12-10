"""Move the encrypted fields to FIELD_ENCRYPTION_KEY: every value still under the old key (by default the one derived
from SECRET_KEY — an install from before the key existed) is decrypted with it and encrypted with the new one, in
every company.

    python manage.py rotate_field_key --dry-run         (counts only, nothing written)
    python manage.py rotate_field_key
    python manage.py rotate_field_key --old-key <the previous FIELD_ENCRYPTION_KEY>

Set FIELD_ENCRYPTION_KEY in .env first. Values the new key already opens are left as they are (it can run again);
values no key opens are counted and left untouched."""
from cryptography.fernet import Fernet, InvalidToken
from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from apps.tenant.core.crypto import PREFIX, EncryptedCharField, configured_key, legacy_key


def encrypted_fields():
    """[(model, field)] of every EncryptedCharField."""
    return [(m, f) for m in apps.get_models() for f in m._meta.local_fields if isinstance(f, EncryptedCharField)]


def _schemas():
    if 'django_tenants' not in settings.INSTALLED_APPS:
        return [None]                                     # SQLite: one company, no schemas
    from django_tenants.utils import get_public_schema_name, get_tenant_model
    return list(get_tenant_model().objects.exclude(schema_name=get_public_schema_name())
                .order_by('schema_name').values_list('schema_name', flat=True))


def rotate(new, old, dry_run=False):
    """{'rotated', 'already', 'unreadable'} over the current schema's encrypted fields."""
    counts = {'rotated': 0, 'already': 0, 'unreadable': 0}
    q = connection.ops.quote_name
    for model, field in encrypted_fields():
        table, column, pk = q(model._meta.db_table), q(field.column), q(model._meta.pk.column)
        with connection.cursor() as cur:
            cur.execute(f'SELECT {pk}, {column} FROM {table} WHERE {column} LIKE %s', [PREFIX + '%'])
            rows = cur.fetchall()
        for row_id, value in rows:
            token = value[len(PREFIX):].encode('ascii')
            try:
                new.decrypt(token)
                counts['already'] += 1
                continue
            except InvalidToken:
                pass
            try:
                plain = old.decrypt(token)
            except InvalidToken:
                counts['unreadable'] += 1
                continue
            counts['rotated'] += 1
            if not dry_run:
                with connection.cursor() as cur:
                    cur.execute(f'UPDATE {table} SET {column} = %s WHERE {pk} = %s',
                                [PREFIX + new.encrypt(plain).decode('ascii'), row_id])
    return counts


class Command(BaseCommand):
    help = 'نقل الحقول المتشفرة لمفتاح FIELD_ENCRYPTION_KEY (فك بالمفتاح القديم وتشفير بالجديد)'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='عدّ بس من غير ما يكتب حاجة')
        parser.add_argument('--old-key', default='', help='المفتاح القديم (افتراضيًا المشتق من SECRET_KEY)')

    def handle(self, *args, dry_run=False, old_key='', **options):
        key = configured_key()
        if not key:
            raise CommandError('FIELD_ENCRYPTION_KEY مش موجود في .env — حطّه الأول (setup_database.bat بيولّده '
                               'للتركيب الجديد، أو: python -c "from cryptography.fernet import Fernet; '
                               'print(Fernet.generate_key().decode())").')
        try:
            new, old = Fernet(key), Fernet(old_key.strip() or legacy_key())
        except ValueError:
            raise CommandError('المفتاح مش مفتاح Fernet صحيح (44 حرف base64).')
        total = {'rotated': 0, 'already': 0, 'unreadable': 0}
        for schema in _schemas():
            if schema is None:
                counts = self._one(new, old, dry_run)
            else:
                from django_tenants.utils import schema_context
                with schema_context(schema):
                    counts = self._one(new, old, dry_run)
            for k in total:
                total[k] += counts[k]
            self.stdout.write(f'  {schema or "الشركة"}: اتنقل {counts["rotated"]} — على المفتاح الجديد أصلًا '
                              f'{counts["already"]} — مش مقروء {counts["unreadable"]}')
        verb = 'هيتنقل' if dry_run else 'اتنقل'
        self.stdout.write(self.style.SUCCESS(f'{verb} {total["rotated"]} قيمة للمفتاح الجديد'
                                             + (' (تجربة — ما اتكتبش حاجة)' if dry_run else '') + '.'))
        if total['unreadable']:
            self.stdout.write(self.style.WARNING(f'{total["unreadable"]} قيمة مفيش مفتاح بيفتحها — اتسابت زي ما '
                                                 'هي (لازم تتكتب تاني من الشاشة).'))

    @staticmethod
    def _one(new, old, dry_run):
        with transaction.atomic():
            return rotate(new, old, dry_run)
