"""
manage.py purge_idempotency_records [--days 30]

Deletes the IdempotencyRecord rows (one per guarded form submission, core.idempotency.idempotent_post) older than
--days. A key only matters for the minutes / hours after its submission (a double click, a refresh, a resend),
so the table never needs to keep more. Run periodically — auto_backup runs it for every tenant.
"""
import datetime

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone


def purge_idempotency_records(days=30):
    """Delete records older than ``days`` days; returns how many."""
    from apps.tenant.core.models import IdempotencyRecord
    if days < 1:
        raise ValueError('days must be at least 1')
    cutoff = timezone.now() - datetime.timedelta(days=days)
    deleted, _ = IdempotencyRecord.objects.filter(created_at__lt=cutoff).delete()
    return deleted


class Command(BaseCommand):
    help = 'Delete idempotency records (duplicate-submission guard) older than --days (default 30).'

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=30)

    def handle(self, *args, **opts):
        try:
            n = purge_idempotency_records(opts['days'])
        except ValueError as e:
            raise CommandError(str(e))
        self.stdout.write(f'idempotency records: {n} deleted (older than {opts["days"]} days)')
