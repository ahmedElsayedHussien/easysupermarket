"""Move the partner accounts that sit outside the receivables / payables account to under it (the tree only; every
entry stays as it is):

    python manage.py fix_partner_accounts --dry-run      what would move
    python manage.py fix_partner_accounts --apply        move them
    [--schema <schema>]"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = 'Move partner accounts under the receivables / payables account (tree only).'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='print what would move')
        parser.add_argument('--apply', action='store_true', help='move them')
        parser.add_argument('--schema', type=str, help='only this tenant schema')

    def _run(self, label, apply):
        from apps.tenant.accounting.partner_accounts import fix
        lines = fix(apply=apply)
        for line in lines:
            self.stdout.write(f'[{label}] {line}')
        self.stdout.write(self.style.SUCCESS(f'[{label}] {len(lines)} account(s) {"moved / reported" if apply else "to look at"}.'))

    def handle(self, *args, **options):
        if options['apply'] == options['dry_run']:
            raise CommandError('اختار واحد: --dry-run أو --apply')
        apply = options['apply']
        if 'django_tenants' in getattr(settings, 'INSTALLED_APPS', []):
            from django_tenants.utils import schema_context
            from apps.public.tenants.models import Tenant
            tenants = Tenant.objects.exclude(schema_name='public')
            if options.get('schema'):
                tenants = tenants.filter(schema_name=options['schema'])
            if tenants.exists():
                for tenant in tenants:
                    with schema_context(tenant.schema_name):
                        self._run(tenant.schema_name, apply)
                return
        self._run('current schema', apply)
