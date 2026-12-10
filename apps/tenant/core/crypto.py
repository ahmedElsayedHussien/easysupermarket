"""
Values stored encrypted in the database (e-invoicing Client Secret, Local Signer token, national IDs, ID document
numbers), so a database copy alone never reveals them.

Key: FIELD_ENCRYPTION_KEY (.env, a Fernet key — a new install gets its own from setup_database.bat). An install from
before it existed derives the key from SECRET_KEY («the legacy key»); once FIELD_ENCRYPTION_KEY is set, values under
the legacy key still read (MultiFernet) and `manage.py rotate_field_key` re-encrypts them with the new one.

A value no key opens (the key in .env was changed or lost) is NEVER wiped: it reads as an UnreadableValue — shown
empty, carrying the ciphertext — and saving the row writes that ciphertext back unchanged, so putting the right key
back brings it back. A new value typed over it is saved with the current key (keep_unreadable for a blank field).
check_encryption_keys() counts them (the red card on the dashboards, `manage.py check_encryption`).

Never encrypt what is searched, summed or shown in reports (amounts, prices, quantities, names, phones).

    EncryptedCharField  a CharField that encrypts on save and decrypts on load (old plain values still read).
"""
import base64
import hashlib
import logging
import os

from django.conf import settings
from django.db import models

logger = logging.getLogger(__name__)
PREFIX = 'enc1$'


def legacy_key():
    """The key derived from SECRET_KEY (installs from before FIELD_ENCRYPTION_KEY)."""
    digest = hashlib.sha256(('field-encryption:' + settings.SECRET_KEY).encode('utf-8')).digest()
    return base64.urlsafe_b64encode(digest)


def configured_key():
    return (getattr(settings, 'FIELD_ENCRYPTION_KEY', '') or os.environ.get('FIELD_ENCRYPTION_KEY', '')).strip()


def _fernet():
    """Encrypts with FIELD_ENCRYPTION_KEY (else the legacy key); decrypts with either."""
    from cryptography.fernet import Fernet, MultiFernet
    key = configured_key()
    if not key:
        return Fernet(legacy_key())
    return MultiFernet([Fernet(key), Fernet(legacy_key())])


class UnreadableValue(str):
    """A stored value the current key does not open: an empty string everywhere it is shown, holding the ciphertext
    it was read from (``stored``) — written back as it is when the row is saved."""

    def __new__(cls, stored):
        obj = super().__new__(cls, '')
        obj.stored = stored
        return obj

    def __reduce__(self):
        return (UnreadableValue, (self.stored,))


def keep_unreadable(current, new):
    """A form's value for an encrypted field: a blank one keeps an unreadable stored value (never wipes it)."""
    return current if not new and isinstance(current, UnreadableValue) else new


def encrypt(value):
    if isinstance(value, UnreadableValue):
        return value.stored                    # unchanged: the right key opens it again
    if not value or str(value).startswith(PREFIX):
        return value
    return PREFIX + _fernet().encrypt(str(value).encode('utf-8')).decode('ascii')


def decrypt(value):
    if not value or not str(value).startswith(PREFIX):
        return value                       # empty, or a value saved before encryption
    from cryptography.fernet import InvalidToken
    try:
        return _fernet().decrypt(str(value)[len(PREFIX):].encode('ascii')).decode('utf-8')
    except InvalidToken:
        logger.error('an encrypted value can no longer be read (the encryption key in .env changed) — it is kept '
                     'as it is; put the right key back')
        return UnreadableValue(value)


class EncryptedCharField(models.CharField):
    def from_db_value(self, value, expression, connection):
        return decrypt(value)

    def to_python(self, value):
        return decrypt(super().to_python(value))

    def get_prep_value(self, value):
        return encrypt(super().get_prep_value(value))


def encrypted_fields():
    """[(model, field)] of every EncryptedCharField."""
    from django.apps import apps
    return [(m, f) for m in apps.get_models() for f in m._meta.local_fields if isinstance(f, EncryptedCharField)]


def check_encryption_keys(sample=20, connection=None):
    """How many of the stored encrypted values the current key does NOT open — the first ``sample`` of each field
    (the current schema). 0: the key is right."""
    from cryptography.fernet import InvalidToken
    from django.db import connection as default_connection
    conn = connection or default_connection
    q = conn.ops.quote_name
    fernet = _fernet()
    unreadable = 0
    for model, field in encrypted_fields():
        sql = (f'SELECT {q(field.column)} FROM {q(model._meta.db_table)} WHERE {q(field.column)} LIKE %s '
               f'ORDER BY {q(model._meta.pk.column)} LIMIT {int(sample)}')
        with conn.cursor() as cur:
            cur.execute(sql, [PREFIX + '%'])
            values = [row[0] for row in cur.fetchall()]
        for value in values:
            try:
                fernet.decrypt(value[len(PREFIX):].encode('ascii'))
            except (InvalidToken, ValueError):
                unreadable += 1
    return unreadable


def encrypt_existing(model, field_name, schema_editor):
    """A data migration's step: encrypt the plain values already in a column (raw SQL on the historical model's
    table — the values never pass through a model). Values already encrypted are left as they are."""
    _rewrite(model, field_name, schema_editor, lambda v: encrypt(v) if v and not v.startswith(PREFIX) else None)


def decrypt_existing(model, field_name, schema_editor):
    """Its reverse: write the values back in plain."""
    _rewrite(model, field_name, schema_editor, lambda v: decrypt(v) if v and v.startswith(PREFIX) else None)


def _rewrite(model, field_name, schema_editor, change):
    q = schema_editor.quote_name
    meta = model._meta
    table, column, pk = q(meta.db_table), q(meta.get_field(field_name).column), q(meta.pk.column)
    with schema_editor.connection.cursor() as cur:
        cur.execute(f'SELECT {pk}, {column} FROM {table}')
        for row_id, value in cur.fetchall():
            new = change(value)
            if new is not None and new != value:
                cur.execute(f'UPDATE {table} SET {column} = %s WHERE {pk} = %s', [new, row_id])
