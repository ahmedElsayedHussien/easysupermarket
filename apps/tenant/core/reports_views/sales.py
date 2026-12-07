from decimal import Decimal

from django.shortcuts import redirect
from django.views.generic import View, ListView
from django.db.models import Sum, Count, F, Q
from django.db.models.functions import TruncDay, TruncMonth
from apps.tenant.core.mixins import CustomPermissionRequiredMixin
from apps.tenant.invoicing.models import Invoice, InvoiceLine
from apps.tenant.partners.models import Partner
from apps.tenant.core.access import filter_by_branch
from apps.tenant.core.usernames import display_username

from ._common import BranchRestrictedDenyMixin, CsvExportMixin, _date_param, base_price, base_qty, base_unit_name


# ---------------------------------------------------------
# Product Sales Report (مبيعات الأصناف)
# ---------------------------------------------------------
class ProductSalesReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/sales_by_product.html'
    context_object_name = 'products_data'
    paginate_by = 20
    csv_filename = "product_sales_report.csv"

    def get_csv_headers(self):
        return ['الباركود', 'اسم الصنف', 'الكمية المباعة (بيع)', 'الكمية المسترجعة (مرتجع)', 'صافي الكمية المباعة', 'إجمالي الإيرادات']

    def get_csv_row(self, obj):
        return [
            obj['product__barcode'],
            obj['product__name'],
            obj['sold_qty'],
            obj['returned_qty'],
            obj['net_qty'],
            obj['net_total']
        ]

    def get_queryset(self):
        # Base query: Posted Sales Invoices and Returns
        qs = InvoiceLine.objects.filter(is_bonus=False, 
            invoice__invoice_type__in=[Invoice.SALE, Invoice.RETURN_SALE],
            invoice__status=Invoice.POSTED
        )
        qs = filter_by_branch(qs, self.request, 'invoice__branch')
        
        # Apply Filters
        start_date = _date_param(self.request, 'start_date')
        end_date = _date_param(self.request, 'end_date')
        search_query = self.request.GET.get('search_query')
        
        if start_date:
            qs = qs.filter(invoice__date__gte=start_date)
        if end_date:
            qs = qs.filter(invoice__date__lte=end_date)
            
        if search_query:
            qs = qs.filter(
                Q(product__name__icontains=search_query) |
                Q(product__barcode__icontains=search_query)
            )
            
        from django.db.models import Sum, F, Case, When, DecimalField
            
        # Aggregate by product
        aggregated = qs.values(
            'product__id', 
            'product__name', 
            'product__barcode',
            'product__unit',
        ).annotate(
            unit_name=base_unit_name(),
            # quantities in the product's base unit (a carton of 12 is 12)
            sold_qty=Sum(Case(When(invoice__invoice_type=Invoice.SALE, then=base_qty()), default=0, output_field=DecimalField())),
            returned_qty=Sum(Case(When(invoice__invoice_type=Invoice.RETURN_SALE, then=base_qty()), default=0, output_field=DecimalField())),
            gross_revenue=Sum(Case(When(invoice__invoice_type=Invoice.SALE, then='subtotal'), default=0, output_field=DecimalField())),
            returned_revenue=Sum(Case(When(invoice__invoice_type=Invoice.RETURN_SALE, then='subtotal'), default=0, output_field=DecimalField())),
            gross_cogs=Sum(Case(When(invoice__invoice_type=Invoice.SALE, then='cogs_amount'), default=0, output_field=DecimalField())),
            returned_cogs=Sum(Case(When(invoice__invoice_type=Invoice.RETURN_SALE, then='cogs_amount'), default=0, output_field=DecimalField())),
        ).annotate(
            net_qty=F('sold_qty') - F('returned_qty'),
            net_total=F('gross_revenue') - F('returned_revenue'),
            total_cogs=F('gross_cogs') - F('returned_cogs')
        ).annotate(
            total_qty=F('net_qty'),
            total_revenue=F('net_total')
        ).annotate(
            total_profit=F('total_revenue') - F('total_cogs')
        ).order_by('-total_revenue')
        
        return aggregated
        
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'تقرير مبيعات الأصناف (صافي المبيعات)'
        context['start_date'] = self.request.GET.get('start_date', '')
        context['end_date'] = self.request.GET.get('end_date', '')
        context['search_query'] = self.request.GET.get('search_query', '')
        
        # Top 10 for chart
        top_10 = list(self.get_queryset()[:10])
        context['chart_labels'] = [item['product__name'] for item in top_10]
        context['chart_data_qty'] = [float(item['total_qty'] or 0) for item in top_10]
        context['chart_data_revenue'] = [float(item['total_revenue'] or 0) for item in top_10]
        
        from django.db.models import Sum
        # Grand totals
        grand_totals = self.get_queryset().aggregate(
            gt_qty=Sum('total_qty'),
            gt_rev=Sum('total_revenue'),
            gt_profit=Sum('total_profit')
        )
        context['grand_totals'] = grand_totals
        
        return context


