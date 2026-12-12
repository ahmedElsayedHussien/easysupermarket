"""vouchers: every receipt / payment voucher (accounting.Voucher) on its date — read only.

POSTED vouchers only, unless «اعرض المسودات والملغية» is on (the control reports: the drafts nobody posted, the
cancelled ones). A receipt and a payment are both positive — the direction is the voucher_type dimension.

The legs of the payment (paid_cash / paid_card / paid_ewallet / paid_bank): a split voucher's own fields; a voucher
paid one way has its whole amount on that way — so the four always add up to the amount. allocated: what is tied to
invoices (the net of its DocumentAllocation movements, a subquery per voucher — never a join that would repeat the amount); unallocated: the
rest of a voucher on a partner («تحت الحساب»).

The posted vouchers of a period are the money boxes' VCH_RECEIPT / VCH_PAYMENT lines of cash_movements (their
entries move the amount into / out of the boxes)."""
import datetime

from django.db.models import (Case, CharField, Count, DateField, DecimalField, Expression, F, IntegerField, OuterRef,
                              Q, Subquery, Sum, Value, When)
from django.db.models.functions import Coalesce, Concat
from django.db.models.lookups import GreaterThan
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property

from ..engine import dimensions as dims
from ..engine.datasets import Attribute, Dataset, Dimension, Lookup, Measure, Option, Ratio, safe_div
from ..engine.expressions import plain_sum
from .ledger import ACCOUNT_TYPES, MONEY, BoxLookup

VOUCHER_PERMISSION = 'accounting.view_voucher'
TYPES = {'RECEIPT': 'قبض', 'PAYMENT': 'صرف'}
METHODS = {'CASH': 'نقدي', 'CARD': 'فيزا / بطاقة', 'EWALLET': 'محفظة إلكترونية', 'BANK_TRANSFER': 'تحويل بنكي',
           'SPLIT': 'مقسّم'}
STATUSES = {'POSTED': 'مُرحّل', 'DRAFT': 'مسودة', 'CANCELLED': 'ملغي'}
ALLOCATION = {'FULL': 'متوزع بالكامل', 'PARTIAL': 'متوزع جزئيًا', 'NONE': 'ما اتوزعش'}
AGES = {'OLD': 'أقدم من يومين', 'RECENT': 'آخر يومين'}
OLD_AFTER_DAYS = 2
AMOUNT = DecimalField(max_digits=24, decimal_places=8)
ZERO = Value(0, output_field=AMOUNT)


class LocalDaysAgo(Expression):
    """Today in Cairo minus ``days`` — read when the query runs (never frozen when the source was built)."""
    output_field = DateField()

    def __init__(self, days):
        super().__init__()
        self.days = days

    def as_sql(self, compiler, connection):
        return '%s', [timezone.localdate() - datetime.timedelta(days=self.days)]


def _leg(method, field):
    """The part of the amount paid ``method``: a split voucher's own field, the whole amount if paid that way."""
    return Case(When(payment_method='SPLIT', then=F(field)), When(payment_method=method, then=F('amount')),
                default=ZERO, output_field=AMOUNT)


LEGS = {'paid_cash': 'CASH', 'paid_card': 'CARD', 'paid_ewallet': 'EWALLET', 'paid_bank': 'BANK_TRANSFER'}


def _allocated():
    from apps.tenant.accounting.models import DocumentAllocation
    per_voucher = (DocumentAllocation.objects.filter(voucher_id=OuterRef('pk')).order_by().values('voucher_id')
                   .annotate(s=Sum('amount')).values('s')[:1])
    return Coalesce(Subquery(per_voucher, output_field=AMOUNT), ZERO, output_field=AMOUNT)


def _box(part):
    """The money box the voucher was paid from / into: its one leg's box (a split voucher paid one way only, its
    leg's); a voucher split over more than one way has none («مقسّم على أكتر من خزنة»)."""
    transfer = (f'transfer_bank_account__{part}', f'bank_account__{part}')
    one = {'CASH': F(f'treasury__{part}'), 'CARD': F(f'bank_account__{part}'), 'EWALLET': F(f'ewallet__{part}'),
           'BANK_TRANSFER': Coalesce(*transfer)}
    legs = [(Q(paid_cash__gt=0), one['CASH']), (Q(paid_card__gt=0), one['CARD']),
            (Q(paid_ewallet__gt=0), one['EWALLET']), (Q(paid_bank__gt=0), one['BANK_TRANSFER'])]
    output = IntegerField() if part == 'account_id' else CharField()
    whens = [When(payment_method=m, then=e) for m, e in one.items()]
    for i, (cond, expr) in enumerate(legs):
        others = Q()
        for j, (other, _) in enumerate(legs):
            if j != i:
                others &= ~other
        whens.append(When(Q(payment_method='SPLIT') & cond & others, then=expr))
    return Case(*whens, default=Value(None), output_field=output)


def _voucher_link(value):
    return reverse('accounting:voucher_detail', args=[value]) if value else ''


def _session_label(value):
    return f'وردية #{value}' if value else '—'


