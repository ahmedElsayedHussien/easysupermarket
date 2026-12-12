"""تقارير المشتريات والموردين والشركاء."""
from django.shortcuts import redirect
from django.views.generic import View, ListView
from django.db.models import Sum, Count, F, Q
from django.db.models.functions import TruncDay, TruncMonth
from decimal import Decimal

from apps.tenant.core.money import money
from apps.tenant.core.mixins import CustomPermissionRequiredMixin
from apps.tenant.invoicing.models import Invoice, InvoiceLine
from apps.tenant.partners.models import Partner
from apps.tenant.core.access import filter_by_branch, get_branch_scope
from apps.tenant.core.usernames import display_username
from django.views.generic import TemplateView

from ._common import BranchRestrictedDenyMixin, CsvExportMixin, _date_param, base_price, base_qty, base_unit_name


# ---------------------------------------------------------
# Product Purchases Report (مشتريات الأصناف)
# ---------------------------------------------------------
class ProductPurchasesReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/purchases_by_product.html'
    context_object_name = 'products_data'
    paginate_by = 20
    csv_filename = "product_purchases_report.csv"

    def get_csv_headers(self):
        return ['الباركود', 'اسم الصنف', 'الكمية المشتراة (شراء)', 'الكمية المسترجعة (مرتجع)', 'صافي الكمية المشتراة', 'إجمالي التكلفة']

    def get_csv_row(self, obj):
        return [
            obj['product__barcode'],
            obj['product__name'],
            obj['purchased_qty'],
            obj['returned_qty'],
            obj['net_qty'],
            obj['net_total']
        ]

    def get_queryset(self):
        # purchases and their returns: one queryset of the lines of both, split by the invoice type (the same period
        # and branch for both — as the product sales report)
        qs = InvoiceLine.objects.filter(
            is_bonus=False, invoice__invoice_type__in=(Invoice.PURCHASE, Invoice.RETURN_PURCHASE),
            invoice__status=Invoice.POSTED)
        qs = filter_by_branch(qs, self.request, 'invoice__branch')
        start_date = _date_param(self.request, 'start_date')
        end_date = _date_param(self.request, 'end_date')
        search_query = self.request.GET.get('search_query')
        if start_date:
            qs = qs.filter(invoice__date__gte=start_date)
        if end_date:
            qs = qs.filter(invoice__date__lte=end_date)
        if search_query:
            qs = qs.filter(Q(product__name__icontains=search_query) | Q(product__barcode__icontains=search_query))
        bought, returned = Q(invoice__invoice_type=Invoice.PURCHASE), Q(invoice__invoice_type=Invoice.RETURN_PURCHASE)
        aggregated = qs.values('product__id', 'product__name', 'product__barcode', 'product__unit').annotate(
            unit_name=base_unit_name(),           # quantities in the product's base unit (a carton of 12 is 12)
            purchased_qty=Sum(base_qty(), filter=bought), purchased_total=Sum('total_amount', filter=bought),
            returned_qty=Sum(base_qty(), filter=returned), returned_total=Sum('total_amount', filter=returned),
        )
        final_data = []
        for item in aggregated:
            p_qty, r_qty = item['purchased_qty'] or 0, item['returned_qty'] or 0
            p_tot, r_tot = item['purchased_total'] or Decimal('0.00'), item['returned_total'] or Decimal('0.00')
            final_data.append({
                'product__barcode': item['product__barcode'],
                'product__name': item['product__name'],
                'unit_name': item['unit_name'],
                'purchased_qty': p_qty,
                'returned_qty': r_qty,
                'net_qty': p_qty - r_qty,
                'net_total': p_tot - r_tot,
                'purchased_total': p_tot,
                'returned_total': r_tot,
            })
        return sorted(final_data, key=lambda x: x['net_total'], reverse=True)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        rows = self.object_list                 # every product in the filter, not the page only
        purchased = sum((r['purchased_total'] for r in rows), Decimal('0'))
        returned = sum((r['returned_total'] for r in rows), Decimal('0'))
        context.update(title='تقرير مشتريات الأصناف', start_date=self.request.GET.get('start_date', ''),
                       end_date=self.request.GET.get('end_date', ''),
                       search_query=self.request.GET.get('search_query', ''),
                       grand_totals={'purchased': purchased, 'returned': returned, 'net': purchased - returned})
        return context


