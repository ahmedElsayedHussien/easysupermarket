"""
Move the files uploaded before the per-company folders into MEDIA_ROOT/<schema>/… and point their rows there.

    python manage.py move_media_to_tenants --dry-run     # what would move
    python manage.py move_media_to_tenants

A file used by two companies is copied to each; the old copy is removed only once every company has its own.
A row whose file is missing on disk is left as it is (reported).
"""
import contextlib
import os
import shutil

from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand

from apps.tenant.core.media import FILE_FIELDS, tenant_folder
from apps.tenant.core.management.commands.rotate_field_key import _schemas


def _context(schema):
    if schema is None:
        return contextlib.nullcontext()
    from django_tenants.utils import schema_context
    return schema_context(schema)


def move_current(dry_run=False, log=print):
    """Copy the current company's legacy files into its folder and update the rows.
    Returns (moved rows, missing files, {old names copied})."""
    root = str(settings.MEDIA_ROOT)
    folder = tenant_folder()
    moved, missing, copied = 0, 0, set()
    for app_label, model_name, field, _kind in FILE_FIELDS:
        model = apps.get_model(app_label, model_name)
        rows = (model._default_manager.exclude(**{f'{field}__startswith': folder + '/'})
                .exclude(**{field: ''}).exclude(**{f'{field}__isnull': True}).values_list('pk', field))
        for pk, name in rows:
            src = os.path.join(root, *name.replace('\\', '/').split('/'))
            new = f'{folder}/{name.replace(chr(92), "/")}'
            if not os.path.isfile(src):
                missing += 1
                log(f'  ⚠ مش موجود على الديسك: {name}')
                continue
            log(f'  {name} → {new}')
            moved += 1
            if dry_run:
                continue
            dst = os.path.join(root, *new.split('/'))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if not os.path.exists(dst):
                shutil.copy2(src, dst)
            model._default_manager.filter(pk=pk).update(**{field: new})   # no signals: nothing is re-encoded
            copied.add(src)
    return moved, missing, copied


class Command(BaseCommand):
    help = 'ينقل الملفات المرفوعة القديمة لفولدر كل شركة (media/<schema>/…) ويحدّث مساراتها.'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='اعرض اللي هيتنقل من غير ما تنقل.')

    def handle(self, *args, dry_run=False, **options):
        copied, total, missing = set(), 0, 0
        for schema in _schemas():
            with _context(schema):
                self.stdout.write(f'— {tenant_folder()}')
                m, miss, c = move_current(dry_run, log=self.stdout.write)
                total, missing = total + m, missing + miss
                copied |= c
        for src in copied:                      # every company has its own copy now
            with contextlib.suppress(OSError):
                os.remove(src)
        verb = 'هيتنقل' if dry_run else 'اتنقل'
        self.stdout.write(self.style.SUCCESS(f'{verb} {total} ملف.') + (f' ({missing} مش موجود على الديسك)' if missing else ''))
