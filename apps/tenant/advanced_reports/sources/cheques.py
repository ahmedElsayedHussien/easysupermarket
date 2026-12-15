"""cheques: every cheque on its DUE date — received from customers («لينا») or issued to suppliers («علينا»).

The ones still open (a received cheque in the portfolio, an issued one not cleared) are exactly the balance of
their accounts: notes receivable (1180) and notes payable (2170) — every stage of a cheque moves its amount in or
out of them (accounting.models.Cheque)."""
from django.db.models import Case, CharField, Count, F, Value, When
from django.db.models.functions import NullIf
from django.urls import reverse
from django.utils.functional import cached_property

from ..engine import dimensions as dims
from ..engine.datasets import Attribute, Dataset, Dimension, Lookup, Measure
from ..engine.expressions import plain_sum
from .ledger import MONEY

CHEQUE_PERMISSION = 'accounting.view_cheque'
DIRECTIONS = {'RECEIVABLE': 'لينا (شيكات قبض)', 'PAYABLE': 'علينا (شيكات دفع)'}
STATUSES = {
    'UNDER_COLLECTION': 'في الحافظة (لسه ما اتحصلش)', 'COLLECTED': 'اتحصّل', 'BOUNCED': 'مرتد',
    'ISSUED': 'صادر (لسه ما اتصرفش)', 'CLEARED': 'اتصرف', 'CANCELLED': 'ملغي',
}
OPEN = ['UNDER_COLLECTION', 'ISSUED']          # still in the portfolio / not cleared yet


def _cheque_link(value):
    return reverse('accounting:cheque_detail', args=[value]) if value else ''


def _by_owner(field):
    """A field of what decides the cheque's branch: the treasury (received) or the bank it is drawn on (issued)."""
    return Case(When(cheque_type='PAYABLE', then=F(f'bank_account__{field}')), default=F(f'treasury__{field}'))


class Cheques(Dataset):
    key = 'cheques'
    label = 'الشيكات'
    section = MONEY
    permission = CHEQUE_PERMISSION
    date_field = 'due_date'
    search_fields = ('cheque_number', 'partner__name', 'drawer_bank_name', 'notes')
    default_dims = ('direction',)
    default_measures = ('amount', 'count')
    drill_end = 'cheque'
    measures = {
        'amount': Measure('المبلغ', lambda: plain_sum(F('amount'))),
        'count': Measure('عدد الشيكات', lambda: Count('id'), 'count'),
    }
    ratios = {}

    def base_queryset(self, request):
        """A branch-restricted user: his branch's cheques (allocation_services.scope_cheques). owner_branch_id: the same
        rule as a column — a received cheque by its treasury, an issued one by its bank."""
        from apps.tenant.accounting.allocation_services import scope_cheques
        from apps.tenant.accounting.models import Cheque
        qs = scope_cheques(Cheque.objects.annotate(owner_branch_id=_by_owner('branch_id')), request.user)
        return qs if self.allowed(request.user) else qs.none()

    @cached_property
    def dimensions(self):
        due = dims.dates('due_date')
        status = Case(When(status='IN_PORTFOLIO', then=Value('UNDER_COLLECTION')), default=F('status'),
                      output_field=CharField())
        return {
            'day': due['day'], 'week': due['week'], 'month': due['month'],
            'direction': Dimension('الاتجاه', 'cheque_type', drill_filter='cheque_type', kind='text',
                                   choices=DIRECTIONS),
            'status': Dimension('الحالة', status, kind='text', choices=STATUSES),
            'partner': Dimension('الطرف', 'partner_id', 'partner__name', drill_filter='partner_id',
                                 lookup=Lookup('partners.Partner', 'name', ('name', 'phone'))),
            'bank': Dimension('البنك', Case(When(cheque_type='PAYABLE', then=F('bank_account__name')),
                                            default=NullIf(F('drawer_bank_name'), Value('')),
                                            output_field=CharField()),
                              kind='text', empty_label='بدون بنك'),
            'branch': Dimension('الفرع', 'owner_branch_id', _by_owner('branch__name'), drill_filter='owner_branch_id',
                                lookup=Lookup('core.Branch', 'name', small=True, branch_field='pk')),
            'cheque': Dimension('الشيك', 'id', 'cheque_number', drill_filter='id', link=_cheque_link,
                                order=('due_date', 'id'),
                                attributes={
                                    'due_date': Attribute('الاستحقاق', 'due_date', 'date'),
                                    'received_date': Attribute('تاريخ الاستلام / التحرير', 'received_date',
                                                               'date'),
                                    'partner': Attribute('الطرف', 'partner__name'),
                                    'status': Attribute('الحالة', status, choices=STATUSES),
                                }),
        }