# ---------------------------------------------------------
# Detailed Purchases Report (تقرير المشتريات التفصيلي)
# ---------------------------------------------------------
class DetailedPurchasesReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/purchases_detailed.html'
    context_object_name = 'invoice_lines'
    paginate_by = 50
    csv_filename = "detailed_purchases_report.csv"

    def get_csv_headers(self):
        return ['التاريخ', 'رقم الفاتورة', 'نوع الحركة', 'المورد', 'الصنف', 'الكمية (بالوحدة الأساسية)', 'الوحدة', 'سعر الشراء للوحدة الأساسية', 'الإجمالي']

    def get_csv_row(self, obj):
        return [
            obj.invoice.date.strftime('%Y-%m-%d') if hasattr(obj.invoice, 'date') and obj.invoice.date else '',
            obj.invoice.invoice_number,
            'مشتريات' if obj.invoice.invoice_type == Invoice.PURCHASE else 'مرتجع',
            obj.invoice.partner.name if obj.invoice.partner else 'مورد نقدي',
            obj.product.name if obj.product else '',
            obj.qty_base,
            obj.unit_name,
            round(obj.base_unit_price, 4),
            obj.total_amount
        ]

    def get_queryset(self):
        qs = InvoiceLine.objects.filter(is_bonus=False, 
            invoice__invoice_type__in=[Invoice.PURCHASE, Invoice.RETURN_PURCHASE],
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
                Q(invoice__invoice_number__icontains=search_query) |
                Q(product__name__icontains=search_query) |
                Q(invoice__partner__name__icontains=search_query)
            )
            
        # the quantity and the price in the product's base unit (a carton of 12 at 120 is 12 at 10)
        qs = qs.annotate(qty_base=base_qty(), base_unit_price=base_price(), unit_name=base_unit_name())
        return qs.order_by('-invoice__date', '-invoice__id')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        qs = self.get_queryset()
        from django.db.models import Sum, Q
        from django.db.models.functions import Coalesce

        agg = qs.aggregate(
            total_purchases=Coalesce(Sum('total_amount', filter=Q(invoice__invoice_type=Invoice.PURCHASE)), Decimal('0.00')),
            total_returns=Coalesce(Sum('total_amount', filter=Q(invoice__invoice_type=Invoice.RETURN_PURCHASE)), Decimal('0.00')),
            bought_qty=Coalesce(Sum(base_qty(), filter=Q(invoice__invoice_type=Invoice.PURCHASE)), Decimal('0')),
            returned_qty=Coalesce(Sum(base_qty(), filter=Q(invoice__invoice_type=Invoice.RETURN_PURCHASE)), Decimal('0')),
        )
        grand_totals = {
            'total_qty': agg['bought_qty'] - agg['returned_qty'],
            'total_purchases': agg['total_purchases'],
            'total_returns': agg['total_returns'],
            'net_purchases': agg['total_purchases'] - agg['total_returns'],
        }
        context['grand_totals'] = grand_totals
        
        return context


