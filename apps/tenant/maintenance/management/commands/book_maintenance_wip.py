"""Book «صيانة تحت التنفيذ» for the parts already on open tickets (added before it was automatic): Dr WIP / Cr
inventory at their cost. Shows the list by default (dry run); --apply books them. Never runs by itself in migrate."""
from django.core.management.base import BaseCommand
from django.db import connection


class Command(BaseCommand):
    help = 'قطع التذاكر المفتوحة من غير قيد تحت التنفيذ: الافتراضي عرض، و--apply يعمل القيود.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--schema', help='اسم الشركة (tenant schema)')

    def handle(self, *args, **opts):
        if opts.get('schema'):
            from django_tenants.utils import schema_context
            with schema_context(opts['schema']):
                return self._run(opts['apply'])
        return self._run(opts['apply'])

    def _run(self, apply):
        from apps.tenant.maintenance.models import MaintenanceTicket, TicketPart
        parts = list(TicketPart.objects.exclude(ticket__status__in=MaintenanceTicket.CLOSED_STATUSES)
                     .filter(wip_entry__isnull=True, stock_deducted=True, actual_cost__gt=0)
                     .select_related('product', 'ticket').order_by('ticket_id', 'pk'))
        schema = getattr(connection, 'schema_name', '')
        for p in parts:
            self.stdout.write(f'[{schema}] تذكرة #{p.ticket_id}: {p.product.name} × {p.quantity} — تكلفة {p.actual_cost}')
        if not parts:
            self.stdout.write(f'[{schema}] كل قطع التذاكر المفتوحة ليها قيد تحت التنفيذ.')
            return
        if not apply:
            self.stdout.write(self.style.WARNING(f'{len(parts)} قطعة — شغّل تاني بـ --apply.'))
            return
        for p in parts:
            p.book_wip()
        self.stdout.write(self.style.SUCCESS(f'اتعمل {len(parts)} قيد تحت التنفيذ.'))