# ---------------------------------------------------------
# Period Sales Report (مبيعات فترة)
# ---------------------------------------------------------
class PeriodSalesReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/sales_by_period.html'
    context_object_name = 'periods_data'
    paginate_by = 31
    csv_filename = "period_sales_report.csv"

    def get_csv_headers(self):
        return ['الفترة', 'عدد الفواتير', 'الإيرادات (قبل الضريبة)', 'إجمالي الخصومات', 'تكلفة البضاعة المباعة', 'الربح التقريبي']

    def get_csv_row(self, obj):
        period = obj.get('period')
        period_str = period.strftime('%Y-%m-%d') if hasattr(period, 'strftime') else str(period or '')
        return [
            period_str,
            obj.get('invoice_count', 0),
            obj.get('total_revenue', 0),
            obj.get('total_discount', 0),
            obj.get('total_cogs', 0),
            obj.get('total_profit', 0)
        ]

    def get_queryset(self):
        qs = InvoiceLine.objects.filter(is_bonus=False, 
            invoice__invoice_type__in=[Invoice.SALE, Invoice.RETURN_SALE],
            invoice__status=Invoice.POSTED
        )
        qs = filter_by_branch(qs, self.request, 'invoice__branch')
        
        # Apply Filters
        start_date = _date_param(self.request, 'start_date')
        end_date = _date_param(self.request, 'end_date')
        group_by = self.request.GET.get('group_by', 'day') # day or month
        search_query = self.request.GET.get('search_query')
        
        if start_date:
            qs = qs.filter(invoice__date__gte=start_date)
        if end_date:
            qs = qs.filter(invoice__date__lte=end_date)
            
        if search_query:
            qs = qs.filter(
                Q(invoice__invoice_number__icontains=search_query) |
                Q(invoice__partner__name__icontains=search_query)
            )
            
        # Determine grouping
        if group_by == 'month':
            trunc_func = TruncMonth('invoice__date')
        else:
            trunc_func = TruncDay('invoice__date')
            
        from django.db.models import Sum, Case, When, DecimalField, F, ExpressionWrapper
        # Aggregate
        # Note: Querying InvoiceLine directly avoids duplicate sums from JOINs!
        aggregated = qs.annotate(
            period=trunc_func
        ).values('period').annotate(
            invoice_count=Count('invoice_id', distinct=True),
            gross_revenue=Sum(Case(When(invoice__invoice_type=Invoice.SALE, then='subtotal'), default=0, output_field=DecimalField())),
            returned_revenue=Sum(Case(When(invoice__invoice_type=Invoice.RETURN_SALE, then='subtotal'), default=0, output_field=DecimalField())),
            gross_cogs=Sum(Case(When(invoice__invoice_type=Invoice.SALE, then='cogs_amount'), default=0, output_field=DecimalField())),
            returned_cogs=Sum(Case(When(invoice__invoice_type=Invoice.RETURN_SALE, then='cogs_amount'), default=0, output_field=DecimalField())),
            total_tax=Sum(Case(When(invoice__invoice_type=Invoice.SALE, then='tax_amount'), When(invoice__invoice_type=Invoice.RETURN_SALE, then=-F('tax_amount')), default=0, output_field=DecimalField())),
            total_discount=Sum(Case(When(invoice__invoice_type=Invoice.SALE, then='discount_amount'), When(invoice__invoice_type=Invoice.RETURN_SALE, then=-F('discount_amount')), default=0, output_field=DecimalField())),
        ).annotate(
            total_revenue=F('gross_revenue') - F('returned_revenue'),
            total_cogs=F('gross_cogs') - F('returned_cogs')
        ).annotate(
            total_profit=ExpressionWrapper(F('total_revenue') - F('total_cogs'), output_field=DecimalField())
        ).order_by('-period')
        
        return aggregated
        
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'تقرير مبيعات الفترات الزمنية'
        context['start_date'] = self.request.GET.get('start_date', '')
        context['end_date'] = self.request.GET.get('end_date', '')
        context['group_by'] = self.request.GET.get('group_by', 'day')
        context['search_query'] = self.request.GET.get('search_query', '')
        
        # Prepare chart data (needs to be ascending for time series)
        chart_qs = list(self.get_queryset().order_by('period'))
        
        # Format dates based on grouping
        if context['group_by'] == 'month':
            context['chart_labels'] = [item['period'].strftime('%Y-%m') if item['period'] else 'N/A' for item in chart_qs]
        else:
            context['chart_labels'] = [item['period'].strftime('%Y-%m-%d') if item['period'] else 'N/A' for item in chart_qs]
            
        context['chart_data_revenue'] = [float(item['total_revenue'] or 0) for item in chart_qs]
        context['chart_data_profit'] = [float(item['total_profit'] or 0) for item in chart_qs]
        
        # Grand totals
        grand_totals = self.get_queryset().aggregate(
            gt_count=Sum('invoice_count'),
            gt_rev=Sum('total_revenue'),
            gt_profit=Sum('total_profit')
        )
        context['grand_totals'] = grand_totals
        
        return context


