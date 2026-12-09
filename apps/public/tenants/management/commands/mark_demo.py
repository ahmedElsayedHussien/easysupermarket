"""Mark a company as a demo (the only kind `manage.py reset_demo` may wipe), or unmark it with --off.

    python manage.py mark_demo --schema test
    python manage.py mark_demo --schema test --off
"""
from django.core.management.base import BaseCommand, CommandError
from django_tenants.utils import get_public_schema_name

from apps.public.tenants.models import Tenant


class Command(BaseCommand):
    help = 'تعليم شركة كتجريبية (تقدر تتمسح بـ reset_demo) أو شيل العلامة بـ --off'

    def add_arguments(self, parser):
        parser.add_argument('--schema', required=True)
        parser.add_argument('--off', action='store_true', help='شيل علامة «تجريبية»')

    def handle(self, *args, schema, off=False, **options):
        if schema == get_public_schema_name():
            raise CommandError('مينفعش على public.')
        tenant = Tenant.objects.filter(schema_name=schema).first()
        if tenant is None:
            raise CommandError(f'مفيش شركة schema بتاعها «{schema}».')
        tenant.is_demo = not off
        tenant.save(update_fields=['is_demo'])
        state = 'تجريبية' if tenant.is_demo else 'مش تجريبية'
        self.stdout.write(self.style.SUCCESS(f'«{tenant.name}» ({schema}) بقت {state}.'))
