"""تقرير الضرايب وتقرير الفاتورة الإلكترونية."""
from django.db.models import Sum, Count
from django.db.models.functions import Coalesce
from decimal import Decimal
from apps.tenant.core.mixins import CustomPermissionRequiredMixin
from apps.tenant.core.access import filter_by_branch
from django.views.generic import TemplateView
from apps.tenant.einvoicing.models import EInvoiceLog

from ._common import _date_param


def tax_figures(start_date=None, end_date=None, scope=None):
    """The tax report's figures from the invoices' tax lines (InvoiceLineTax — the tax engine's) and the expenses,
    tax by tax: {'sums': {(tax type id, doc type): amount}, 'names', 'kinds', 'expenses_vat', 'expenses_wht'}.
    ``scope(qs)`` narrows a document queryset to a branch (None: the whole company)."""
    from apps.tenant.invoicing.models import Invoice, InvoiceLineTax
    from apps.tenant.accounting.models import Expense
    scope = scope or (lambda qs: qs)

    def docs_of(qs):
        qs = scope(qs)
        if start_date:
            qs = qs.filter(date__gte=start_date)
        if end_date:
            qs = qs.filter(date__lte=end_date)
        return qs

    # SERVICE / RETURN_SERVICE: the tax documents of maintenance tickets / rentals (their VAT is booked to
    # output VAT by the ticket / contract) — by branch like every other document
    docs = {t: docs_of(Invoice.objects.filter(invoice_type=t, status=Invoice.POSTED))
            for t in ('SALE', 'RETURN_SALE', 'SERVICE', 'RETURN_SERVICE', 'PURCHASE', 'RETURN_PURCHASE')}
    sums, names, kinds = {}, {}, {}
    for kind_of_doc, qs in docs.items():
        for row in (InvoiceLineTax.objects.filter(line__invoice__in=qs).values('tax_type_id', 'tax_type__name', 'kind')
                    .annotate(s=Sum('amount')).order_by()):
            sums[(row['tax_type_id'], kind_of_doc)] = row['s'] or Decimal('0')
            names[row['tax_type_id']], kinds[row['tax_type_id']] = row['tax_type__name'], row['kind']
    expenses = docs_of(Expense.objects.filter(status=Expense.POSTED))
    agg = expenses.aggregate(vat=Sum('vat_amount'), wht=Sum('withholding_tax_amount'))
    return {'sums': sums, 'names': names, 'kinds': kinds,
            'expenses_vat': agg['vat'] or Decimal('0'), 'expenses_wht': agg['wht'] or Decimal('0')}


# the expenses book their taxes on fixed accounts (Expense.post): VAT to input VAT, withholding to 2120
EXPENSE_VAT_ACCOUNT, EXPENSE_WHT_ACCOUNT = '1190', '2120'


