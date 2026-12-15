"""open_invoices: «الفواتير المفتوحة» — a picture on one date (``as_of``, default today) of every posted credit sale /
service / purchase still owed, read from accounting.allocation_services.open_invoices itself (never a second rule), with the
posted vouchers, live cheques and returns whose money is not all settled («تحت الحساب», the same function
open_invoices reads it with) — the customers' and the suppliers' side by side («الجهة»).

A Python-row source (Dataset.python_rows): one row per open invoice — outstanding, overdue (due on or before the
date) / not due, the invoice — and one per unsettled document — on_account (negative: it lowers the debt). balance
(«إجمالي المديونية») = the invoices' outstanding − on account. due_bucket: the fixed columns of «جدول الاستحقاقات»
— «سنوات سابقة», January … December of the chosen year (Selection.year, else the date's), «بعد السنة».

The customers need «تقارير المبيعات», the suppliers «تقارير المشتريات»; the branch scope is the invoice's /
the document's branch."""
import datetime
from decimal import Decimal

from django.urls import reverse
from django.utils.functional import cached_property

from ..engine.datasets import Attribute, Dataset, Dimension, Lookup, Measure

SALES_PERMISSION = 'core.view_sales_reports'
PURCHASES_PERMISSION = 'core.view_purchases_reports'
PERMISSION_OF = {'SALE': SALES_PERMISSION, 'PURCHASE': PURCHASES_PERMISSION}
SIDES = {'SALE': 'العملاء', 'PURCHASE': 'الموردين'}
DEBTS = 'الديون والتسويات'
ZERO = Decimal('0')
MONTHS = ['يناير', 'فبراير', 'مارس', 'أبريل', 'مايو', 'يونيو', 'يوليو', 'أغسطس', 'سبتمبر', 'أكتوبر', 'نوفمبر',
          'ديسمبر']
PRIOR, AFTER = 0, 13
BUCKETS = {PRIOR: 'سنوات سابقة', **{i + 1: m for i, m in enumerate(MONTHS)}, AFTER: 'بعد السنة'}
AGES = {'NOT_DUE': 'لسه ما استحقتش', 'D30': '1-30 يوم', 'D60': '31-60 يوم', 'D90': '61-90 يوم',
        'D90+': 'أكتر من 90'}
YES_NO = {'YES': 'أيوه', 'NO': 'لأ'}
ON_ACCOUNT = 'تحت الحساب'


def bucket_of(due, year):
    """The fixed column of a due date: «سنوات سابقة» (before ``year``), its month (1–12), «بعد السنة»."""
    if due.year < year:
        return PRIOR
    if due.year > year:
        return AFTER
    return due.month


def age_of(due, as_of):
    days = (as_of - due).days
    if days < 1:
        return 'NOT_DUE'
    return 'D30' if days <= 30 else 'D60' if days <= 60 else 'D90' if days <= 90 else 'D90+'


def _invoice_link(value):
    return reverse('invoicing:invoice_detail', args=[value]) if value else ''


def _username(value):
    from apps.tenant.core.usernames import display_username
    return display_username(value) if value else '—'


def _terms(partner):
    from apps.tenant.partners.terms import BASIS_MONTH_END
    days = partner.payment_terms_days or 0
    if not days:
        return 'نقدي / فوري'
    return f'{days} يوم' + (' من آخر الشهر' if partner.payment_terms_basis == BASIS_MONTH_END else ' من تاريخ الفاتورة')


def branch_ids(request):
    """The branches the user's report covers, the same rule as filter_by_branch: None = all."""
    from apps.tenant.core.access import get_branch_scope, is_branch_unassigned
    if is_branch_unassigned(request):
        return []
    branch = get_branch_scope(request)
    return None if branch is None else [branch.pk]


