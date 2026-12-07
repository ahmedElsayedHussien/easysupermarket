"""تقارير المخزون: النواقص، الزيادة، الصلاحية، التقييم، رصيد المخازن، حركة الصنف، الراكد."""
from django.views.generic import ListView
from django.db.models import Sum, Count, F, Q
from django.db.models.functions import Coalesce
from decimal import Decimal
from apps.tenant.core.mixins import CustomPermissionRequiredMixin
from apps.tenant.core.access import filter_by_branch
from apps.tenant.inventory.models import Product, InventoryBatch
from django.utils import timezone
from datetime import timedelta

from ._common import CsvExportMixin, _date_param


class LowStockReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_inventory_reports'
    template_name = 'reports/inventory_low_stock.html'
    context_object_name = 'products'
    paginate_by = 50
    csv_filename = "low_stock_report.csv"

    def get_csv_headers(self):
        return ['الباركود', 'اسم الصنف', 'الرصيد الحالي', 'حد الطلب', 'النقص']

    def get_csv_row(self, obj):
        return [
            obj.barcode or '-',
            obj.name,
            obj.current_stock,
            obj.min_stock_level,
            obj.min_stock_level - obj.current_stock if obj.current_stock < obj.min_stock_level else 0
        ]

    def get_queryset(self):
        # We need to calculate current stock for each product.
        # Since it's a method on Product, we can annotate it using a Subquery,
        # or we can fetch all active products with min_stock > 0 and calculate in python.
        # Using annotation for better DB performance.
        from django.db.models import OuterRef, Subquery, Value, DecimalField
        from django.db.models.functions import Coalesce

        stock_subquery = filter_by_branch(InventoryBatch.objects.filter(
            product_id=OuterRef('pk')
        ).exclude(warehouse__is_damaged=True), self.request, 'warehouse__branch').values('product_id').annotate(
            total=Sum('quantity_remaining')
        ).values('total')

        qs = Product.objects.filter(is_active=True, min_stock_level__gt=0).annotate(
            current_stock=Coalesce(Subquery(stock_subquery), Value(0), output_field=DecimalField())
        ).filter(current_stock__lte=F('min_stock_level')).order_by('current_stock')

        search_query = self.request.GET.get('search_query')
        if search_query:
            qs = qs.filter(Q(name__icontains=search_query) | Q(barcode__icontains=search_query))
        
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'تقرير نواقص المخزون'
        context['search_query'] = self.request.GET.get('search_query', '')
        return context


class OverstockReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_inventory_reports'
    template_name = 'reports/inventory_overstock.html'
    context_object_name = 'products'
    paginate_by = 50
    csv_filename = "overstock_report.xlsx"

    def get_csv_headers(self):
        return ['الباركود', 'اسم الصنف', 'الرصيد الحالي', 'الحد الأقصى للمخزون', 'الكمية الفائضة', 'تكلفة الوحدة', 'إجمالي رأس المال الفائض']

    def get_csv_row(self, obj):
        cost = obj.last_purchase_price or Decimal('0')
        excess = getattr(obj, 'excess_qty', None)
        if excess is None:
            excess = obj.current_stock - obj.max_stock_level if obj.current_stock > obj.max_stock_level else Decimal('0')
        excess_val = excess * cost
        return [
            obj.barcode or '-',
            obj.name,
            float(obj.current_stock),
            float(obj.max_stock_level),
            float(excess),
            float(cost),
            float(excess_val)
        ]

    def get_queryset(self):
        from django.db.models import OuterRef, Subquery, Value, DecimalField, F, Q, Sum, Count, Case, When
        from django.db.models.functions import Coalesce
        from apps.tenant.inventory.models import SerialItem

        stock_subquery = filter_by_branch(InventoryBatch.objects.filter(
            product_id=OuterRef('pk')
        ), self.request, 'warehouse__branch').values('product_id').annotate(
            total=Sum('quantity_remaining')
        ).values('total')

        serial_subquery = filter_by_branch(SerialItem.objects.filter(
            product_id=OuterRef('pk'),
            is_sold=False
        ), self.request, 'warehouse__branch').values('product_id').annotate(
            total=Count('id')
        ).values('total')

        qs = Product.objects.filter(is_active=True, max_stock_level__gt=0).annotate(
            current_stock=Case(
                When(product_type='SERIALIZED', then=Coalesce(Subquery(serial_subquery), Value(0), output_field=DecimalField())),
                default=Coalesce(Subquery(stock_subquery), Value(0), output_field=DecimalField()),
                output_field=DecimalField()
            )
        ).filter(current_stock__gt=F('max_stock_level')).order_by('-current_stock')

        search_query = self.request.GET.get('search_query')
        if search_query:
            qs = qs.filter(Q(name__icontains=search_query) | Q(barcode__icontains=search_query))
        
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'تقرير فائض وتكدس المخزون (Overstock)'
        context['search_query'] = self.request.GET.get('search_query', '')
        
        object_list = context.get('products') or []
        for p in object_list:
            cost = p.last_purchase_price or Decimal('0')
            excess = p.current_stock - p.max_stock_level if p.current_stock > p.max_stock_level else Decimal('0')
            p.excess_qty = excess
            p.excess_cost = excess * cost
            p.overstock_pct = round(((p.current_stock - p.max_stock_level) / p.max_stock_level) * 100, 1) if p.max_stock_level > 0 else 0

        # تجميع إجماليات الفائض ورأس المال المجمد مباشرة بقاعدة البيانات
        base_qs = self.get_queryset()
        overstock_agg = base_qs.aggregate(
            total_excess_items=Count('id'),
            total_excess_qty=Coalesce(Sum(F('current_stock') - F('max_stock_level')), Decimal('0.00')),
            total_frozen_capital=Coalesce(Sum((F('current_stock') - F('max_stock_level')) * F('last_purchase_price')), Decimal('0.00'))
        )

        context['total_excess_items'] = overstock_agg['total_excess_items']
        context['total_excess_qty'] = overstock_agg['total_excess_qty']
        context['total_frozen_capital'] = overstock_agg['total_frozen_capital']
        return context


class ProductExpiryReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_inventory_reports'
    template_name = 'reports/inventory_expiry.html'
    context_object_name = 'batches'
    paginate_by = 50
    csv_filename = "product_expiry_report.csv"

    def get_csv_headers(self):
        return ['الباركود', 'اسم الصنف', 'تاريخ الصلاحية', 'المخزن', 'الكمية المتبقية', 'الحالة']

    def get_csv_row(self, obj):
        today = timezone.localdate()
        status = "منتهي" if obj.expiry_date and obj.expiry_date <= today else "قارب على الانتهاء"
        return [
            obj.product.barcode or '-',
            obj.product.name,
            obj.expiry_date.strftime('%Y-%m-%d') if obj.expiry_date else '-',
            obj.warehouse.name,
            obj.quantity_remaining,
            status
        ]

    def get_queryset(self):
        # Items with expiry date that are not exhausted
        qs = InventoryBatch.objects.filter(
            quantity_remaining__gt=0,
            expiry_date__isnull=False
        ).select_related('product', 'warehouse')
        qs = filter_by_branch(qs, self.request, 'warehouse__branch')

        # Filter by days to expire
        days = self.request.GET.get('days', '30')
        try:
            days_int = int(days)
        except ValueError:
            days_int = 30
            
        target_date = timezone.localdate() + timedelta(days=days_int)
        qs = qs.filter(expiry_date__lte=target_date).order_by('expiry_date')

        search_query = self.request.GET.get('search_query')
        if search_query:
            qs = qs.filter(Q(product__name__icontains=search_query) | Q(product__barcode__icontains=search_query))

        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'تقرير صلاحيات المنتجات'
        context['search_query'] = self.request.GET.get('search_query', '')
        context['days'] = self.request.GET.get('days', '30')
        context['today'] = timezone.localdate()
        return context


class InventoryValuationReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_inventory_reports'
    template_name = 'reports/inventory_valuation.html'
    context_object_name = 'products'
    paginate_by = 50
    csv_filename = "inventory_valuation_report.csv"

    def get_csv_headers(self):
        return ['الباركود', 'اسم الصنف', 'الرصيد الفعلي', 'متوسط التكلفة', 'القيمة الإجمالية']

    def get_csv_row(self, obj):
        total_val = getattr(obj, 'total_value', getattr(obj, 'total_val', Decimal('0')))
        curr_stock = getattr(obj, 'current_stock', Decimal('0'))
        avg_cost = getattr(obj, 'avg_cost', None)
        if avg_cost is None:
            avg_cost = round(total_val / curr_stock, 4) if curr_stock > 0 else Decimal('0')
        return [
            obj.barcode or '-',
            obj.name,
            curr_stock,
            avg_cost,
            total_val
        ]

    def get_queryset(self):
        # We need actual stock and actual cost.
        from django.db.models import OuterRef, Subquery, Value, DecimalField, F, ExpressionWrapper
        from django.db.models.functions import Coalesce

        # 1. Total stock
        stock_subquery = filter_by_branch(InventoryBatch.objects.filter(
            product_id=OuterRef('pk')
        ), self.request, 'warehouse__branch').values('product_id').annotate(
            total=Sum('quantity_remaining')
        ).values('total')

        # 2. Total cost value (sum of quantity_remaining * unit_cost)
        # Using ExpressionWrapper to calculate the sum properly
        cost_subquery = filter_by_branch(InventoryBatch.objects.filter(
            product_id=OuterRef('pk')
        ), self.request, 'warehouse__branch').values('product_id').annotate(
            total_cost_val=Sum(ExpressionWrapper(F('quantity_remaining') * F('unit_cost'), output_field=DecimalField()))
        ).values('total_cost_val')

        # every product with a batch not at zero (in the branch scope) — a stopped product's stock is still stock,
        # and a negative balance shows (marked)
        held = filter_by_branch(InventoryBatch.objects.exclude(quantity_remaining=0), self.request,
                                'warehouse__branch').values('product_id')
        qs = Product.objects.filter(pk__in=held).annotate(
            current_stock=Coalesce(Subquery(stock_subquery), Value(0), output_field=DecimalField()),
            total_val=Coalesce(Subquery(cost_subquery), Value(0), output_field=DecimalField())
        ).order_by('-total_val')

        search_query = self.request.GET.get('search_query')
        if search_query:
            qs = qs.filter(Q(name__icontains=search_query) | Q(barcode__icontains=search_query))

        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'تقرير جرد المخزون الفعلي (التقييم)'
        context['search_query'] = self.request.GET.get('search_query', '')
        
        # Calculate grand totals via database aggregation without iterating entire queryset in Python
        from django.db.models import Value, DecimalField
        from django.db.models.functions import Coalesce
        totals = self.get_queryset().aggregate(
            total_qty=Coalesce(Sum('current_stock'), Value(0), output_field=DecimalField()),
            total_value=Coalesce(Sum('total_val'), Value(0), output_field=DecimalField())
        )
        context['grand_totals'] = {
            'total_qty': totals['total_qty'],
            'total_value': totals['total_value']
        }
        from apps.tenant.core.access import get_branch_scope
        if get_branch_scope(self.request) is None:
            # the whole company (never a branch's): the batches against the inventory account 1140
            from apps.tenant.accounting.periods import inventory_gap
            stock, ledger, gap = inventory_gap()
            context['ledger_check'] = {'batches': stock, 'ledger': ledger, 'gap': gap}

        # Decorate ONLY the products on the current paginated page (lazy evaluation):
        page_products = context.get('products') or context.get('page_obj') or []
        for product in page_products:
            product.total_value = product.total_val
            product.avg_cost = round(product.total_val / product.current_stock, 4) if product.current_stock else 0

        return context


class WarehouseStockReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_inventory_reports'
    template_name = 'reports/inventory_warehouse_stock.html'
    context_object_name = 'stock_data'
    paginate_by = 50
    csv_filename = "warehouse_stock_report.csv"

    def get_csv_headers(self):
        return ['الباركود', 'اسم الصنف', 'المستودع', 'الكمية المتاحة', 'القيمة']

    def get_csv_row(self, obj):
        return [
            obj['product__barcode'] or '-',
            obj['product__name'],
            obj['warehouse__name'],
            obj['total_qty'],
            obj['total_value']
        ]

    def get_queryset(self):
        from django.db.models import Sum, F, DecimalField, ExpressionWrapper
        qs = InventoryBatch.objects.filter(quantity_remaining__gt=0)
        qs = filter_by_branch(qs, self.request, 'warehouse__branch')
        
        search_query = self.request.GET.get('search_query')
        if search_query:
            qs = qs.filter(Q(product__name__icontains=search_query) | Q(product__barcode__icontains=search_query))
            
        warehouse_id = self.request.GET.get('warehouse')
        if warehouse_id and str(warehouse_id).isdigit():
            # Branch scope above still applies: a pinned user cannot escape it.
            qs = qs.filter(warehouse_id=warehouse_id)
            
        qs = qs.values(
            'product__id', 'product__name', 'product__barcode', 'warehouse__name'
        ).annotate(
            total_qty=Sum('quantity_remaining'),
            total_value=Sum(ExpressionWrapper(F('quantity_remaining') * F('unit_cost'), output_field=DecimalField()))
        ).order_by('product__name', 'warehouse__name')
        
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'أرصدة الأصناف في المستودعات'
        context['search_query'] = self.request.GET.get('search_query', '')
        
        from apps.tenant.inventory.models import Warehouse
        context['warehouses'] = filter_by_branch(Warehouse.objects.filter(is_active=True), self.request)
        context['selected_warehouse'] = self.request.GET.get('warehouse', '')
        
        return context


class ItemMovementReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_inventory_reports'
    template_name = 'reports/inventory_movement.html'
    context_object_name = 'movements'
    paginate_by = 50
    csv_filename = "item_movement_report.csv"

    def get_csv_headers(self):
        return ['التاريخ', 'اسم الصنف', 'المستودع', 'نوع الحركة', 'الكمية', 'سعر الشراء', 'سعر البيع', 'الرصيد بعد الحركة', 'المرجع', 'ملاحظات']

    def get_csv_row(self, obj):
        from django.utils.timezone import localtime
        date_str = localtime(obj.created_at).strftime("%Y-%m-%d %H:%M") if obj.created_at else '-'
        purchase_price = getattr(obj, 'purchase_price', obj.unit_cost or getattr(obj.product, 'last_purchase_price', 0))
        selling_price = getattr(obj, 'selling_price', getattr(obj.product, 'sale_price', 0))
        return [
            date_str,
            obj.product.name,
            obj.warehouse.name,
            obj.get_movement_type_display(),
            obj.quantity,
            purchase_price,
            selling_price,
            getattr(obj, 'running_balance', '-'),
            obj.reference or '-',
            obj.notes or '-'
        ]

    def get_queryset(self):
        from apps.tenant.inventory.models import StockMovement
        from datetime import datetime, timedelta
        
        qs = StockMovement.objects.all().select_related('product', 'warehouse')
        qs = filter_by_branch(qs, self.request, 'warehouse__branch')
        
        # Date filters
        date_from = _date_param(self.request, 'date_from')
        date_to = _date_param(self.request, 'date_to')
        
        if date_from:
            qs = qs.filter(created_at__gte=date_from)
        if date_to:
            try:
                date_to_obj = datetime.strptime(date_to, '%Y-%m-%d') + timedelta(days=1)
                qs = qs.filter(created_at__lt=date_to_obj)
            except ValueError:
                pass
                
        product_id = self.request.GET.get('product_id')
        if product_id and str(product_id).isdigit():
            qs = qs.filter(product_id=product_id)
            
        movement_type = self.request.GET.get('movement_type')
        if movement_type:
            qs = qs.filter(movement_type=movement_type)
            
        warehouse_id = self.request.GET.get('warehouse_id')
        if warehouse_id and str(warehouse_id).isdigit():
            qs = qs.filter(warehouse_id=warehouse_id)
            
        return qs.order_by('-created_at', '-id')

    def get_context_data(self, **kwargs):
        from apps.tenant.inventory.models import StockMovement, Product, Warehouse
        from django.db.models import Sum, Q
        from decimal import Decimal
        
        context = super().get_context_data(**kwargs)
        context['title'] = 'حركة الأصناف (كارت الصنف)'
        
        product_id = self.request.GET.get('product_id')
        warehouse_id = self.request.GET.get('warehouse_id')
        date_from = _date_param(self.request, 'date_from')
        context['date_from'] = date_from or ''
        context['date_to'] = self.request.GET.get('date_to', '')
        context['selected_product'] = product_id or ''
        context['selected_warehouse'] = warehouse_id or ''
        context['selected_type'] = self.request.GET.get('movement_type', '')
        
        if product_id and str(product_id).isdigit():
            context['products'] = Product.objects.filter(id=product_id).only('id', 'name', 'barcode')
        else:
            context['products'] = Product.objects.filter(is_active=True).only('id', 'name', 'barcode').order_by('name')[:30]
        context['warehouses'] = filter_by_branch(Warehouse.objects.all(), self.request)
        context['movement_types'] = StockMovement.MOVEMENT_TYPES
        
        opening_balance = Decimal('0')
        closing_balance = Decimal('0')

        object_list = context.get('object_list') or []
        if object_list:
            from apps.tenant.invoicing.models import InvoiceLine
            references = [obj.reference for obj in object_list if obj.reference]
            inv_lines = filter_by_branch(InvoiceLine.objects.filter(is_bonus=False, 
                invoice__invoice_number__in=references
            ), self.request, 'invoice__branch').select_related('invoice') if references else []
            
            inv_line_map = {}
            for il in inv_lines:
                inv_line_map[(il.invoice.invoice_number, il.product_id)] = il

            for obj in object_list:
                il = inv_line_map.get((obj.reference, obj.product_id))
                
                # Purchase Price (سعر الشراء / التكلفة)
                if obj.unit_cost and obj.unit_cost > Decimal('0'):
                    obj.purchase_price = obj.unit_cost
                elif il and il.invoice.invoice_type in ['PURCHASE', 'RETURN_PURCHASE']:
                    obj.purchase_price = il.unit_price
                else:
                    obj.purchase_price = getattr(obj.product, 'last_purchase_price', Decimal('0')) or Decimal('0')

                # Selling Price (سعر البيع)
                if il and il.invoice.invoice_type in ['SALE', 'RETURN_SALE']:
                    obj.selling_price = il.unit_price
                else:
                    obj.selling_price = getattr(obj.product, 'sale_price', Decimal('0')) or Decimal('0')
        
        if product_id:
            try:
                product_id = int(product_id)
            except (TypeError, ValueError):
                product_id = 0
            prev_qs = StockMovement.objects.filter(product_id=product_id)
            prev_qs = filter_by_branch(prev_qs, self.request, 'warehouse__branch')
            if warehouse_id and str(warehouse_id).isdigit():
                prev_qs = prev_qs.filter(warehouse_id=warehouse_id)
            if date_from:
                prev_qs = prev_qs.filter(created_at__lt=date_from)
            else:
                prev_qs = prev_qs.none()
                
            in_types = ['IN', 'TRANSFER_IN', 'ADJUSTMENT_IN', 'OPENING_BALANCE', 'OPENING_ADJ_IN', 'RETURN_IN',
                        'CANCEL_IN']
            out_types = ['OUT', 'TRANSFER_OUT', 'ADJUSTMENT_OUT', 'OPENING_ADJ_OUT', 'RETURN_OUT', 'CANCEL_OUT']
            
            def in_out(qs):
                """(quantity in, quantity out) of a movement queryset in ONE query."""
                agg = qs.order_by().aggregate(i=Sum('quantity', filter=Q(movement_type__in=in_types)),
                                              o=Sum('quantity', filter=Q(movement_type__in=out_types)))
                return agg['i'] or Decimal('0'), agg['o'] or Decimal('0')

            in_qty, out_qty = in_out(prev_qs)
            opening_balance = in_qty - out_qty
            
            current_balance = opening_balance
            
            if object_list:
                first_item = object_list[0]
                qs_before = self.get_queryset().filter(
                    Q(created_at__lt=first_item.created_at) | 
                    Q(created_at=first_item.created_at, id__lt=first_item.id)
                )
                in_before, out_before = in_out(qs_before)
                
                current_balance = opening_balance + in_before - out_before
                
                for obj in object_list:
                    if obj.movement_type in in_types:
                        current_balance += obj.quantity
                    else:
                        current_balance -= obj.quantity
                    obj.running_balance = current_balance
            
            all_in, all_out = in_out(self.get_queryset())
            closing_balance = opening_balance + all_in - all_out
            
            context['show_balances'] = True
            context['opening_balance'] = opening_balance
            context['closing_balance'] = closing_balance
        else:
            context['show_balances'] = False
            
        return context


class SlowMovingReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_inventory_reports'
    template_name = 'reports/inventory_slow_moving.html'
    context_object_name = 'products'
    paginate_by = 50
    csv_filename = "slow_moving_report.csv"

    def get_csv_headers(self):
        return ['الباركود', 'اسم الصنف', 'الرصيد الحالي', 'تاريخ آخر بيع', 'أيام الركود']

    def get_csv_row(self, obj):
        from django.utils import timezone
        if obj.last_sale:
            days = (timezone.localdate() - obj.last_sale.date()).days
            last_sale_str = obj.last_sale.strftime('%Y-%m-%d')
        else:
            days = 'لم يُباع أبداً'
            last_sale_str = '-'
            
        return [
            obj.barcode or '-',
            obj.name,
            obj.current_stock,
            last_sale_str,
            days
        ]

    def get_queryset(self):
        from apps.tenant.inventory.models import Product, InventoryBatch, StockMovement
        from django.db.models import OuterRef, Subquery, Value, DecimalField, Max, Q, F
        from django.db.models.functions import Coalesce
        from django.utils import timezone
        import datetime

        try:
            days_inactive = int(self.request.GET.get('days', 30))
        except (TypeError, ValueError):
            days_inactive = 30
        days_inactive = max(0, min(days_inactive, 3650))
        threshold_date = timezone.localdate() - datetime.timedelta(days=days_inactive)

        # Current stock subquery
        stock_subquery = filter_by_branch(InventoryBatch.objects.filter(
            product_id=OuterRef('pk')
        ), self.request, 'warehouse__branch').values('product_id').annotate(
            total=Sum('quantity_remaining')
        ).values('total')

        # Last sale subquery
        last_sale_subquery = filter_by_branch(StockMovement.objects.filter(
            product_id=OuterRef('pk'),
            movement_type='OUT'  # OUT is typically a sale
        ), self.request, 'warehouse__branch').values('product_id').annotate(
            latest=Max('created_at')
        ).values('latest')

        qs = Product.objects.filter(is_active=True).annotate(
            current_stock=Coalesce(Subquery(stock_subquery), Value(0), output_field=DecimalField()),
            last_sale=Subquery(last_sale_subquery)
        ).filter(current_stock__gt=0)
        
        # Filter by inactivity
        qs = qs.filter(Q(last_sale__date__lte=threshold_date) | Q(last_sale__isnull=True))

        search_query = self.request.GET.get('search_query')
        if search_query:
            qs = qs.filter(Q(name__icontains=search_query) | Q(barcode__icontains=search_query))
        
        # Order by days inactive (oldest or null first)
        return qs.order_by(F('last_sale').asc(nulls_first=True))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'تقرير الأصناف الراكدة'
        context['search_query'] = self.request.GET.get('search_query', '')
        context['days'] = self.request.GET.get('days', '30')
        
        from django.utils import timezone
        today = timezone.localdate()
        for p in context['products']:
            if p.last_sale:
                p.days_inactive = (today - p.last_sale.date()).days
            else:
                p.days_inactive = 'لم يُباع أبداً'
                
        return context