# ---------------------------------------------------------
# Detailed Sales Report (مبيعات تفصيلي)
# ---------------------------------------------------------
class DetailedSalesReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/sales_detailed.html'
    context_object_name = 'invoice_lines'
    paginate_by = 50
    csv_filename = "detailed_sales_report.csv"

    def get_csv_headers(self):
        return ['التاريخ', 'رقم الفاتورة', 'نوع الحركة', 'العميل', 'الصنف', 'بيان/ملاحظات الفاتورة', 'الكمية (بالوحدة الأساسية)', 'الوحدة', 'السعر للوحدة الأساسية', 'الإجمالي']

    def get_csv_row(self, obj):
        return [
            obj.invoice.date.strftime('%Y-%m-%d') if hasattr(obj.invoice, 'date') and obj.invoice.date else '',
            obj.invoice.invoice_number,
            'مبيعات' if obj.invoice.invoice_type == Invoice.SALE else 'مرتجع',
            obj.invoice.partner.name if obj.invoice.partner else 'عميل نقدي/طياري',
            obj.product.name if obj.product else '',
            obj.invoice.notes or '-',
            obj.qty_base,
            obj.unit_name,
            round(obj.base_unit_price, 4),
            obj.total_amount
        ]

    def get_queryset(self):
        qs = InvoiceLine.objects.filter(is_bonus=False, 
            invoice__invoice_type__in=[Invoice.SALE, Invoice.RETURN_SALE],
            invoice__status=Invoice.POSTED
        ).select_related('invoice', 'invoice__partner', 'product')
        qs = filter_by_branch(qs, self.request, 'invoice__branch')
        
        start_date = _date_param(self.request, 'start_date')
        end_date = _date_param(self.request, 'end_date')
        search_query = self.request.GET.get('search_query')
        
        if start_date:
            qs = qs.filter(invoice__date__gte=start_date)
        if end_date:
            qs = qs.filter(invoice__date__lte=end_date)
            
        if search_query:
            qs = qs.filter(
                Q(invoice__partner__name__icontains=search_query) |
                Q(invoice__invoice_number__icontains=search_query) |
                Q(product__name__icontains=search_query)
            )
            
        qs = qs.annotate(
            calculated_total=F('subtotal') + F('tax_amount') - F('wht_amount'),
            qty_base=base_qty(), base_unit_price=base_price(), unit_name=base_unit_name(),
        )
            
        return qs.order_by('-invoice__date', '-invoice__created_at', '-id')
        
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'تقرير المبيعات التفصيلي (حركة الأصناف)'
        context['start_date'] = self.request.GET.get('start_date', '')
        context['end_date'] = self.request.GET.get('end_date', '')
        context['search_query'] = self.request.GET.get('search_query', '')
        
        # Calculate grand totals over the entire filtered queryset
        from django.db.models import Case, When, DecimalField
        qs = self.get_queryset()
        
        # For returns, we might want to subtract from totals, but usually detailed reports 
        # just show the raw line amounts, and we subtract Returns if needed.
        # Here we'll sum them. If RETURN_SALE amounts are positive in DB, we should negate them for totals.
        grand_totals = qs.aggregate(
            total_sales=Sum(
                Case(
                    When(invoice__invoice_type=Invoice.SALE, then=F('subtotal') + F('tax_amount') - F('wht_amount')),
                    When(invoice__invoice_type=Invoice.RETURN_SALE, then=(F('subtotal') + F('tax_amount') - F('wht_amount')) * -1),
                    default=0,
                    output_field=DecimalField()
                )
            ),
            total_tax=Sum(
                Case(
                    When(invoice__invoice_type=Invoice.SALE, then=F('tax_amount')),
                    When(invoice__invoice_type=Invoice.RETURN_SALE, then=F('tax_amount') * -1),
                    default=0,
                    output_field=DecimalField()
                )
            ),
            total_qty=Sum(
                Case(
                    When(invoice__invoice_type=Invoice.SALE, then=base_qty()),
                    When(invoice__invoice_type=Invoice.RETURN_SALE, then=base_qty() * -1),
                    default=0,
                    output_field=DecimalField()
                )
            )
        )
        context['grand_totals'] = grand_totals
        
        return context


