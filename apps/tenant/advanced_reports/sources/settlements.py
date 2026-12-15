"""settlements: «التسويات» — every settle (+) / undo (−) movement of accounting.DocumentAllocation, on the day it was
made (created_at, in Cairo time) — read only.

amount: the net (what the movements leave on the invoices); allocated: the settles; unallocated: the undos (a
positive figure); count: the movements. The net of an invoice's movements from documents that still stand is what
open_invoices reads as paid on it.

The customers' side (a sale / a service invoice) needs «تقارير المبيعات», the suppliers' «تقارير المشتريات»; the branch
scope is the invoice's branch."""
from django.db.models import (Case, CharField, Count, F, OuterRef, Q, Subquery, Value, When)
from django.db.models.functions import Coalesce, Concat, TruncDate
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property

from ..engine import dimensions as dims
from ..engine.datasets import Attribute, Dataset, Dimension, Lookup, Measure
from ..engine.expressions import plain_sum
from .open_invoices import DEBTS, PERMISSION_OF, SIDES

SOURCE_TYPES = {'RECEIPT': 'سند قبض', 'PAYMENT': 'سند صرف', 'RETURN_SALE': 'مرتجع مبيعات',
                'RETURN_PURCHASE': 'مرتجع مشتريات', 'RETURN_SERVICE': 'مرتجع خدمة', 'RECEIVABLE': 'شيك قبض', 'PAYABLE': 'شيك صرف'}
MOVEMENTS = {'SETTLE': 'تسوية', 'UNDO': 'فك'}
STATUSES = {'OPEN': 'مفتوحة', 'PARTIAL': 'متسوّاة جزئيًا', 'FULL': 'متسوّاة بالكامل'}


def _invoice_link(value):
    return reverse('invoicing:invoice_detail', args=[value]) if value else ''


def _source_link(value):
    """'v<id>' — a voucher, 'c<id>' — a cheque, 'i<id>' — a return."""
    if not value or value[1:] == '' or not value[1:].isdigit():
        return ''
    if value[0] == 'v':
        return reverse('accounting:voucher_detail', args=[int(value[1:])])
    if value[0] == 'c':
        return reverse('accounting:cheque_detail', args=[int(value[1:])])
    return reverse('invoicing:invoice_detail', args=[int(value[1:])])


def _moment(value):
    return timezone.localtime(value).strftime('%Y-%m-%d %H:%M') if value else '—'


def _status():
    """The invoice's settlement status now (allocation_services.annotate_settlement — the same figures)."""
    from apps.tenant.accounting.allocation_services import annotate_settlement
    from apps.tenant.invoicing.models import Invoice
    return Subquery(annotate_settlement(Invoice.objects.filter(pk=OuterRef('invoice_id'))).values('s_status')[:1],
                    output_field=CharField())


