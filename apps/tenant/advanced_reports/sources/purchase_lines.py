"""purchase_lines: the lines of POSTED purchases and purchase returns. A return counts negative — ONE sign
expression every quantity and money measure is multiplied by."""
from decimal import Decimal

from django.db.models import Count, F, Q
from django.urls import reverse
from django.utils.functional import cached_property

from ..engine import dimensions as dims
from ..engine.datasets import Attribute, Dataset, Dimension, Lookup, Measure, Ratio, safe_div
from ..engine.expressions import base_qty, plain_sum, signed_sum

HUNDRED = Decimal('100')
PURCHASE, RETURN = 'PURCHASE', 'RETURN_PURCHASE'
IS_RETURN = Q(invoice__invoice_type=RETURN)


def signed(expr, flt=None):
    return signed_sum(expr, IS_RETURN, flt)


def _invoice_link(value):
    return reverse('invoicing:invoice_detail', args=[value]) if value else ''


class PurchaseLines(Dataset):
    key = 'purchase_lines'
    label = 'المشتريات (سطور الفواتير)'
    section = 'المشتريات'
    permission = 'core.view_purchases_reports'
    date_field = 'invoice__date'
    search_fields = ('product__name', 'product__barcode', 'invoice__invoice_number', 'invoice__partner__name')
    default_dims = ('supplier',)
    default_measures = ('qty', 'net_purchases', 'tax', 'invoices')
    drill_end = 'invoice'

    def base_queryset(self, request):
        from apps.tenant.core.access import filter_by_branch
        from apps.tenant.invoicing.models import Invoice, InvoiceLine
        qs = InvoiceLine.objects.filter(invoice__status=Invoice.POSTED, invoice__invoice_type__in=(PURCHASE, RETURN))
        qs = filter_by_branch(qs, request, 'invoice__branch')            # the user's branch scope, always
        return qs if self.allowed(request.user) else qs.none()

    @cached_property
    def dimensions(self):
        from apps.tenant.invoicing.models import Invoice
        return {
            **dims.dates('invoice__date'),
            'product': dims.product(),
            'category': dims.category(),
            'parent_category': dims.parent_category(),
            'brand': dims.brand(),
            'supplier': dims.supplier(),
            'branch': dims.branch(),
            'warehouse': dims.warehouse(),
            'user': dims.user('invoice__cashier', 'المستخدم'),
            'payment_type': Dimension('طريقة الدفع', 'invoice__payment_type', drill_filter='invoice__payment_type',
                                      kind='text', choices=dict(Invoice.PAYMENT_TYPE_CHOICES)),
            'invoice_type': Dimension('النوع', 'invoice__invoice_type', drill_filter='invoice__invoice_type',
                                      kind='text', choices={PURCHASE: 'شراء', RETURN: 'مرتجع شراء'}),
            'invoice': Dimension('الفاتورة', 'invoice_id', 'invoice__invoice_number', drill_filter='invoice_id',
                                 link=_invoice_link,
                                 lookup=Lookup('invoicing.Invoice', 'invoice_number', ('invoice_number',),
                                               branch_field='branch_id',
                                               extra={'invoice_type__in': (PURCHASE, RETURN), 'status': 'POSTED'}),
                                 order=('invoice__date', 'invoice_id'),
                                 attributes={
                                     'date': Attribute('التاريخ', 'invoice__date', 'date'),
                                     'supplier': Attribute('المورد', 'invoice__partner__name'),
                                     'user': Attribute('المستخدم', 'invoice__cashier__username',
                                                       label_fn=dims._username),
                                     'payment_type': Attribute('طريقة الدفع', 'invoice__payment_type',
                                                               choices=dict(Invoice.PAYMENT_TYPE_CHOICES)),
                                     'total': Attribute('إجمالي الفاتورة', 'invoice__total_amount', 'money'),
                                 }),
        }

    measures = {
        'qty': Measure('الكمية', lambda: signed(base_qty()), 'qty'),          # the product's base unit
        'gross_purchases': Measure('المشتريات قبل الخصم', lambda: signed(F('subtotal') + F('discount_amount'))),
        'discount': Measure('الخصم', lambda: signed(F('discount_amount'))),
        'net_purchases': Measure('صافي المشتريات', lambda: signed(F('subtotal'))),
        'tax': Measure('الضريبة', lambda: signed(F('tax_amount'))),
        'invoices': Measure('عدد فواتير الشراء', lambda: Count('invoice_id', distinct=True,
                                                               filter=Q(invoice__invoice_type=PURCHASE)), 'count'),
        'return_invoices': Measure('عدد فواتير المرتجع', lambda: Count('invoice_id', distinct=True, filter=IS_RETURN),
                                   'count'),
        'returns_value': Measure('قيمة المرتجعات', lambda: plain_sum(F('subtotal'), IS_RETURN)),
        'lines': Measure('عدد السطور', lambda: Count('id'), 'count'),
    }

    ratios = {
        # the price of one base unit: a carton of 12 at 120 is 10 — per product only (different products'
        # units never average: by category / supplier / month alone it is «—»)
        'avg_unit_cost': Ratio('متوسط سعر الوحدة', lambda v: safe_div(v['net_purchases'], v['qty']),
                               ('net_purchases', 'qty'), needs_dims=('product',), hint='اختار الصنف كبُعد'),
        'discount_pct': Ratio('نسبة الخصم %', lambda v: safe_div(v['discount'], v['gross_purchases'], HUNDRED),
                              ('discount', 'gross_purchases'), 'pct'),
    }