class Vouchers(Dataset):
    key = 'vouchers'
    label = 'السندات'
    section = MONEY
    permission = VOUCHER_PERMISSION
    date_field = 'date'
    search_fields = ('voucher_number', 'description', 'partner__name', 'account__name', 'account__code')
    default_dims = ('voucher_type',)
    default_measures = ('amount', 'count')
    drill_end = 'voucher'
    measures = {
        'amount': Measure('المبلغ', lambda: plain_sum(F('amount'))),
        'count': Measure('عدد السندات', lambda: Count('id'), 'count'),
        'paid_cash': Measure('نقدي', lambda: plain_sum(_leg('CASH', 'paid_cash'))),
        'paid_card': Measure('فيزا / بطاقة', lambda: plain_sum(_leg('CARD', 'paid_card'))),
        'paid_ewallet': Measure('محفظة إلكترونية', lambda: plain_sum(_leg('EWALLET', 'paid_ewallet'))),
        'paid_bank': Measure('تحويل بنكي', lambda: plain_sum(_leg('BANK_TRANSFER', 'paid_bank'))),
        'allocated': Measure('المتوزع على فواتير', lambda: plain_sum(_allocated())),
        'unallocated': Measure('تحت الحساب (ما اتوزعش)', lambda: plain_sum(F('amount') - _allocated(),
                                                                         Q(partner__isnull=False))),
    }
    ratios = {
        'avg_amount': Ratio('متوسط السند', lambda v: safe_div(v['amount'], v['count']), ('amount', 'count')),
    }
    options = {'all_statuses': Option('اعرض المسودات والملغية', lambda: ~Q(status='POSTED'))}

    def base_queryset(self, request):
        """The user's branch scope (the voucher's branch), always."""
        from apps.tenant.accounting.models import Voucher
        from apps.tenant.core.access import filter_by_branch
        qs = filter_by_branch(Voucher.objects.all(), request, 'branch')
        return qs if self.allowed(request.user) else qs.none()

    @cached_property
    def dimensions(self):
        from apps.tenant.accounting.models import Account
        top = Account.objects.filter(tree_id=OuterRef('account__tree_id'), level=1, lft__lte=OuterRef('account__lft'),
                                     rght__gte=OuterRef('account__rght'))
        allocated = _allocated()
        # one row per voucher: read from its allocated total, never a join on the allocations
        allocation = Case(When(partner__isnull=True, then=Value(None)),
                          When(amount__lte=allocated, then=Value('FULL')),
                          When(GreaterThan(allocated, ZERO), then=Value('PARTIAL')),
                          default=Value('NONE'), output_field=CharField())
        account_name = Concat(F('account__code'), Value(' - '), F('account__name'), output_field=CharField())
        return {
            **dims.dates('date'),
            'voucher_type': Dimension('نوع السند', 'voucher_type', drill_filter='voucher_type', kind='text',
                                      choices=TYPES),
            'payment_method': Dimension('طريقة الدفع', 'payment_method', drill_filter='payment_method', kind='text',
                                        choices=METHODS),
            'status': Dimension('الحالة', 'status', drill_filter='status', kind='text', choices=STATUSES),
            'allocation': Dimension('التوزيع على الفواتير', allocation, kind='text', choices=ALLOCATION,
                                    empty_label='مش على طرف'),
            'age': Dimension('عمر السند', Case(When(date__lt=LocalDaysAgo(OLD_AFTER_DAYS), then=Value('OLD')),
                                               default=Value('RECENT'), output_field=CharField()),
                             kind='text', choices=AGES),
            'partner': Dimension('الطرف', 'partner_id', 'partner__name', drill_filter='partner_id',
                                 empty_label='من غير طرف',
                                 lookup=Lookup('partners.Partner', 'name', ('name', 'phone'))),
            'account': Dimension('الحساب المقابل', 'account_id', account_name, drill_filter='account_id',
                                 order=('account__code',),
                                 lookup=Lookup('accounting.Account', 'name', ('name', 'code')),
                                 attributes={
                                     'code': Attribute('الكود', 'account__code'),
                                     'type': Attribute('النوع', 'account__account_type', choices=ACCOUNT_TYPES),
                                 }),
            'account_type': Dimension('نوع الحساب المقابل', 'account__account_type',
                                      drill_filter='account__account_type', kind='text', choices=ACCOUNT_TYPES),
            'parent_account': Dimension('الحساب الرئيسي', Subquery(top.values('pk')[:1]),
                                        Subquery(top.annotate(t=Concat(F('code'), Value(' - '), F('name'),
                                                                       output_field=CharField())).values('t')[:1]),
                                        empty_label='حساب جذر',
                                        lookup=Lookup('accounting.Account', 'name', ('name', 'code'), small=True,
                                                      extra={'level': 1})),
            'box': Dimension('الخزنة / البنك / المحفظة', _box('account_id'), _box('name'),
                             empty_label='مقسّم على أكتر من خزنة / لسه ما اتحددتش',
                             lookup=BoxLookup('accounting.Account', 'name', ('name', 'code'), small=True)),
            'branch': dims.branch('branch'),
            'user': dims.user('created_by', 'المستخدم (اللي سجّل)'),
            'pos_session': Dimension('الوردية', 'pos_session_id', drill_filter='pos_session_id', kind='id',
                                     label_fn=_session_label, empty_label='من غير وردية'),
            'voucher': Dimension('السند', 'id', 'voucher_number', drill_filter='id', link=_voucher_link,
                                 order=('date', 'id'),
                                 attributes={
                                     'number': Attribute('الرقم', 'voucher_number'),
                                     'date': Attribute('التاريخ', 'date', 'date'),
                                     'description': Attribute('البيان', 'description'),
                                     'partner': Attribute('الطرف', 'partner__name'),
                                     'account': Attribute('الحساب', account_name),
                                     'status': Attribute('الحالة', 'status', choices=STATUSES),
                                 }),
        }