class CustomerBalancesReportView(CustomPermissionRequiredMixin, View):
    """
    إعادة توجيه كشف حساب العميل إلى تقرير الشركاء الموحد الشامل
    """
    permission_required = 'core.view_sales_reports'

    def get(self, request, *args, **kwargs):
        partner_id = request.GET.get('partner_id')
        if partner_id:
            return redirect('partners:partner_ledger', pk=partner_id)
        from django.urls import reverse
        return redirect(reverse('core:report_partners') + '?partner_type=CUSTOMER')


class ItemProfitabilityReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/item_profitability.html'
    context_object_name = 'products_data'
    paginate_by = 20
    csv_filename = "item_profitability_report.csv"

    def get_csv_headers(self):
        return ['الباركود', 'اسم الصنف', 'النوع', 'إجمالي الكمية المباعة', 'إجمالي الإيرادات', 'إجمالي التكلفة', 'صافي الربح', 'نسبة الهامش %']

    def get_csv_row(self, obj):
        rev = float(obj.get('total_revenue') or 0)
        prof = float(obj.get('total_profit') or 0)
        margin = round((prof / rev * 100), 1) if rev > 0 else 0
        p_type = 'خدمة' if obj.get('product__product_type') == 'SERVICE' else 'منتج'
        return [
            obj.get('product__barcode') or '',
            obj.get('product__name') or '',
            p_type,
            obj.get('total_qty') or 0,
            obj.get('total_revenue') or 0,
            obj.get('total_cogs') or 0,
            obj.get('total_profit') or 0,
            f"{margin}%"
        ]

    def get_queryset(self):
        qs = InvoiceLine.objects.filter(is_bonus=False, 
            invoice__invoice_type__in=[Invoice.SALE, Invoice.RETURN_SALE],
            invoice__status=Invoice.POSTED
        )
        qs = filter_by_branch(qs, self.request, 'invoice__branch')
        start_date = _date_param(self.request, 'start_date')
        end_date = _date_param(self.request, 'end_date')
        search_query = self.request.GET.get('search_query')
        if start_date: qs = qs.filter(invoice__date__gte=start_date)
        if end_date: qs = qs.filter(invoice__date__lte=end_date)
        if search_query:
            qs = qs.filter(
                Q(product__name__icontains=search_query) |
                Q(product__barcode__icontains=search_query)
            )

        from django.db.models import Sum, Case, When, DecimalField, F, ExpressionWrapper
        aggregated = qs.values(
            'product__id',
            'product__name',
            'product__barcode',
            'product__product_type',
            'product__unit',
        ).annotate(
            unit_name=base_unit_name(),
            # quantities in the product's base unit (a carton of 12 is 12)
            sold_qty=Sum(Case(When(invoice__invoice_type=Invoice.SALE, then=base_qty()), default=0, output_field=DecimalField())),
            returned_qty=Sum(Case(When(invoice__invoice_type=Invoice.RETURN_SALE, then=base_qty()), default=0, output_field=DecimalField())),
            gross_revenue=Sum(Case(When(invoice__invoice_type=Invoice.SALE, then='subtotal'), default=0, output_field=DecimalField())),
            returned_revenue=Sum(Case(When(invoice__invoice_type=Invoice.RETURN_SALE, then='subtotal'), default=0, output_field=DecimalField())),
            gross_cogs=Sum(Case(When(invoice__invoice_type=Invoice.SALE, then='cogs_amount'), default=0, output_field=DecimalField())),
            returned_cogs=Sum(Case(When(invoice__invoice_type=Invoice.RETURN_SALE, then='cogs_amount'), default=0, output_field=DecimalField())),
        ).annotate(
            total_qty=F('sold_qty') - F('returned_qty'),
            total_revenue=F('gross_revenue') - F('returned_revenue'),
            total_cogs=F('gross_cogs') - F('returned_cogs')
        ).annotate(
            total_profit=ExpressionWrapper(F('total_revenue') - F('total_cogs'), output_field=DecimalField())
        ).order_by('-total_profit')

        return aggregated

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['start_date'] = self.request.GET.get('start_date', '')
        context['end_date'] = self.request.GET.get('end_date', '')
        context['search_query'] = self.request.GET.get('search_query', '')
        
        from decimal import Decimal
        for item in context['products_data']:
            rev = item.get('total_revenue') or Decimal('0')
            prof = item.get('total_profit') or Decimal('0')
            item['profit_margin'] = (prof / rev * 100) if rev > 0 else Decimal('0')
            
        # Grand totals via database aggregation
        from django.db.models import Value, DecimalField
        from django.db.models.functions import Coalesce
        qs = self.get_queryset()
        totals = qs.aggregate(
            gt_profit=Coalesce(Sum('total_profit'), Value(0), output_field=DecimalField()),
            gt_revenue=Coalesce(Sum('total_revenue'), Value(0), output_field=DecimalField())
        )
        gt_profit = totals['gt_profit'] or Decimal('0')
        gt_revenue = totals['gt_revenue'] or Decimal('0')
        context['grand_totals'] = {
            'gt_profit': gt_profit,
            'gt_margin': (gt_profit / gt_revenue * 100) if gt_revenue > 0 else 0,
        }
        return context


class UserSalesReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    """مبيعات المستخدمين: grouped by the cashier who wrote the invoice, or (group_by=rep) by the invoice's sales
    rep — invoices without a rep together under «بدون مندوب»."""
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/sales_by_user.html'
    context_object_name = 'users_data'
    paginate_by = 20
    csv_filename = "sales_by_user_report.csv"
    GROUPS = {'cashier': 'cashier', 'rep': 'sales_rep__employee__user'}
    NO_REP = 'بدون مندوب'

    def group_by(self):
        value = self.request.GET.get('group_by')
        return value if value in self.GROUPS else 'cashier'

    def get_csv_headers(self):
        who = 'المندوب' if self.group_by() == 'rep' else 'اسم المستخدم / الكاشير'
        return [who, 'يوزر نيم', 'عدد فواتير البيع', 'قيمة المبيعات', 'عدد المرتجعات', 'قيمة المرتجعات', 'صافي الضريبة', 'صافي المبيعات (الدخل)']

    def get_csv_row(self, obj):
        return [
            obj['name'],
            obj['username'],
            obj['sales_count'],
            obj['total_sales'],
            obj['returns_count'],
            obj['total_returns'],
            obj['net_tax'],
            obj['net_sales']
        ]

    def get_queryset(self):
        from decimal import Decimal
        qs = Invoice.objects.filter(
            invoice_type__in=[Invoice.SALE, Invoice.RETURN_SALE],
            status=Invoice.POSTED
        )
        qs = filter_by_branch(qs, self.request)
        start_date = _date_param(self.request, 'start_date')
        end_date = _date_param(self.request, 'end_date')
        search_query = self.request.GET.get('search_query')
        if start_date:
            qs = qs.filter(date__gte=start_date)
        if end_date:
            qs = qs.filter(date__lte=end_date)

        who = self.GROUPS[self.group_by()]
        if search_query:
            qs = qs.filter(
                Q(**{f'{who}__first_name__icontains': search_query}) |
                Q(**{f'{who}__last_name__icontains': search_query}) |
                Q(**{f'{who}__username__icontains': search_query})
            )
        aggregated = qs.values(f'{who}__id', f'{who}__username', f'{who}__first_name', f'{who}__last_name').annotate(
            sales_count=Count('id', filter=Q(invoice_type=Invoice.SALE)),
            returns_count=Count('id', filter=Q(invoice_type=Invoice.RETURN_SALE)),
            total_sales=Sum('total_amount', filter=Q(invoice_type=Invoice.SALE)),
            total_returns=Sum('total_amount', filter=Q(invoice_type=Invoice.RETURN_SALE)),
            total_tax_sales=Sum('tax_amount', filter=Q(invoice_type=Invoice.SALE)),
            total_tax_returns=Sum('tax_amount', filter=Q(invoice_type=Invoice.RETURN_SALE))
        ).order_by()

        zero = Decimal('0')
        rows = []
        for r in aggregated:
            username = r[f'{who}__username']
            if r[f'{who}__id'] is None:
                name = self.NO_REP if who != 'cashier' else '-'
            else:
                name = f"{r[f'{who}__first_name'] or ''} {r[f'{who}__last_name'] or ''}".strip() \
                    or display_username(username)
            ts, tr = r['total_sales'] or zero, r['total_returns'] or zero
            rows.append({
                'user_id': r[f'{who}__id'], 'name': name, 'username': display_username(username) if username else '',
                'sales_count': r['sales_count'], 'returns_count': r['returns_count'],
                'total_sales': ts, 'total_returns': tr, 'net_sales': ts - tr,
                'net_tax': (r['total_tax_sales'] or zero) - (r['total_tax_returns'] or zero),
            })
        return sorted(rows, key=lambda x: x['total_sales'], reverse=True)

    def get_context_data(self, **kwargs):
        from decimal import Decimal
        context = super().get_context_data(**kwargs)
        context['start_date'] = self.request.GET.get('start_date', '')
        context['end_date'] = self.request.GET.get('end_date', '')
        context['search_query'] = self.request.GET.get('search_query', '')
        context['group_by'] = self.group_by()
        rows = self.object_list                 # every group in the filter, not the page only
        gt_sales = sum((r['total_sales'] for r in rows), Decimal('0'))
        gt_returns = sum((r['total_returns'] for r in rows), Decimal('0'))
        context['grand_totals'] = {'gt_sales': gt_sales, 'gt_returns': gt_returns, 'gt_net': gt_sales - gt_returns}
        return context