# ---------------------------------------------------------
# Period Purchases Report (مشتريات فترة)
# ---------------------------------------------------------
class PeriodPurchasesReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/purchases_by_period.html'
    context_object_name = 'periods_data'
    paginate_by = 31
    csv_filename = "period_purchases_report.csv"

    def get_csv_headers(self):
        return ['الفترة', 'إجمالي المشتريات', 'مرتجعات الشراء', 'صافي المشتريات', 'الضريبة']

    def get_csv_row(self, obj):
        return [
            obj['period'].strftime('%Y-%m-%d') if hasattr(obj['period'], 'strftime') else obj['period'],
            obj['total_purchases'],
            obj['total_returns'],
            obj['net_purchases'],
            obj['net_tax']
        ]

    def get_queryset(self):
        qs = InvoiceLine.objects.filter(is_bonus=False, 
            invoice__invoice_type=Invoice.PURCHASE,
            invoice__status=Invoice.POSTED
        )
        qs = filter_by_branch(qs, self.request, 'invoice__branch')
        
        start_date = _date_param(self.request, 'start_date')
        end_date = _date_param(self.request, 'end_date')
        period_type = self.request.GET.get('period_type', 'daily')
        
        if start_date:
            qs = qs.filter(invoice__date__gte=start_date)
        if end_date:
            qs = qs.filter(invoice__date__lte=end_date)
            
        if period_type == 'monthly':
            trunc_func = TruncMonth('invoice__date')
        else:
            trunc_func = TruncDay('invoice__date')
            
        aggregated = qs.annotate(period=trunc_func).values('period').annotate(
            total_purchases=Sum('total_amount'),
            total_tax=Sum('tax_amount')
        ).order_by('-period')
        
        # Calculate Returns for the same periods
        returns_qs = InvoiceLine.objects.filter(is_bonus=False, 
            invoice__invoice_type=Invoice.RETURN_PURCHASE,
            invoice__status=Invoice.POSTED
        )
        returns_qs = filter_by_branch(returns_qs, self.request, 'invoice__branch')
        if start_date:
            returns_qs = returns_qs.filter(invoice__date__gte=start_date)
        if end_date:
            returns_qs = returns_qs.filter(invoice__date__lte=end_date)
            
        returns_agg = returns_qs.annotate(period=trunc_func).values('period').annotate(
            total_returns=Sum('total_amount'),
            total_ret_tax=Sum('tax_amount')
        )
        
        returns_dict = {r['period']: r for r in returns_agg}
        
        final_data = []
        for item in aggregated:
            period = item['period']
            ret = returns_dict.get(period, {})
            
            p_tot = item['total_purchases'] or Decimal('0.00')
            p_tax = item['total_tax'] or Decimal('0.00')
            
            r_tot = ret.get('total_returns', Decimal('0.00'))
            r_tax = ret.get('total_ret_tax', Decimal('0.00'))
            
            final_data.append({
                'period': period,
                'total_purchases': p_tot,
                'total_returns': r_tot,
                'net_purchases': p_tot - r_tot,
                'net_tax': p_tax - r_tax
            })
            
        return final_data


# ---------------------------------------------------------
# Purchase Price Variation Report (تغير أسعار الشراء)
# ---------------------------------------------------------
class PurchasePriceVariationReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/purchase_price_variation.html'
    context_object_name = 'variations'
    paginate_by = 30
    csv_filename = "purchase_price_variation_report.csv"

    def get_csv_headers(self):
        return ['الباركود', 'اسم الصنف', 'أدنى سعر شراء', 'أعلى سعر شراء', 'متوسط السعر', 'آخر سعر', 'نسبة التغير %']

    def get_csv_row(self, obj):
        return [
            obj['product__barcode'],
            obj['product__name'],
            obj['min_price'],
            obj['max_price'],
            obj['avg_price'],
            obj['last_price'],
            obj['variation_percent']
        ]

    def get_queryset(self):
        from django.db.models import Min, Max, Avg, Subquery, OuterRef
        
        qs = InvoiceLine.objects.filter(is_bonus=False, 
            invoice__invoice_type=Invoice.PURCHASE,
            invoice__status=Invoice.POSTED
        )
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
                Q(product__name__icontains=search_query) |
                Q(product__barcode__icontains=search_query)
            )

        # We need the last purchase price per product
        # Subquery to get the unit_price of the most recent purchase line for a product
        last_price_base = filter_by_branch(InvoiceLine.objects.filter(is_bonus=False, 
            product_id=OuterRef('product__id'),
            invoice__invoice_type=Invoice.PURCHASE,
            invoice__status=Invoice.POSTED
        ), self.request, 'invoice__branch')
        # every price per ONE base unit: a carton and a piece compare
        last_price_subquery = (last_price_base.order_by('-invoice__date', '-id').annotate(per_base=base_price())
                               .values('per_base')[:1])

        aggregated = qs.values(
            'product__id', 
            'product__name', 
            'product__barcode',
            'product__unit',
        ).annotate(
            unit_name=base_unit_name(),
            min_price=Min(base_price()),
            max_price=Max(base_price()),
            avg_price=Avg(base_price()),
            last_price=Subquery(last_price_subquery)
        )
        
        final_data = []
        for item in aggregated:
            min_p = item['min_price'] or Decimal('0.00')
            max_p = item['max_price'] or Decimal('0.00')
            avg_p = item['avg_price'] or Decimal('0.00')
            last_p = item['last_price'] or Decimal('0.00')
            
            var_percent = 0
            if min_p > 0:
                var_percent = ((max_p - min_p) / min_p) * 100
                
            final_data.append({
                'product__barcode': item['product__barcode'],
                'product__name': item['product__name'],
                'unit_name': item['unit_name'],
                'min_price': money(min_p),
                'max_price': money(max_p),
                'avg_price': money(avg_p),
                'last_price': money(last_p),
                'variation_percent': money(var_percent),
            })
            
        # Sort by highest variation first
        return sorted(final_data, key=lambda x: x['variation_percent'], reverse=True)


