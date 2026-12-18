"""«إعادة تصنيف التالف» by hand (it runs by itself after every migrate): the damaged warehouses' old stock moved from
1140 to 1141 in one entry — once only (inventory.inventory_account.reclassify_damaged_stock).

    python manage.py tenant_command reclassify_damaged_stock --schema=<schema>
"""
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = 'Move the damaged warehouses\' old stock from 1140 to 1141 (one entry, once only).'

    def handle(self, *args, **options):
        from apps.tenant.inventory.inventory_account import reclassify_damaged_stock
        entry = reclassify_damaged_stock()
        if entry is None:
            self.stdout.write('مفيش حاجة تتنقل (اتعملت قبل كده، أو مفيش تالف قديم).')
        else:
            total = sum(i.debit for i in entry.items.all())
            self.stdout.write(self.style.SUCCESS(f'اتعمل قيد {entry.reference} بـ {total:.2f}'))
