"""
فحص صنف «اختفى» — قراءة بس، مش بيعدّل أي حاجة.

    manage.py tenant_command diagnose_product --schema=<schema> --q "<part of the name or the barcode>"
    manage.py tenant_command diagnose_product --schema=<schema> --suspects     (no name needed)

For every product whose name / barcode matches: active or not, type, category; its stock per warehouse with
the warehouse's branch, is_damaged, and whether it is a rep's van or «توالف العربية»; every opening-balance batch
with that same warehouse information; the last stock movements; the last audit-log lines (who deactivated /
edited it). An item missing from the POS and the items screen is usually: inactive, or its stock sitting in a
warehouse that is not sold from (a damaged store, a van, another branch).
"""
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q, Sum


class Command(BaseCommand):
    help = 'Read-only diagnosis of a product that «disappeared» (stock per warehouse, opening balances, history).'

    def add_arguments(self, parser):
        parser.add_argument('--q', default='', help='part of the name, or the barcode')
        parser.add_argument('--suspects', action='store_true',
                            help='list the products most likely to look «missing» (no name needed)')
        parser.add_argument('--limit', type=int, default=5, help='at most this many matching products')

    def handle(self, *args, **opts):
        from apps.tenant.core.models import AuditLog
        from apps.tenant.inventory.models import InventoryBatch, Product, StockMovement
        from apps.tenant.invoicing.models import SalesRep
        q = (opts['q'] or '').strip()
        if opts['suspects']:
            return self.suspects()
        if not q:
            raise CommandError('اكتب جزء من الاسم أو الباركود (--q) أو استخدم --suspects.')
        products = list(Product.objects.filter(
            Q(name__icontains=q) | Q(barcode=q) | Q(uoms__barcode=q) | Q(extra_barcodes__barcode=q))
            .select_related('category').distinct().order_by('id')[:opts['limit']])
        if not products:
            self.stdout.write(f'مفيش صنف اسمه أو باركوده فيه «{q}» — ممكن يكون اتمسح أو اسمه اتغيّر (شوف سجل التعديلات).')
            return
        vans = set(SalesRep.objects.exclude(van_warehouse=None).values_list('van_warehouse_id', flat=True))
        van_stores = set(SalesRep.objects.exclude(van_damaged_warehouse=None)
                         .values_list('van_damaged_warehouse_id', flat=True))

        def where(w):
            if w is None:
                return '—'
            tags = []
            if not w.is_active:
                tags.append('مش نشط')
            if w.is_damaged:
                tags.append('مخزن توالف')
            if w.pk in vans:
                tags.append('عربية مندوب')
            if w.pk in van_stores:
                tags.append('توالف عربية')
            branch = w.branch.name if w.branch_id else '—'
            return f'{w.name} [#{w.pk}، فرع {branch}' + (f'، {"، ".join(tags)}' if tags else '') + ']'

        w = self.stdout.write
        for p in products:
            w('=' * 78)
            w(f'#{p.pk} {p.name} | باركود: {p.barcode or "—"} | نشط: {"أيوه" if p.is_active else "لأ ← مش هيظهر في نقطة البيع"}'
              f' | النوع: {p.product_type} | القسم: {p.category.name if p.category_id else "—"}'
              + ('' if not p.category_id or getattr(p.category, 'is_active', True) else ' (القسم مش نشط)'))
            batches = InventoryBatch.objects.filter(product=p).select_related('warehouse__branch')
            per_wh = (batches.values('warehouse_id').annotate(q=Sum('quantity_remaining')).order_by('warehouse_id'))
            wh_by_id = {b.warehouse_id: b.warehouse for b in batches}
            w('  الرصيد حسب المخزن:')
            if not per_wh:
                w('    مفيش أي دفعات مخزون خالص.')
            for row in per_wh:
                w(f'    {where(wh_by_id.get(row["warehouse_id"]))}: {row["q"].normalize():f}')
            opening = (batches.filter(Q(batch_number__startswith='رصيد') | Q(movements__movement_type='OPENING_BALANCE'))
                       .distinct().order_by('created_at'))
            w('  دفعات رصيد أول المدة:')
            if not opening:
                w('    مفيش.')
            from apps.tenant.services.opening_stock_service import misplaced_openings
            misplaced = set(misplaced_openings(p).values_list('pk', flat=True))
            for b in opening:
                w(f'    دفعة #{b.pk} «{b.batch_number}» — {where(b.warehouse)} — الكمية {b.quantity_original.normalize():f}'
                  f' الباقي {b.quantity_remaining.normalize():f} بتكلفة {b.unit_cost} — {b.created_at:%Y-%m-%d %H:%M}')
                if b.pk in misplaced:
                    w(f'      ⚠ رصيد أول المدة ده اتسجّل في مخزن غلط (مش بيتباع منه) — صفّره من شاشة رصيد أول المدة '
                      f'/inventory/products/{p.pk}/opening-stock/ وسجّله في المخزن الرئيسي.')
            w('  آخر حركات المخزون:')
            for m in StockMovement.objects.filter(product=p).select_related('warehouse__branch').order_by('-id')[:10]:
                w(f'    {m.created_at:%Y-%m-%d %H:%M} {m.movement_type} {m.quantity.normalize():f} — {where(m.warehouse)}'
                  f' — {m.reference or ""}')
            w('  آخر سطور سجل التعديلات على الصنف:')
            logs = AuditLog.objects.filter(content_type__model='product', object_id=str(p.pk)).order_by('-id')[:10]
            if not logs:
                w('    مفيش.')
            for log in logs:
                w(f'    {log.created_at:%Y-%m-%d %H:%M} {log.action} بواسطة {log.username or "النظام"}: {log.changes}')

    def suspects(self):
        """Products that look «missing» from the POS / sellable stock, without knowing their name."""
        from apps.tenant.inventory.models import InventoryBatch, Product
        from apps.tenant.invoicing.models import SalesRep
        hidden = set(SalesRep.objects.exclude(van_warehouse=None).values_list('van_warehouse_id', flat=True))
        hidden |= set(SalesRep.objects.exclude(van_damaged_warehouse=None).values_list('van_damaged_warehouse_id',
                                                                                     flat=True))
        on_hand = InventoryBatch.objects.filter(quantity_remaining__gt=0)
        sellable = on_hand.filter(warehouse__is_active=True, warehouse__is_damaged=False).exclude(
            warehouse_id__in=hidden)
        w = self.stdout.write
        inactive = Product.objects.filter(is_active=False, pk__in=on_hand.values('product_id')).order_by('name')
        w(f'1) أصناف مش نشطة وعليها رصيد ({inactive.count()}) — مش بتظهر في نقطة البيع:')
        for p in inactive[:50]:
            w(f'   #{p.pk} {p.name} ({p.barcode or "—"})')
        only_hidden = (Product.objects.filter(is_active=True, pk__in=on_hand.values('product_id'))
                       .exclude(pk__in=sellable.values('product_id')).order_by('name'))
        w(f'2) أصناف رصيدها كله في مخزن توالف / عربية / مخزن مش نشط ({only_hidden.count()}) — رصيدها المتاح صفر:')
        for p in only_hidden[:50]:
            w(f'   #{p.pk} {p.name} ({p.barcode or "—"})')
        from django.db.models import Q
        bad_opening = (InventoryBatch.objects.filter(Q(batch_number__startswith='رصيد')
                                                     | Q(movements__movement_type='OPENING_BALANCE'))
                       .filter(Q(warehouse__is_damaged=True) | Q(warehouse_id__in=hidden) | Q(warehouse__is_active=False))
                       .select_related('product', 'warehouse').distinct().order_by('product__name'))
        w(f'3) أرصدة أول مدة في مخزن توالف / عربية / مخزن مش نشط ({bad_opening.count()}) — اتسجّلت في مخزن غلط:')
        for b in bad_opening[:50]:
            w(f'   #{b.product_id} {b.product.name} — {b.warehouse.name} (#{b.warehouse_id}) — '
              f'الباقي {b.quantity_remaining.normalize():f} — صفّره من /inventory/products/{b.product_id}/opening-stock/ '
              'وسجّله في المخزن الرئيسي')
        w('للتفاصيل: --q "<اسم الصنف>"')