class OpenInvoices(Dataset):
    key = 'open_invoices'
    label = 'الفواتير المفتوحة'
    section = DEBTS
    date_mode = 'as_of'
    default_period = 'today'
    python_rows = True
    default_dims = ('partner',)
    default_measures = ('outstanding', 'overdue', 'not_due', 'invoices', 'on_account')
    drill_end = 'invoice'
    measures = {
        'outstanding': Measure('المتبقي على الفواتير'),
        'overdue': Measure('المستحق', better='down'),
        'not_due': Measure('غير المستحق'),
        'invoices': Measure('عدد الفواتير', format='count', py='distinct'),
        'on_account': Measure('تحت الحساب (−)'),
        'balance': Measure('إجمالي المديونية', better='down'),
    }

    def allowed(self, user):
        return any(user.has_perm(p) for p in PERMISSION_OF.values())

    def side_link(self, key, dim, value, selection):
        """«تحت الحساب» of a partner leads to his documents not settled yet («تسويات معلّقة»)."""
        if key != 'on_account' or dim != 'partner' or value is None:
            return ''
        url = reverse('accounting:pending_settlements') + f'?partner={value}'
        sides = selection.filters.get('side') or []
        return url + (f'&kind={sides[0]}' if len(sides) == 1 else '')

    @cached_property
    def dimensions(self):
        return {
            'side': Dimension('الجهة', 'side', kind='text', choices=SIDES),
            'partner': Dimension('العميل / المورد', 'partner',
                                 lookup=Lookup('partners.Partner', 'name', ('name', 'phone')),
                                 attributes={
                                     'code': Attribute('الكود', 'code'),
                                     'terms': Attribute('مدة الائتمان', 'terms'),
                                     'credit_limit': Attribute('حد الائتمان', 'credit_limit', 'money'),
                                     'suspended': Attribute('الإيقاف', 'suspended'),
                                     'phone': Attribute('التليفون', 'phone'),
                                 }),
            'due_year': Dimension('سنة الاستحقاق', 'due_year', kind='int', empty_label=ON_ACCOUNT),
            'due_month': Dimension('شهر الاستحقاق', 'due_month', kind='date', empty_label=ON_ACCOUNT),
            'due_bucket': Dimension('الاستحقاق (سنة / شهر)', 'due_bucket', kind='int', choices=BUCKETS,
                                    empty_label=ON_ACCOUNT, fixed=True),
            'age_bucket': Dimension('عمر الدين', 'age_bucket', kind='text', choices=AGES, empty_label=ON_ACCOUNT),
            'status': Dimension('حالة الفاتورة', 'status', kind='text', empty_label=ON_ACCOUNT,
                                choices={'OPEN': 'مفتوحة', 'PARTIAL': 'متسوّاة جزئيًا'}),
            'sales_rep': Dimension('المندوب المسئول', 'sales_rep', label_fn=_username, empty_label='بدون مندوب',
                                   lookup=Lookup('invoicing.SalesRep', 'employee__user__username',
                                                 ('employee__user__username',), small=True)),
            'branch': Dimension('الفرع', 'branch',
                                lookup=Lookup('core.Branch', 'name', small=True, branch_field='pk')),
            'has_overdue': Dimension('عليه مستحق', 'has_overdue', kind='text', choices=YES_NO),
            'suspended': Dimension('موقوف', 'suspended', kind='text', choices=YES_NO),
            'invoice': Dimension('الفاتورة', 'invoice', link=_invoice_link,
                                 empty_label='تحت الحساب (سندات وشيكات ومرتجعات ما اتسوّتش)',
                                 attributes={
                                     'date': Attribute('التاريخ', 'date', 'date'),
                                     'due': Attribute('الاستحقاق', 'due', 'date'),
                                     'credit': Attribute('الآجل', 'credit', 'money'),
                                     'returned': Attribute('المرتجع', 'returned', 'money'),
                                     'paid': Attribute('المسدّد', 'paid', 'money'),
                                     'days_overdue': Attribute('أيام التأخير', 'days_overdue', 'count'),
                                     'status': Attribute('الحالة', 'status'),
                                 }),
        }

    def rows(self, request, as_of, selection):
        from apps.tenant.accounting.allocation_services import INVOICE_TYPES_OF, open_invoices, unallocated_sources
        from apps.tenant.invoicing.models import Invoice
        from apps.tenant.partners.models import Partner
        user = request.user
        year = selection.year or as_of.year
        branches = branch_ids(request)
        out = []
        for kind, perm in PERMISSION_OF.items():
            if not user.has_perm(perm):
                continue
            sources = unallocated_sources(kind, as_of=as_of, branch_ids=branches)
            invoiced = (Invoice.objects.filter(status=Invoice.POSTED, invoice_type__in=INVOICE_TYPES_OF[kind],
                                               date__lte=as_of, partner__isnull=False, payment_type__in=('CREDIT', 'SPLIT'))
                        .values_list('partner_id', flat=True).distinct())
            ids = set(invoiced) | {d['partner_id'] for d in sources}
            partners = (Partner.objects.filter(pk__in=ids)
                        .select_related('sales_rep__employee__user'))
            data = open_invoices(partners, kind, as_of=as_of)
            partner_rows = {}
            for pid, d in data.items():
                for r in d['rows']:
                    inv = r['invoice']
                    if branches is not None and inv.branch_id not in branches:
                        continue
                    due, left = r['due'], r['outstanding']
                    overdue = left if due <= as_of else ZERO
                    partner_rows.setdefault(pid, []).append({
                        'g': {'due_year': due.year, 'due_month': due.replace(day=1),
                              'due_bucket': bucket_of(due, year), 'age_bucket': age_of(due, as_of),
                              'status': r['status'], 'branch': inv.branch_id, 'invoice': inv.pk},
                        'l': {'branch': inv.branch.name if inv.branch_id else None,
                              'invoice': inv.invoice_number},
                        'o': {'invoice': (inv.date, inv.pk)},
                        'a': {'invoice': {'date': inv.date, 'due': due, 'credit': r['credit'],
                                          'returned': r['returned'], 'paid': r['paid'],
                                          'days_overdue': r['days_overdue'], 'status': r['status_label']}},
                        'm': {'outstanding': left, 'overdue': overdue, 'not_due': left - overdue,
                              'invoices': inv.pk, 'balance': left},
                        's': inv.invoice_number or ''})
            for s in sources:
                branch = s['branch']
                partner_rows.setdefault(s['partner_id'], []).append({
                    'g': {'due_year': None, 'due_month': None, 'due_bucket': None, 'age_bucket': None,
                          'status': None, 'branch': branch.pk if branch else None, 'invoice': None},
                    'l': {'branch': branch.name if branch else None},
                    'o': {}, 'a': {},
                    'm': {'on_account': -s['unallocated'], 'balance': -s['unallocated']},
                    's': s['number'] or ''})
            for pid, lines in partner_rows.items():
                p = data[pid]['partner'] if pid in data else Partner.objects.get(pk=pid)
                rep = p.sales_rep
                common_g = {'side': kind, 'partner': pid, 'sales_rep': p.sales_rep_id,
                            'has_overdue': 'YES' if any(x['m'].get('overdue') for x in lines) else 'NO',
                            'suspended': 'YES' if p.is_suspended else 'NO'}
                common_l = {'partner': p.name,
                            'sales_rep': rep.employee.user.username if rep and rep.employee_id else None}
                partner_attrs = {'code': p.pk, 'terms': _terms(p),
                                 'credit_limit': p.credit_limit if p.credit_limit else None,
                                 'suspended': f'🚫 موقوف: {p.suspended_reason}' if p.is_suspended else '',
                                 'phone': p.phone or p.mobile}
                for x in lines:
                    x['g'].update(common_g)
                    x['l'].update(common_l)
                    x['o']['partner'] = p.name
                    x['a']['partner'] = partner_attrs
                    x['s'] = f'{p.name} {x["s"]}'
                    out.append(x)
        return out