class CustomerDebtsReportView(BranchRestrictedDenyMixin, CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/customer_debts.html'
    context_object_name = 'customers'
    paginate_by = 50
    csv_filename = "customer_debts_report.csv"

    def get_csv_headers(self):
        return ['اسم العميل', 'رقم الهاتف', 'الرقم الضريبي', 'الرصيد المستحق (ديون)']

    def get_csv_row(self, obj):
        return [
            obj.name,
            obj.phone,
            getattr(obj, 'tax_id', '') or getattr(obj, 'tax_number', ''),
            obj.customer_balance
        ]

    def get_queryset(self):
        qs = Partner.objects.filter(partner_type__in=[Partner.CUSTOMER, Partner.BOTH])
        search_query = self.request.GET.get('search_query')
        
        if search_query:
            qs = qs.filter(
                Q(name__icontains=search_query) |
                Q(phone__icontains=search_query)
            )
        return qs.order_by('name')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['search_query'] = self.request.GET.get('search_query', '')
        
        # Batch compute balances for the paginated subset to avoid N+1 queries:
        from apps.tenant.partners.services import batch_get_partners_balances
        page_customers = list(context['customers'])
        batch_get_partners_balances(partner_qs=page_customers)
        # the total of EVERY customer in the filter (not the page only): the same balances, in one grouped query
        balances = batch_get_partners_balances(partner_qs=self.object_list)
        context['total_debt'] = sum((b['final_balance'] for b in balances.values() if b['final_balance'] > 0),
                                    Decimal('0'))
        
        return context


class SalesReturnsReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/sales_returns.html'
    context_object_name = 'returns'
    paginate_by = 50
    csv_filename = "sales_returns_report.csv"

    def get_csv_headers(self):
        return ['تاريخ المرتجع', 'رقم المرتجع', 'العميل', 'الكاشير', 'قيمة المرتجع', 'السبب / الملاحظات']

    def get_csv_row(self, obj):
        return [
            obj.date.strftime('%Y-%m-%d %H:%M') if hasattr(obj, 'date') and obj.date else '',
            obj.invoice_number,
            obj.partner.name if obj.partner else 'عميل نقدي/طياري',
            obj.cashier.first_name or display_username(obj.cashier) if obj.cashier else '',
            obj.total_amount,
            obj.notes
        ]

    def get_queryset(self):
        qs = Invoice.objects.filter(
            invoice_type=Invoice.RETURN_SALE,
            status=Invoice.POSTED
        ).select_related('partner', 'cashier').order_by('-date', '-created_at')
        qs = filter_by_branch(qs, self.request)
        
        start_date = _date_param(self.request, 'start_date')
        end_date = _date_param(self.request, 'end_date')
        search_query = self.request.GET.get('search_query')
        
        if start_date:
            qs = qs.filter(date__gte=start_date)
        if end_date:
            qs = qs.filter(date__lte=end_date)
            
        if search_query:
            qs = qs.filter(
                Q(invoice_number__icontains=search_query) |
                Q(partner__name__icontains=search_query) |
                Q(cashier__first_name__icontains=search_query) |
                Q(cashier__username__icontains=search_query) |
                Q(notes__icontains=search_query)
            )
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['start_date'] = self.request.GET.get('start_date', '')
        context['end_date'] = self.request.GET.get('end_date', '')
        context['search_query'] = self.request.GET.get('search_query', '')
        
        # Calculate totals for the filtered queryset
        qs = self.get_queryset()
        totals = qs.aggregate(
            total_amount=Sum('total_amount'),
            total_tax=Sum('tax_amount'),
        )
        context['grand_totals'] = {
            'total_amount': totals['total_amount'] or 0,
            'total_tax': totals['total_tax'] or 0,
            'count': qs.count()
        }
        
        return context
