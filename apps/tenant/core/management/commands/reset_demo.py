"""Wipe one company's data and set up fresh demo data (development only):

    python manage.py reset_demo --schema test [--activity supermarket] [--with-transactions] [--yes]

Guards first: refused unless settings.DEBUG and settings.ALLOW_DEMO_RESET (.env, off by default), never on public,
never on a company not marked as a demo (Tenant.is_demo), the schema typed back to confirm (unless --yes), and a
backup taken first (its path printed).
Then the company's schema is dropped and created again (migrate_schemas for that company only: empty tables, the
chart of accounts from post_migrate); the company (Tenant / Domain in public) and its subscription stay as they are.
The users live in public: they stay, and are linked to the company again (the demo users with their roles, the
others with the role they had). The data itself: apps.tenant.core.demo_data (through the application's services),
then its checks — each failure shown — and a summary. ``--activity`` (core.activity_presets) chooses the company's
modules: only their data is made."""
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from apps.tenant.core.activity_presets import DEFAULT_DEMO, PRESETS


class Command(BaseCommand):
    help = 'Wipe a company and set up demo data (development only).'

    def add_arguments(self, parser):
        parser.add_argument('--schema', required=True, help='the company schema to reset')
        parser.add_argument('--activity', default=DEFAULT_DEMO, choices=list(PRESETS),
                            help='the company activity: its modules, and data of those modules only')
        parser.add_argument('--with-transactions', action='store_true', help='three months of movements too')
        parser.add_argument('--yes', action='store_true', help='no confirmation prompt')

    # --- guards ---------------------------------------------------------------------------------------------------
    def _guard(self, schema, yes):
        if not settings.DEBUG:
            raise CommandError('مرفوض: DEBUG = False — الأمر ده للتطوير بس.')
        if not getattr(settings, 'ALLOW_DEMO_RESET', False):
            raise CommandError('مرفوض: ALLOW_DEMO_RESET مش True (بيتفعل في إعدادات التطوير بس).')
        from django_tenants.utils import get_public_schema_name
        if schema == get_public_schema_name():
            raise CommandError('مرفوض: مينفعش على public.')
        from apps.public.tenants.models import Tenant
        tenant = Tenant.objects.filter(schema_name=schema).first()
        if tenant is None:
            raise CommandError(f'مفيش شركة schema بتاعها «{schema}».')
        if not tenant.is_demo:
            raise CommandError(f'الشركة دي مش متعلّمة تجريبية («{tenant.name}») — علّمها من شاشة الشركات أو بـ '
                               f'python manage.py mark_demo --schema {schema}')
        if not yes:
            typed = input(f'هيتمسح كل بيانات «{tenant.name}» ({schema}). اكتب اسم الـ schema للتأكيد: ').strip()
            if typed != schema:
                raise CommandError('التأكيد مش مطابق — ما اتعملش حاجة.')
        return tenant

    def _backup(self, schema):
        from django_tenants.utils import schema_context
        from apps.tenant.core.backup_service import create_backup
        with schema_context(schema):
            ok, name, path = create_backup(prefix='before_reset_demo_')
        if not ok:
            raise CommandError(f'النسخة الاحتياطية فشلت ({name}) — ما اتمسحش حاجة.')
        self.stdout.write(self.style.SUCCESS(f'نسخة احتياطية: {path}'))

    # --- the wipe -------------------------------------------------------------------------------------------------
    def _employees(self, schema):
        """The users linked to the company now (username → role): they are linked again after the wipe."""
        from django_tenants.utils import schema_context
        with schema_context(schema):
            from apps.tenant.core.models import Employee
            return dict(Employee.objects.values_list('user__username', 'role'))

    STOP_SERVER = 'الـ schema لسه مستخدم من جلسة تانية — اقفل السيرفر (runserver) وجرّب تاني.'

    def _close_sessions(self, schema):
        """The other sessions holding locks on this schema's tables (a running server, a shell) are closed — a
        DROP waits for them otherwise. Sessions without a lock block nothing."""
        from django.db import DatabaseError
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT DISTINCT l.pid FROM pg_locks l JOIN pg_class c ON c.oid = l.relation '
                'JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s AND l.pid <> pg_backend_pid()',
                [schema])
            pids = [r[0] for r in cursor.fetchall()]
            for pid in pids:
                try:
                    cursor.execute('SELECT pg_terminate_backend(%s)', [pid])
                except DatabaseError:
                    raise CommandError(self.STOP_SERVER)
        if pids:
            self.stdout.write(f'اتقفلت {len(pids)} جلسة مفتوحة على «{schema}».')

    def _recreate(self, schema):
        from django.db import DatabaseError, transaction
        connection.set_schema_to_public()
        qn = connection.ops.quote_name
        self._close_sessions(schema)
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '10s'")             # a session still in the way: stop
                cursor.execute(f'DROP SCHEMA IF EXISTS {qn(schema)} CASCADE')
                cursor.execute(f'CREATE SCHEMA {qn(schema)}')
        except DatabaseError:
            raise CommandError(self.STOP_SERVER)
        call_command('migrate_schemas', schema_name=schema, interactive=False, verbosity=0)
        self.stdout.write(self.style.SUCCESS(f'الـ schema «{schema}» اتعمل من جديد.'))

    def handle(self, *args, **options):
        schema = options['schema'].strip()
        self._guard(schema, options['yes'])
        self._backup(schema)
        linked = self._employees(schema)
        self._recreate(schema)
        from django_tenants.utils import schema_context
        from apps.tenant.core import demo_data
        with schema_context(schema):
            summary = demo_data.setup_demo_data(with_transactions=options['with_transactions'],
                                                keep_users=linked, log=self.stdout.write,
                                                activity=options['activity'])
            checks = demo_data.run_checks()
        failed = [c for c in checks if not c['ok']]
        for c in checks:
            style = self.style.SUCCESS if c['ok'] else self.style.ERROR
            self.stdout.write(style(f'{"✔" if c["ok"] else "✖"} {c["name"]}: {c["detail"]}'))
        self.stdout.write('')
        for label, count in summary['counts'].items():
            self.stdout.write(f'  {label}: {count}')
        self.stdout.write(self.style.SUCCESS(f'\nاليوزرات (الباسورد: {demo_data.PASSWORD}): '
                                             + '، '.join(summary['users'])))
        from apps.public.tenants.models import Domain
        domain = Domain.objects.filter(tenant__schema_name=schema, is_primary=True).values_list('domain', flat=True)
        port = getattr(settings, 'DEV_PORT', 8000)
        self.stdout.write(self.style.SUCCESS(f'الدخول: http://{domain.first() or "localhost"}:{port}/'))
        if failed:
            raise CommandError(f'{len(failed)} فحص فشل — راجع اللي فوق.')
