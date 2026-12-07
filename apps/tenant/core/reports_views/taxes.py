"""تقرير الضرايب وتقرير الفاتورة الإلكترونية."""
from django.db.models import Sum, Count
from django.db.models.functions import Coalesce
from decimal import Decimal
from apps.tenant.core.mixins import CustomPermissionRequiredMixin
from apps.tenant.core.access import filter_by_branch
from django.views.generic import TemplateView
from apps.tenant.einvoicing.models import EInvoiceLog

from ._common import _date_param


class TaxReportView(CustomPermissionRequiredMixin, TemplateView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/tax_report.html'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        start_date = _date_param(self.request, 'start_date')
        end_date = _date_param(self.request, 'end_date')

        from apps.tenant.invoicing.models import Invoice
        from apps.tenant.accounting.models import Expense
        from django.db.models import Sum
        from decimal import Decimal

        sales = Invoice.objects.filter(invoice_type=Invoice.SALE, status=Invoice.POSTED)
        returns_sales = Invoice.objects.filter(invoice_type=Invoice.RETURN_SALE, status=Invoice.POSTED)
        # the tax documents of maintenance tickets / rentals (their VAT is booked to output VAT by the ticket / contract)
        services = Invoice.objects.filter(invoice_type=Invoice.SERVICE, status=Invoice.POSTED)
        services_credit = Invoice.objects.filter(invoice_type=Invoice.RETURN_SERVICE, status=Invoice.POSTED)
        purchases = Invoice.objects.filter(invoice_type=Invoice.PURCHASE, status=Invoice.POSTED)
        returns_purchases = Invoice.objects.filter(invoice_type=Invoice.RETURN_PURCHASE, status=Invoice.POSTED)
        expenses = Expense.objects.filter(status=Expense.POSTED)
        sales = filter_by_branch(sales, self.request)
        returns_sales = filter_by_branch(returns_sales, self.request)
        purchases = filter_by_branch(purchases, self.request)
        returns_purchases = filter_by_branch(returns_purchases, self.request)
        expenses = filter_by_branch(expenses, self.request)

        if start_date:
            sales = sales.filter(date__gte=start_date)
            returns_sales = returns_sales.filter(date__gte=start_date)
            services = services.filter(date__gte=start_date)
            services_credit = services_credit.filter(date__gte=start_date)
            purchases = purchases.filter(date__gte=start_date)
            returns_purchases = returns_purchases.filter(date__gte=start_date)
            expenses = expenses.filter(date__gte=start_date)

        if end_date:
            sales = sales.filter(date__lte=end_date)
            returns_sales = returns_sales.filter(date__lte=end_date)
            services = services.filter(date__lte=end_date)
            services_credit = services_credit.filter(date__lte=end_date)
            purchases = purchases.filter(date__lte=end_date)
            returns_purchases = returns_purchases.filter(date__lte=end_date)
            expenses = expenses.filter(date__lte=end_date)

        # every figure from the invoices' tax lines (InvoiceLineTax — the tax engine's), tax by tax
        from apps.tenant.invoicing.models import InvoiceLineTax
        docs = {'SALE': sales, 'RETURN_SALE': returns_sales, 'SERVICE': services, 'RETURN_SERVICE': services_credit,
                'PURCHASE': purchases, 'RETURN_PURCHASE': returns_purchases}
        sums = {}                                        # (tax type id, document type) -> amount
        names, kinds = {}, {}
        for kind_of_doc, qs in docs.items():
            for row in (InvoiceLineTax.objects.filter(line__invoice__in=qs).values('tax_type_id', 'tax_type__name',
                                                                                   'kind')
                        .annotate(s=Sum('amount')).order_by()):
                sums[(row['tax_type_id'], kind_of_doc)] = row['s'] or Decimal('0')
                names[row['tax_type_id']], kinds[row['tax_type_id']] = row['tax_type__name'], row['kind']

        def total(kind, *doc_types):
            return sum((v for (t, d), v in sums.items() if kinds[t] == kind and d in doc_types), Decimal('0'))

        by_type = []
        for t in sorted(names, key=lambda t: names[t]):
            g = lambda d: sums.get((t, d), Decimal('0'))
            by_type.append({'name': names[t], 'kind': kinds[t],
                            'on_sales': g('SALE') - g('RETURN_SALE') + g('SERVICE') - g('RETURN_SERVICE'),
                            'on_purchases': g('PURCHASE') - g('RETURN_PURCHASE')})

        # Output Tax (المبيعات) — the «تُضاف» taxes
        sales_tax = total('ADD', 'SALE')
        returns_sales_tax = total('ADD', 'RETURN_SALE')
        services_tax = total('ADD', 'SERVICE') - total('ADD', 'RETURN_SERVICE')
        net_output_tax = sales_tax - returns_sales_tax + services_tax

        # Input Tax (المشتريات والمصروفات)
        purchases_tax = total('ADD', 'PURCHASE')
        returns_purchases_tax = total('ADD', 'RETURN_PURCHASE')
        expenses_tax = expenses.aggregate(s=Sum('vat_amount'))['s'] or Decimal('0')
        net_input_tax = (purchases_tax - returns_purchases_tax) + expenses_tax

        # Withholding Tax — the «تُخصم» taxes
        # WHT on Sales (خصم واضافة مخصوم علينا من العملاء)
        sales_wht = total('DEDUCT', 'SALE', 'SERVICE')
        returns_sales_wht = total('DEDUCT', 'RETURN_SALE', 'RETURN_SERVICE')
        net_sales_wht = sales_wht - returns_sales_wht

        # WHT on Purchases/Expenses (خصم واضافة مخصوم للغير - موردين)
        purchases_wht = total('DEDUCT', 'PURCHASE')
        returns_purchases_wht = total('DEDUCT', 'RETURN_PURCHASE')
        expenses_wht = expenses.aggregate(s=Sum('withholding_tax_amount'))['s'] or Decimal('0')
        net_purchases_wht = (purchases_wht - returns_purchases_wht) + expenses_wht

        # Net Payable VAT (الضريبة المستحقة) = Output - Input
        net_vat_payable = net_output_tax - net_input_tax

        context.update({
            'start_date': start_date,
            'end_date': end_date,
            'sales_tax': sales_tax,
            'returns_sales_tax': returns_sales_tax,
            'services_tax': services_tax,
            'by_type': by_type,
            'net_output_tax': net_output_tax,
            
            'purchases_tax': purchases_tax,
            'returns_purchases_tax': returns_purchases_tax,
            'expenses_tax': expenses_tax,
            'net_input_tax': net_input_tax,
            
            'net_vat_payable': net_vat_payable,

            'sales_wht': sales_wht,
            'returns_sales_wht': returns_sales_wht,
            'net_sales_wht': net_sales_wht,
            
            'purchases_wht': purchases_wht,
            'returns_purchases_wht': returns_purchases_wht,
            'expenses_wht': expenses_wht,
            'net_purchases_wht': net_purchases_wht,
            'title': 'تقرير الضرائب (الإقرار الضريبي)'
        })
        return context


class EInvoicingReportView(CustomPermissionRequiredMixin, TemplateView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/einvoicing_report.html'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        start_date = _date_param(self.request, 'start_date')
        end_date = _date_param(self.request, 'end_date')
        
        logs = EInvoiceLog.objects.filter(status='VALID').select_related('invoice')
        logs = filter_by_branch(logs, self.request, 'invoice__branch')
        
        if start_date:
            logs = logs.filter(invoice__date__gte=start_date)
        if end_date:
            logs = logs.filter(invoice__date__lte=end_date)
            
        logs = logs.order_by('-invoice__date', '-created_at')
        
        from django.db.models import Case, F, When
        from apps.tenant.invoicing.models import Invoice

        def signed(field):                       # a credit note (sales / service) counts negative
            from django.db.models import DecimalField
            dec = DecimalField(max_digits=18, decimal_places=2)
            return Coalesce(Sum(Case(When(invoice__invoice_type__in=Invoice.CREDIT_NOTE_TYPES, then=-F(field)),
                                     default=F(field), output_field=dec)), Decimal('0.00'), output_field=dec)
        agg = logs.aggregate(
            total_invoices=Count('id'),
            total_amount=signed('invoice__subtotal'),
            total_vat=signed('invoice__tax_amount'),
            total_wht=signed('invoice__wht_amount'),
            total_net=signed('invoice__total_amount'),
        )
        total_invoices = agg['total_invoices']
        total_amount = agg['total_amount']
        total_vat = agg['total_vat']
        total_wht = agg['total_wht']
        total_net = agg['total_net']
        
        context.update({
            'start_date': start_date,
            'end_date': end_date,
            'logs': logs,
            'total_invoices': total_invoices,
            'total_amount': total_amount,
            'total_vat': total_vat,
            'total_wht': total_wht,
            'total_net': total_net,
            'title': 'تقرير الفواتير الإلكترونية المعتمدة'
        })
        return context
