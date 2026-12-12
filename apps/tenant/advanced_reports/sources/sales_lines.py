"""sales_lines: the lines of POSTED sales and sales returns. A return counts negative — ONE sign expression every
quantity and money measure is multiplied by."""
from decimal import Decimal

from django.db.models import Case, CharField, Count, DecimalField, ExpressionWrapper, F, Q, Sum, Value, When
from django.db.models.functions import Coalesce, Greatest
from django.utils.functional import cached_property
from django.urls import reverse

from ..engine import dimensions as dims
from ..engine.datasets import Attribute, Dataset, Dimension, Lookup, Measure, Ratio, safe_div, with_better
from ..engine.expressions import base_qty, plain_sum

DEC = DecimalField(max_digits=24, decimal_places=8)
ZERO = Decimal('0')
HUNDRED = Decimal('100')
COST_PERMISSION = 'core.view_cost_figures'
SALE, RETURN = 'SALE', 'RETURN_SALE'


def sign():
    """+1 a sale, −1 a return."""
    return Case(When(invoice__invoice_type=RETURN, then=Value(Decimal('-1'))), default=Value(Decimal('1')),
                output_field=DEC)


def signed_sum(expr, flt=None):
    return Coalesce(Sum(ExpressionWrapper(sign() * expr, output_field=DEC), filter=flt), Value(ZERO), output_field=DEC)


NOT_BONUS = Q(is_bonus=False)
LISTED = Q(list_price__isnull=False, is_bonus=False, invoice__invoice_type=SALE)   # a sale line with its list price


def _invoice_link(value):
    return reverse('invoicing:invoice_detail', args=[value]) if value else ''