def tax_reconciliation(start_date=None, end_date=None):
    """«مطابقة حسابات الضرايب» (the whole company): per tax account (each TaxType's sales and purchase accounts) the
    account's movement in the period from the posted entries, the report's figure, and the difference — split into
    the tax settlement entries (the VAT close books the e-invoice rounding differences), the rest «قيود تانية».
    Amounts in the account's own direction (a liability's credit, an asset's debit)."""
    from django.db.models import Q
    from apps.tenant.accounting.models import Account, JournalItem, TaxSettlement, TaxType
    figures = tax_figures(start_date, end_date)
    sums, kinds = figures['sums'], figures['kinds']
    g = lambda t, d: sums.get((t, d), Decimal('0'))
    expected = {}                                    # account code -> the report's figure as credit − debit

    def add(code, amount):
        expected[code] = expected.get(code, Decimal('0')) + amount
    for t in TaxType.objects.all():
        on_sales = g(t.pk, 'SALE') - g(t.pk, 'RETURN_SALE') + g(t.pk, 'SERVICE') - g(t.pk, 'RETURN_SERVICE')
        on_purchases = g(t.pk, 'PURCHASE') - g(t.pk, 'RETURN_PURCHASE')
        added = (kinds.get(t.pk) or t.kind) == TaxType.ADD
        add(t.sales_account_code, on_sales if added else -on_sales)              # output tax: credit; deducted: debit
        add(t.purchase_account_code, -on_purchases if added else on_purchases)   # input tax: debit; deducted: credit
    add(EXPENSE_VAT_ACCOUNT, -figures['expenses_vat'])
    add(EXPENSE_WHT_ACCOUNT, figures['expenses_wht'])

    period = Q(entry__status='POSTED')
    if start_date:
        period &= Q(entry__date__gte=start_date)
    if end_date:
        period &= Q(entry__date__lte=end_date)
    settlement_entries = TaxSettlement.objects.exclude(journal_entry=None).values('journal_entry_id')
    rounding_logs = _rounding_logs(start_date, end_date)
    rows = []
    for acc in Account.objects.filter(code__in=expected).order_by('code'):
        items = JournalItem.objects.filter(period, account=acc)
        both = items.aggregate(d=Sum('debit'), c=Sum('credit'))
        settled = items.filter(entry_id__in=settlement_entries).aggregate(d=Sum('debit'), c=Sum('credit'))
        sign = Decimal('1') if acc.normal_balance == 'CREDIT' else Decimal('-1')
        moved = sign * ((both['c'] or Decimal('0')) - (both['d'] or Decimal('0')))
        settlement = sign * ((settled['c'] or Decimal('0')) - (settled['d'] or Decimal('0')))
        report = sign * expected[acc.code]
        diff = moved - report
        rows.append({'account': acc, 'moved': moved, 'report': report, 'difference': diff,
                     'settlement': settlement, 'other': diff - settlement,
                     'rounding': rounding_logs if acc.code == '2130' else None})
    return rows


def _rounding_logs(start_date, end_date):
    """Σ EInvoiceLog.rounding_diff of the period's accepted documents (the invoice's VAT − the document's): what a
    VAT close books against output VAT."""
    logs = EInvoiceLog.objects.filter(status__in=EInvoiceLog.ACCEPTED_STATES, simulated=False)
    if start_date:
        logs = logs.filter(invoice__date__gte=start_date)
    if end_date:
        logs = logs.filter(invoice__date__lte=end_date)
    return logs.aggregate(s=Sum('rounding_diff'))['s'] or Decimal('0')


class TaxReportView(CustomPermissionRequiredMixin, TemplateView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/tax_report.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        start_date = _date_param(self.request, 'start_date')
        end_date = _date_param(self.request, 'end_date')

        figures = tax_figures(start_date, end_date, scope=lambda qs: filter_by_branch(qs, self.request))
        sums, names, kinds = figures['sums'], figures['names'], figures['kinds']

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
        expenses_tax = figures['expenses_vat']
        net_input_tax = (purchases_tax - returns_purchases_tax) + expenses_tax

        # Withholding Tax — the «تُخصم» taxes
        # WHT on Sales (خصم واضافة مخصوم علينا من العملاء)
        sales_wht = total('DEDUCT', 'SALE', 'SERVICE')
        returns_sales_wht = total('DEDUCT', 'RETURN_SALE', 'RETURN_SERVICE')
        net_sales_wht = sales_wht - returns_sales_wht

        # WHT on Purchases/Expenses (خصم واضافة مخصوم للغير - موردين)
        purchases_wht = total('DEDUCT', 'PURCHASE')
        returns_purchases_wht = total('DEDUCT', 'RETURN_PURCHASE')
        expenses_wht = figures['expenses_wht']
        net_purchases_wht = (purchases_wht - returns_purchases_wht) + expenses_wht

        # Net Payable VAT (الضريبة المستحقة) = Output - Input
        net_vat_payable = net_output_tax - net_input_tax

        from apps.tenant.core.access import is_branch_restricted
        if not is_branch_restricted(self.request):
            # the whole company, never a branch's: the tax accounts against the report
            context['reconciliation'] = tax_reconciliation(start_date, end_date)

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
