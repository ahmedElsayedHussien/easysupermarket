"""Book the opening entry of the opening-balance assets made before it was automatic (OPENING-ASSET-<id>).
Shows the list by default (dry run); --apply books them. Never runs by itself in migrate."""
from django.core.management.base import BaseCommand
from django.db import connection


class Command(BaseCommand):
    help = 'قيود الأصول الافتتاحية القديمة: --dry-run (الافتراضي) يعرض القايمة، و--apply يعمل القيود.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='اعمل القيود فعلًا')
        parser.add_argument('--schema', help='اسم الشركة (tenant schema)')
        parser.add_argument('--date', help='تاريخ بداية الشغل على البرنامج (YYYY-MM-DD) للأصول اللي مالهاش تاريخ رصيد '
                                           'أول المدة — الافتراضي النهارده')

    def handle(self, *args, **opts):
        if opts.get('schema'):
            from django_tenants.utils import schema_context
            with schema_context(opts['schema']):
                return self._run(opts['apply'], opts.get('date'))
        return self._run(opts['apply'], opts.get('date'))

    def _run(self, apply, raw_date=None):
        import datetime
        from django.core.management.base import CommandError
        from django.utils import timezone
        try:
            start = datetime.date.fromisoformat(raw_date) if raw_date else timezone.localdate()
        except ValueError:
            raise CommandError('--date لازم يكون YYYY-MM-DD')
        from apps.tenant.accounting.asset_services import assets_without_opening, book_asset_opening, opening_amounts
        assets = assets_without_opening()
        schema = getattr(connection, 'schema_name', '')
        if not assets:
            self.stdout.write(f'[{schema}] كل الأصول الافتتاحية ليها قيد.')
            return
        for a in assets:
            cost, dep, net = opening_amounts(a)
            self.stdout.write(f'[{schema}] {a.code} {a.name}: تكلفة {cost} / مجمع {dep} / صافي {net} — '
                              f'القيد بتاريخ {a.opening_balance_date or start}')
        if not apply:
            self.stdout.write(self.style.WARNING(f'{len(assets)} أصل — شغّل تاني بـ --apply علشان تتعمل القيود.'))
            return
        from apps.tenant.accounting.models import FixedAsset
        for a in assets:
            if not a.opening_balance_date:
                FixedAsset.objects.filter(pk=a.pk).update(opening_balance_date=start)
                a.opening_balance_date = start
            book_asset_opening(a)
        self.stdout.write(self.style.SUCCESS(f'اتعمل {len(assets)} قيد افتتاحي.'))