class Settlements(Dataset):
    key = 'settlements'
    label = 'التسويات'
    section = DEBTS
    date_field = 'local_date'
    search_fields = ('invoice__invoice_number', 'voucher__voucher_number', 'source_invoice__invoice_number',
                     'cheque__cheque_number', 'invoice__partner__name', 'reason')
    default_dims = ('partner',)
    default_measures = ('amount', 'allocated', 'unallocated', 'count')
    drill_end = 'movement_row'
    measures = {
        'amount': Measure('صافي التسويات', lambda: plain_sum(F('amount'))),
        'allocated': Measure('التسويات (+)', lambda: plain_sum(F('amount'), Q(amount__gt=0))),
        'unallocated': Measure('فك التسويات', lambda: plain_sum(-F('amount'), Q(amount__lt=0))),
        'count': Measure('عدد الحركات', lambda: Count('id'), 'count'),
    }

    def allowed(self, user):
        return any(user.has_perm(p) for p in PERMISSION_OF.values())

    def base_queryset(self, request):
        """The sides the user may see, the user's branch scope (the invoice's branch), the day in Cairo time."""
        from apps.tenant.accounting.models import DocumentAllocation
        from apps.tenant.accounting.allocation_services import INVOICE_TYPES_OF
        from apps.tenant.core.access import filter_by_branch
        kinds = [t for k, p in PERMISSION_OF.items() if request.user.has_perm(p) for t in INVOICE_TYPES_OF[k]]
        qs = DocumentAllocation.objects.filter(invoice__invoice_type__in=kinds)
        return filter_by_branch(qs, request, 'invoice__branch').annotate(local_date=TruncDate('created_at'))

    @cached_property
    def dimensions(self):
        from apps.tenant.accounting.allocation_services import INVOICE_TYPES_OF
        side = Case(*[When(invoice__invoice_type__in=types, then=Value(k)) for k, types in INVOICE_TYPES_OF.items()],
                    output_field=CharField())
        source_type = Case(When(voucher__isnull=False, then=F('voucher__voucher_type')),
                           When(cheque__isnull=False, then=F('cheque__cheque_type')),
                           default=F('source_invoice__invoice_type'), output_field=CharField())
        source = Case(When(voucher__isnull=False, then=Concat(Value('v'), F('voucher_id'), output_field=CharField())),
                      When(cheque__isnull=False, then=Concat(Value('c'), F('cheque_id'), output_field=CharField())),
                      default=Concat(Value('i'), F('source_invoice_id'), output_field=CharField()),
                      output_field=CharField())
        # (Concat skips nulls, so the cheque's label needs its own When)
        number = Case(When(cheque__isnull=False, then=Concat(Value('شيك '), F('cheque__cheque_number'),
                                                             output_field=CharField())),
                      default=Coalesce(F('voucher__voucher_number'), F('source_invoice__invoice_number')),
                      output_field=CharField())
        return {
            **dims.dates('local_date'),
            'partner': Dimension('العميل / المورد', 'invoice__partner_id', 'invoice__partner__name',
                                 drill_filter='invoice__partner_id',
                                 lookup=Lookup('partners.Partner', 'name', ('name', 'phone'))),
            'side': Dimension('الجهة', side, kind='text', choices=SIDES),
            'source_type': Dimension('نوع المستند', source_type, kind='text', choices=SOURCE_TYPES),
            'source': Dimension('المستند', source, number, kind='text', link=_source_link,
                                attributes={'date': Attribute('تاريخه', Coalesce(F('voucher__date'),
                                                                                 F('source_invoice__date'),
                                                                                 F('cheque__entry_represent__date'),
                                                                                 F('cheque__received_date')), 'date')}),
            'invoice': Dimension('الفاتورة', 'invoice_id', 'invoice__invoice_number', drill_filter='invoice_id',
                                 link=_invoice_link, order=('invoice__date', 'invoice_id'),
                                 attributes={
                                     'date': Attribute('التاريخ', 'invoice__date', 'date'),
                                     'due': Attribute('الاستحقاق', Coalesce(F('invoice__due_date'),
                                                                            F('invoice__date')), 'date'),
                                     'total': Attribute('الإجمالي', 'invoice__total_amount', 'money'),
                                     'status': Attribute('الحالة', _status(), choices=STATUSES),
                                 }),
            'movement': Dimension('الحركة', Case(When(amount__gt=0, then=Value('SETTLE')), default=Value('UNDO'),
                                                 output_field=CharField()), kind='text', choices=MOVEMENTS),
            'user': dims.user('created_by', 'المستخدم'),
            'sales_rep': Dimension('مندوب الفاتورة', 'invoice__sales_rep_id',
                                   'invoice__sales_rep__employee__user__username', drill_filter='invoice__sales_rep_id',
                                   label_fn=dims._username, empty_label='بدون مندوب',
                                   lookup=Lookup('invoicing.SalesRep', 'employee__user__username',
                                                 ('employee__user__username',), small=True)),
            'branch': dims.branch('invoice__branch'),
            'movement_row': Dimension('الحركة (سطر)', 'id', drill_filter='id', order=('created_at', 'id'),
                                      label_fn=lambda v: f'#{v}',
                                      attributes={
                                          'when': Attribute('الوقت', 'created_at', label_fn=_moment),
                                          'source': Attribute('المستند', number),
                                          'invoice': Attribute('الفاتورة', 'invoice__invoice_number'),
                                          'reason': Attribute('السبب', 'reason'),
                                          'user': Attribute('المستخدم', 'created_by__username',
                                                            label_fn=dims._username),
                                      }),
        }
