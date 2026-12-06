"""Book the opening entry of the opening-balance assets made before it was automatic (OPENING-ASSET-<id>).
Shows the list by default (dry run); --apply books them. Never runs by itself in migrate."""
from django.core.management.base import BaseCommand
from django.db import connection


class Command(BaseCommand):
    help = 'قيود الأصول الافتتاحية القديمة: --dry-run (الافتراضي) يعرض القايمة، و--apply يعمل القيود.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='اعمل القيود فعلًا')
        parser.add_argument('--schema', help='اسم الشركة (tenant schema)')

    def handle(self, *args, **opts):
        if opts.get('schema'):
            from django_tenants.utils import schema_context
            with schema_context(opts['schema']):
                return self._run(opts['apply'])
        return self._run(opts['apply'])

    def _run(self, apply):
        from apps.tenant.accounting.asset_services import assets_without_opening, book_asset_opening, opening_amounts
        assets = assets_without_opening()
        schema = getattr(connection, 'schema_name', '')
        if not assets:
            self.stdout.write(f'[{schema}] كل الأصول الافتتاحية ليها قيد.')
            return
        for a in assets:
            cost, dep, net = opening_amounts(a)
            self.stdout.write(f'[{schema}] {a.code} {a.name}: تكلفة {cost} / مجمع {dep} / صافي {net} ({a.purchase_date})')
        if not apply:
            self.stdout.write(self.style.WARNING(f'{len(assets)} أصل — شغّل تاني بـ --apply علشان تتعمل القيود.'))
            return
        for a in assets:
            book_asset_opening(a)
        self.stdout.write(self.style.SUCCESS(f'اتعمل {len(assets)} قيد افتتاحي.'))
