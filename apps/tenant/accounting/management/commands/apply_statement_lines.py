"""Classify the main accounts for the financial statements (the default chart's codes, only those still
unclassified — a choice is never changed), for every company or one:

    python manage.py apply_statement_lines [--schema <schema>]

Prints how many accounts it classified, and how many stay unclassified (with postings: shown as «غير مصنّف»)."""
from django.conf import settings
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = 'Classify the main accounts for the financial statements (default chart codes, unclassified only).'

    def add_arguments(self, parser):
        parser.add_argument('--schema', type=str, help='only this tenant schema')

    def _run(self, label):
        from apps.tenant.accounting.statement_lines import (UNCLASSIFIED, apply_defaults, line_map,
                                                            unclassified_with_postings)
        done = apply_defaults()
        left = sum(1 for line in line_map().values() if line == UNCLASSIFIED)
        used = len(unclassified_with_postings())
        self.stdout.write(self.style.SUCCESS(
            f'[{label}] {done} account(s) classified; {left} still unclassified ({used} of them with postings).'))

    def handle(self, *args, **options):
        if 'django_tenants' in getattr(settings, 'INSTALLED_APPS', []):
            from django_tenants.utils import schema_context
            from apps.public.tenants.models import Tenant
            tenants = Tenant.objects.exclude(schema_name='public')
            if options.get('schema'):
                tenants = tenants.filter(schema_name=options['schema'])
            if tenants.exists():
                for tenant in tenants:
                    with schema_context(tenant.schema_name):
                        self._run(tenant.schema_name)
                return
        self._run('current schema')