class SalesLines(Dataset):
    key = 'sales_lines'
    label = 'المبيعات (سطور الفواتير)'
    section = 'المبيعات'
    permission = 'core.view_sales_reports'
    date_field = 'invoice__date'
    search_fields = ('product__name', 'product__barcode', 'invoice__invoice_number', 'invoice__partner__name')

    def base_queryset(self, request):
        from apps.tenant.core.access import filter_by_branch
        from apps.tenant.invoicing.models import Invoice, InvoiceLine
        qs = InvoiceLine.objects.filter(invoice__status=Invoice.POSTED, invoice__invoice_type__in=(SALE, RETURN))
        qs = filter_by_branch(qs, request, 'invoice__branch')            # the user's branch scope, always
        return qs if self.allowed(request.user) else qs.none()

    default_dims = ('product',)
    default_measures = ('qty', 'net_sales', 'cost', 'profit', 'margin_pct', 'invoices')
    drill_end = 'invoice'

    @cached_property
    def dimensions(self):
        from apps.tenant.invoicing.models import Invoice
        return {
            **dims.dates('invoice__date'),
            **dims.hour('invoice__created_at'),                              # Cairo time
            'product': dims.product(),
            'category': dims.category(),
            'parent_category': dims.parent_category(),
            'brand': dims.brand(),
            # a return's reason, or a sale line's discount reason (أسباب الحركات)
            'reason': dims.reason(
                Case(When(invoice__invoice_type=RETURN, then=F('invoice__return_reason__code')),
                     default=F('discount_reason__code'), output_field=CharField()),
                Case(When(invoice__invoice_type=RETURN, then=F('invoice__return_reason__name')),
                     default=F('discount_reason__name'), output_field=CharField()),
                ('RETURN', 'DISCOUNT')),
            'customer': dims.customer(),
            'cashier': dims.user('invoice__cashier', 'الكاشير'),
            'sales_rep': Dimension('المندوب', 'invoice__sales_rep_id', 'invoice__sales_rep__employee__user__username',
                                   drill_filter='invoice__sales_rep_id', label_fn=dims._username,
                                   empty_label='بدون مندوب',
                                   lookup=Lookup('invoicing.SalesRep', 'employee__user__username',
                                                 ('employee__user__username',), small=True)),
            'branch': dims.branch(),
            'warehouse': dims.warehouse(),
            'payment_type': Dimension('طريقة الدفع', 'invoice__payment_type', drill_filter='invoice__payment_type',
                                      kind='text', choices=dict(Invoice.PAYMENT_TYPE_CHOICES)),
            'source': Dimension('مصدر البيع', 'invoice__source', drill_filter='invoice__source', kind='text',
                                choices=dict(Invoice.SOURCE_CHOICES)),
            'invoice_type': Dimension('النوع', 'invoice__invoice_type', drill_filter='invoice__invoice_type',
                                      kind='text', choices={SALE: 'بيع', RETURN: 'مرتجع'}),
            'invoice': Dimension('الفاتورة', 'invoice_id', 'invoice__invoice_number', drill_filter='invoice_id',
                                 link=_invoice_link,
                                 lookup=Lookup('invoicing.Invoice', 'invoice_number', ('invoice_number',),
                                               branch_field='branch_id',
                                               extra={'invoice_type__in': (SALE, RETURN), 'status': 'POSTED'}),
                                 order=('invoice__date', 'invoice_id'),
                                 attributes=self.invoice_attributes()),
        }

    @staticmethod
    def invoice_attributes():
        from apps.tenant.einvoicing.models import EInvoiceLog
        from apps.tenant.invoicing.models import Invoice
        return {
            'date': Attribute('التاريخ', 'invoice__date', 'date'),
            'customer': Attribute('العميل', 'invoice__partner__name'),
            'cashier': Attribute('الكاشير', 'invoice__cashier__username', label_fn=dims._username),
            'sales_rep': Attribute('المندوب', 'invoice__sales_rep__employee__user__username', label_fn=dims._username),
            'payment_type': Attribute('طريقة الدفع', 'invoice__payment_type',
                                      choices=dict(Invoice.PAYMENT_TYPE_CHOICES)),
            'source': Attribute('المصدر', 'invoice__source', choices=dict(Invoice.SOURCE_CHOICES)),
            'total': Attribute('إجمالي الفاتورة', 'invoice__total_amount', 'money'),
            'einvoice': Attribute('الحالة الإلكترونية', 'invoice__einvoice_log__status',       # one-to-one
                                  choices=dict(EInvoiceLog.STATUS_CHOICES)),
        }

    measures = {
        # the quantity in the product's base unit (a carton of 12 is 12); bonus lines are given, not sold
        'qty': Measure('الكمية', lambda: signed_sum(base_qty(), NOT_BONUS), 'qty'),
        # a bonus line is free goods (its cost is the promotions expense), never a sale before discount or a discount
        'gross_sales': Measure('المبيعات قبل الخصم', lambda: signed_sum(F('subtotal') + F('discount_amount'),
                                                                         NOT_BONUS)),
        'discount': Measure('الخصم', lambda: signed_sum(F('discount_amount'), NOT_BONUS)),
        'net_sales': Measure('صافي المبيعات', lambda: signed_sum(F('subtotal'))),
        'cost': Measure('التكلفة', lambda: signed_sum(F('cogs_amount'), NOT_BONUS), permission=COST_PERMISSION),
        'bonus_cost': Measure('تكلفة البونص', lambda: signed_sum(F('cogs_amount'), Q(is_bonus=True)),
                              permission=COST_PERMISSION),
        'tax': Measure('الضريبة', lambda: signed_sum(F('tax_amount'))),
        'invoices': Measure('عدد فواتير البيع', lambda: Count('invoice_id', distinct=True,
                                                              filter=Q(invoice__invoice_type=SALE)), 'count'),
        'return_invoices': Measure('عدد فواتير المرتجع', lambda: Count('invoice_id', distinct=True,
                                                                       filter=Q(invoice__invoice_type=RETURN)),
                                   'count'),
        'lines': Measure('عدد السطور', lambda: Count('id', filter=NOT_BONUS), 'count'),
        'returns_value': Measure('قيمة المرتجعات', lambda: Coalesce(
            Sum('subtotal', filter=Q(invoice__invoice_type=RETURN)), Value(ZERO), output_field=DEC)),
        # sold under the price list (InvoiceLine.list_price — the lines that carry it, never a bonus): the list price
        # less the line's price, times its quantity (in the unit it was sold in), when positive
        'below_list': Measure('البيع بأقل من سعر القايمة', lambda: plain_sum(
            Greatest(F('list_price') - F('unit_price'), Value(ZERO), output_field=DEC) * F('quantity'), LISTED)),
        'list_value': Measure('قيمة سعر القايمة', lambda: plain_sum(F('list_price') * F('quantity'), LISTED)),
        'discounted_invoices': Measure('فواتير فيها خصم', lambda: Count(
            'invoice_id', distinct=True, filter=Q(discount_amount__gt=0, invoice__invoice_type=SALE, is_bonus=False)),
            'count'),
    }

    ratios = {
        'profit': Ratio('الربح', lambda v: v['net_sales'] - v['cost'], ('net_sales', 'cost'),
                        permission=COST_PERMISSION),
        'margin_pct': Ratio('الهامش %', lambda v: safe_div(v['net_sales'] - v['cost'], v['net_sales'], HUNDRED),
                            ('net_sales', 'cost'), 'pct', permission=COST_PERMISSION),
        # the sale price of one base unit, per product only (like the purchases' avg_unit_cost)
        'avg_unit_price': Ratio('متوسط سعر بيع الوحدة', lambda v: safe_div(v['net_sales'], v['qty']),
                                ('net_sales', 'qty'), needs_dims=('product',), hint='اختار الصنف كبُعد'),
        'avg_invoice': Ratio('متوسط الفاتورة', lambda v: safe_div(v['net_sales'], v['invoices']),
                             ('net_sales', 'invoices')),
        'below_list_pct': Ratio('أقل من سعر القايمة %', lambda v: safe_div(v['below_list'], v['list_value'], HUNDRED),
                                ('below_list', 'list_value'), 'pct'),
        'discount_pct': Ratio('نسبة الخصم %', lambda v: safe_div(v['discount'], v['gross_sales'], HUNDRED),
                              ('discount', 'gross_sales'), 'pct'),
    }
    # the colour of a comparison: sales, quantity, profit, margin, invoices, average invoice — more is better;
    # cost, discount, returns, bonus cost — less is better; tax (and lines) — neutral
    measures = with_better(measures, up=('qty', 'gross_sales', 'net_sales', 'invoices'),
                           down=('discount', 'cost', 'bonus_cost', 'return_invoices', 'returns_value',
                                 'discounted_invoices', 'below_list'))
    ratios = with_better(ratios, up=('profit', 'margin_pct', 'avg_invoice'), down=('discount_pct', 'below_list_pct'))