# ---------------------------------------------------------
# Supplier Balances (كشف حساب مورد)
# ---------------------------------------------------------
class SupplierBalancesReportView(CustomPermissionRequiredMixin, View):
    """
    إعادة توجيه كشف حساب المورد إلى تقرير الشركاء الموحد الشامل
    """
    permission_required = 'core.view_sales_reports'

    def get(self, request, *args, **kwargs):
        partner_id = request.GET.get('partner_id')
        if partner_id:
            return redirect('partners:partner_ledger', pk=partner_id)
        from django.urls import reverse
        return redirect(reverse('core:report_partners') + '?partner_type=SUPPLIER')


# ---------------------------------------------------------
# Unified Partners Report (تقرير الشركاء الشامل - عملاء وموردين)
# ---------------------------------------------------------
class PartnersReportView(BranchRestrictedDenyMixin, CustomPermissionRequiredMixin, TemplateView):
    """
    تقرير الشركاء الشامل (عملاء وموردين):
    يعرض جميع الشركاء وأرصدتهم التفصيلية من مبيعات ومشتريات وسندات
    مع إمكانية الفلترة والبحث والدخول لكشف حساب أي شريك بنقرة واحدة.
    """
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/partners_report.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.tenant.partners.services import get_all_partners_summary
        from django.core.paginator import Paginator

        partner_type = self.request.GET.get('partner_type', '')
        balance_status = self.request.GET.get('balance_status', '')
        search_query = self.request.GET.get('search_query', '')
        page_number = self.request.GET.get('page', 1)
        per_page = self.request.GET.get('per_page', 25)

        try:
            per_page = int(per_page)
            if per_page not in [10, 25, 50, 100, 200]:
                per_page = 25
        except (ValueError, TypeError):
            per_page = 25

        summary = get_all_partners_summary(
            partner_type=partner_type if partner_type else None,
            balance_filter=balance_status if balance_status else None,
            search_query=search_query if search_query else None
        )

        paginator = Paginator(summary['partners'], per_page)
        page_obj = paginator.get_page(page_number)

        context.update({
            'title': 'تقرير الشركاء الشامل (عملاء وموردين)',
            'partners': page_obj,
            'page_obj': page_obj,
            'paginator': paginator,
            'is_paginated': page_obj.has_other_pages(),
            'per_page': per_page,
            'total_partners_count': summary['total_partners_count'],
            'total_receivables': summary['total_receivables'],
            'total_payables': summary['total_payables'],
            'net_position': summary['net_position'],
            'total_balanced_count': summary['total_balanced_count'],
            'selected_partner_type': partner_type,
            'selected_balance_status': balance_status,
            'search_query': search_query,
        })
        return context


# ---------------------------------------------------------
# Supplier Debts Report (مستحقات الموردين الإجمالي)
# ---------------------------------------------------------
class SupplierDebtsReportView(BranchRestrictedDenyMixin, CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/supplier_debts.html'
    context_object_name = 'suppliers'
    paginate_by = 50
    csv_filename = "supplier_debts_report.csv"

    def get_csv_headers(self):
        return ['اسم المورد', 'رقم الهاتف', 'الرقم الضريبي', 'الرصيد المستحق (مطلوبات)']

    def get_csv_row(self, obj):
        return [
            obj.name,
            obj.phone,
            getattr(obj, 'tax_id', '') or getattr(obj, 'tax_number', ''),
            obj.supplier_balance
        ]

    def get_queryset(self):
        qs = Partner.objects.filter(partner_type__in=[Partner.SUPPLIER, Partner.BOTH])
        
        search_query = self.request.GET.get('search_query')
        if search_query:
            qs = qs.filter(
                Q(name__icontains=search_query) |
                Q(phone__icontains=search_query) |
                Q(mobile__icontains=search_query)
            )
            
        # We'll filter out those with exactly 0 balance in python or just show them.
        # Usually it's better to show only those who have debts.
        return qs.order_by('name')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.tenant.partners.services import batch_get_partners_balances
        suppliers = list(context[self.context_object_name])
        batch_get_partners_balances(partner_qs=suppliers)
        # the total of EVERY supplier in the filter (not the page only): the same balances, in one grouped query —
        # what we owe a supplier is the credit side (−(debit − credit))
        balances = batch_get_partners_balances(partner_qs=self.object_list)
        context['total_debts'] = sum((-b['final_balance'] for b in balances.values() if b['final_balance'] < 0),
                                     Decimal('0'))
            
        return context


# ---------------------------------------------------------
# User Purchases Report (مشتريات المستخدمين)
# ---------------------------------------------------------
class UserPurchasesReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/purchases_by_user.html'
    context_object_name = 'users_data'
    paginate_by = 20
    csv_filename = "purchases_by_user_report.csv"

    def get_csv_headers(self):
        return ['اسم المستخدم', 'يوزر نيم', 'عدد فواتير الشراء', 'قيمة المشتريات', 'عدد المرتجعات', 'قيمة المرتجعات', 'صافي المشتريات']

    def get_csv_row(self, obj):
        name = f"{obj['cashier__first_name']} {obj['cashier__last_name']}".strip()
        if not name:
            name = display_username(obj['cashier__username'])
        return [
            name,
            display_username(obj['cashier__username']),
            obj['purchases_count'],
            obj['total_purchases'],
            obj['returns_count'],
            obj['total_returns'],
            obj['net_purchases']
        ]

    def get_queryset(self):
        qs = Invoice.objects.filter(
            invoice_type__in=[Invoice.PURCHASE, Invoice.RETURN_PURCHASE],
            status=Invoice.POSTED
        )
        qs = filter_by_branch(qs, self.request)
        
        start_date = _date_param(self.request, 'start_date')
        end_date = _date_param(self.request, 'end_date')
        
        if start_date:
            qs = qs.filter(date__gte=start_date)
        if end_date:
            qs = qs.filter(date__lte=end_date)
            
        aggregated = qs.values('cashier__username', 'cashier__first_name', 'cashier__last_name').annotate(
            purchases_count=Count('id', filter=Q(invoice_type=Invoice.PURCHASE)),
            total_purchases=Sum('total_amount', filter=Q(invoice_type=Invoice.PURCHASE)),
            
            returns_count=Count('id', filter=Q(invoice_type=Invoice.RETURN_PURCHASE)),
            total_returns=Sum('total_amount', filter=Q(invoice_type=Invoice.RETURN_PURCHASE)),
        )
        
        final_data = []
        for item in aggregated:
            p_count = item['purchases_count'] or 0
            p_tot = item['total_purchases'] or Decimal('0.00')
            r_count = item['returns_count'] or 0
            r_tot = item['total_returns'] or Decimal('0.00')
            
            final_data.append({
                'cashier__username': item['cashier__username'],
                'cashier__first_name': item['cashier__first_name'],
                'cashier__last_name': item['cashier__last_name'],
                'purchases_count': p_count,
                'total_purchases': p_tot,
                'returns_count': r_count,
                'total_returns': r_tot,
                'net_purchases': p_tot - r_tot,
            })
            
        return sorted(final_data, key=lambda x: x['net_purchases'], reverse=True)


# ---------------------------------------------------------
# Purchase Returns Report (مرتجعات المشتريات)
# ---------------------------------------------------------
class PurchaseReturnsReportView(CsvExportMixin, CustomPermissionRequiredMixin, ListView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/purchase_returns.html'
    context_object_name = 'returns'
    paginate_by = 50
    csv_filename = "purchase_returns_report.csv"

    def get_csv_headers(self):
        return ['تاريخ المرتجع', 'رقم المرتجع', 'المورد', 'المستخدم', 'قيمة المرتجع', 'السبب / الملاحظات']

    def get_csv_row(self, obj):
        return [
            obj.date.strftime('%Y-%m-%d %H:%M') if hasattr(obj, 'date') and obj.date else '',
            obj.invoice_number,
            obj.partner.name if obj.partner else 'مورد نقدي',
            obj.cashier.first_name or display_username(obj.cashier) if obj.cashier else '',
            obj.total_amount,
            obj.notes
        ]

    def get_queryset(self):
        qs = Invoice.objects.filter(
            invoice_type=Invoice.RETURN_PURCHASE,
            status=Invoice.POSTED
        ).select_related('partner', 'cashier')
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
                Q(cashier__username__icontains=search_query) |
                Q(notes__icontains=search_query)
            )
            
        return qs.order_by('-date', '-id')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        qs = self.get_queryset()
        
        context['total_returns_amount'] = qs.aggregate(t=Sum('total_amount'))['t'] or Decimal('0.00')
        context['total_returns_count'] = qs.count()
        
        return context
