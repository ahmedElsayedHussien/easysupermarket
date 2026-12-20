"""The program's modules (الوحدات) — the ONE place that says what belongs to each one and whether it is on.

    module_enabled('cheques')          the only question any screen, menu, form or middleware asks
    url_open('accounting:cheque_list') is the screen of this url name open (one of its modules is on)?
    set_modules(activity, keys, ...)   the only writer of core.CompanySetup (refuses a module with open work, audits)

A module is core (always on) or optional. An optional one lists what it owns, each as patterns (fnmatch: 'x' exact,
'x*' prefix, 'a.*b'): its urls (url names), its sidebar links (core.nav.NAV_ITEMS keys), its home alerts and cards
('alert:key' / 'page:url name' — a card of one of its own urls needs no entry), its permissions ('app.codename'), its settings fields, its advanced reports, and
``open_items``: what is still open and stops it from being switched off (can_disable).
Something two modules own («قواعد العمولات»: the reps' and the technicians') stays as long as one of them is on.
A url of no optional module belongs to a core one by its patterns (CORE) — test_modules fails on any other.

Switching a module off hides its screens and stops new work in it. It deletes nothing and changes no figure: the books,
the balances and the statements go on counting the old documents.

A screen moved later out of a core module into a NEW optional one needs a data migration adding the new key to the
existing companies' enabled_modules, or it disappears for them."""
from contextvars import ContextVar
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import lru_cache
from types import SimpleNamespace

from django.core.exceptions import ValidationError

SAMPLE = 5


@dataclass(frozen=True)
class Module:
    key: str
    name: str
    description: str
    icon: str = ''
    core: bool = False
    urls: tuple = ()
    nav: tuple = ()
    cards: tuple = ()
    perms: tuple = ()
    settings: tuple = ()
    reports: tuple = ()            # advanced reports: 'source:key' / 'preset:key'
    open_items: object = None      # () -> ['3 شيك … : 100, 101', …]

    def can_disable(self):
        """What is still open in the module — [] = it may be switched off."""
        if self.core:
            return ['وحدة أساسية — مفتوحة دايمًا.']
        return [text for text in (self.open_items() if self.open_items else []) if text]


# --- what is still open ---------------------------------------------------------------------------------------------
def _line(text, qs, label):
    """'3 text: a، b، c' — '' when there is none."""
    total = qs.count()
    if not total:
        return ''
    return _names(text, [label(o) for o in qs[:SAMPLE]], total)


def _names(text, names, total=None):
    total = len(names) if total is None else total
    if not total:
        return ''
    return f'{total} {text}: ' + '، '.join(str(n) for n in names[:SAMPLE]) + (' …' if total > SAMPLE else '')


def _today():
    from django.utils import timezone
    return timezone.localdate()


def _not_ended(field):
    from django.db.models import Q
    return Q(**{f'{field}__isnull': True}) | Q(**{f'{field}__gte': _today()})


def _employee(o):
    return o.employee.user.get_full_name() or o.employee.user.username


def _open_pos():
    from apps.tenant.invoicing.models import POSSession
    return [_line('وردية نقطة بيع مفتوحة', POSSession.objects.filter(status=POSSession.OPEN).select_related('user'),
                  lambda s: s.user.get_full_name() or s.user.username)]


def _open_quotations():
    """In force by its own end date; one without it would hold the module for ever (a quotation has no «cancel»)."""
    from apps.tenant.invoicing.models import Quotation
    return [_line('عرض سعر مؤكد لسه ساري وما اتحوّلش لفاتورة',
                  Quotation.objects.filter(status=Quotation.POSTED, valid_until__gte=_today()),
                  lambda q: q.quotation_number)]


def _open_pricelists():
    from apps.tenant.pricing.models import PriceList
    return [_line('قايمة أسعار نشطة (بتسعّر الفواتير — وقّفها الأول)',
                  PriceList.objects.filter(_not_ended('end_date'), is_active=True), lambda p: p.name)]


def _open_promotions():
    from apps.tenant.pricing.models import Promotion
    return [_line('عرض شغّال (وقّفه الأول)', Promotion.objects.filter(_not_ended('date_to'), is_active=True),
                  lambda p: p.name)]


def _open_reps():
    from apps.tenant.inventory.models import InventoryBatch
    from apps.tenant.invoicing.models import LoadingOrder, RepDay, SalesRep, UnloadingOrder, VanConditionChange
    from apps.tenant.invoicing.van_services import cash_balances, rep_name
    reps = list(SalesRep.objects.select_related('employee__user', 'treasury__account'))
    stores = {w: r for r in reps for w in (r.van_warehouse_id, r.van_damaged_warehouse_id) if w}
    holding = InventoryBatch.objects.filter(warehouse__in=list(stores), quantity_remaining__gt=0).order_by() \
        .values_list('warehouse', flat=True).distinct()
    balances = cash_balances(reps)
    related = 'rep__employee__user'
    return [
        _line('يوم مندوب لسه مااتقفلش', RepDay.objects.exclude(status=RepDay.CLOSED).select_related(related),
              lambda d: f'{rep_name(d.rep)} {d.date:%Y-%m-%d}'),
        _names('مندوب معاه بضاعة في العربية', sorted({rep_name(stores[w]) for w in holding})),
        _names('مندوب خزنته مش صفر', sorted(rep_name(r) for r in reps if balances.get(r.pk))),
        _line('طلب تحميل مفتوح', LoadingOrder.objects.filter(
            status__in=[LoadingOrder.PENDING, LoadingOrder.APPROVED]).select_related(related), lambda o: rep_name(o.rep)),
        _line('طلب تفريغ مستني الاستلام', UnloadingOrder.objects.filter(
            status=UnloadingOrder.PENDING).select_related(related), lambda o: rep_name(o.rep)),
        _line('طلب «رجّعه للسليم» مستني الموافقة', VanConditionChange.objects.filter(
            status=VanConditionChange.PENDING).select_related(related), lambda o: rep_name(o.rep)),
    ]


def _open_cheques():
    from apps.tenant.accounting.models import Cheque, ChequeStatus, ChequeType
    return [_line('شيك قبض تحت التحصيل', Cheque.objects.filter(
                cheque_type=ChequeType.RECEIVABLE,
                status__in=[ChequeStatus.UNDER_COLLECTION, ChequeStatus.IN_PORTFOLIO]), lambda c: c.cheque_number),
            _line('شيك صرف لسه ما اتصرفش من البنك', Cheque.objects.filter(
                cheque_type=ChequeType.PAYABLE, status=ChequeStatus.ISSUED), lambda c: c.cheque_number)]


def _open_custody():
    from apps.tenant.accounting.models import Custody
    return [_line('عهدة نقدية مفتوحة', Custody.objects.filter(status=Custody.OPEN), lambda c: c.number)]


def _open_intermediaries():
    from apps.tenant.accounting.intermediary_views import balances
    from apps.tenant.accounting.models import IntermediaryCompany
    companies = list(IntermediaryCompany.objects.all())
    held = balances(companies)
    return [_names('شركة وسيطة لسه عندها فلوس', [f'{c.name} {held[c.pk]:,.2f}' for c in companies if held.get(c.pk)])]


def _open_einvoices():
    from apps.tenant.einvoicing.models import EInvoiceLog
    logs = EInvoiceLog.objects.select_related('invoice')
    return [_line('فاتورة مستنية الإرسال للمنظومة', logs.filter(
                status__in=['WAITING_APPROVAL', 'PENDING', 'SIGNED', 'ERROR', 'INVALID']),
                lambda log: log.invoice.invoice_number),
            _line('فاتورة اتبعتت ولسه مستنية رد أو إجراء', logs.filter(
                status__in=['SUBMITTED', 'CANCEL_PENDING', 'CANCEL_REQUESTED', 'REJECT_REQUESTED']),
                lambda log: log.invoice.invoice_number)]


def _open_payroll():
    from apps.tenant.hr.models import EmployeeLoan, LeaveRequest, LoanRequest, Payroll, PayrollPayment
    related = 'employee__user'
    paid = PayrollPayment.objects.filter(kind=PayrollPayment.SALARIES, cancelled_at__isnull=True).values('payrolls')
    return [_line('مرتب لسه ما اتصرفش', Payroll.objects.exclude(pk__in=paid.filter(payrolls__isnull=False))
                  .filter(net_salary__gt=0).select_related(related), lambda p: f'{_employee(p)} {p.month}/{p.year}'),
            _line('سلفة موظف لسه ما خلصتش',
                  EmployeeLoan.objects.filter(status=EmployeeLoan.ACTIVE).select_related(related), _employee),
            _line('طلب سلفة مستني القرار',
                  LoanRequest.objects.filter(status=LoanRequest.PENDING).select_related(related), _employee),
            _line('طلب إجازة مستني الاعتماد',
                  LeaveRequest.objects.filter(status=LeaveRequest.PENDING).select_related(related), _employee)]


def _open_attendance():
    from apps.tenant.hr.models import Attendance
    return [_line('موظف سجّل حضور النهارده ولسه ما سجّلش انصراف', Attendance.objects.filter(
        date=_today(), check_in__isnull=False, check_out__isnull=True).select_related('employee__user'), _employee)]


def _open_purchase_orders():
    from apps.tenant.invoicing.models import PurchaseOrder
    return [_line('أمر شراء مفتوح', PurchaseOrder.objects.filter(status__in=PurchaseOrder.OPEN_STATUSES),
                  lambda o: o.number)]


def _open_damaged():
    from apps.tenant.inventory.models import InventoryBatch
    stores = InventoryBatch.objects.filter(warehouse__is_damaged=True, quantity_remaining__gt=0).order_by() \
        .values_list('warehouse__name', flat=True).distinct()
    return [_names('مخزن توالف لسه فيه بضاعة (إعدام أو بيع خردة الأول)', sorted(stores))]


def _open_maintenance():
    from apps.tenant.maintenance.models import MaintenanceTicket as Ticket
    return [_line('تذكرة صيانة مفتوحة',
                  Ticket.objects.exclude(status__in=[Ticket.STATUS_DELIVERED, Ticket.STATUS_CANCELLED]), str)]


def _open_rentals():
    from apps.tenant.rentals.models import Rental
    return [_line('عقد إيجار شغّال', Rental.objects.filter(status=Rental.STATUS_ACTIVE).select_related('customer'),
                  lambda r: f'#{r.pk} {r.customer.name}')]


def _open_bank_reconciliation():
    from apps.tenant.accounting.models import BankReconciliation
    return [_line('تسوية بنكية لسه مسودة', BankReconciliation.objects.filter(
        status=BankReconciliation.DRAFT).select_related('bank_account'), lambda r: r.bank_account.name)]


def _open_assets_loans():
    from apps.tenant.accounting.models import FixedAsset, Loan
    return [_line('أصل ثابت نشط (محتاج إهلاك)', FixedAsset.objects.filter(status='ACTIVE'), lambda a: a.name),
            _line('قرض لسه عليه أقساط', Loan.objects.exclude(status='FULLY_PAID'), str)]


def _open_branches():
    from apps.tenant.accounting.models import InternalTransfer
    from apps.tenant.core.models import Branch
    active = Branch.objects.filter(is_active=True)
    return [_line('فرع نشط (لازم يفضل فرع واحد)', active, lambda b: b.name) if active.count() > 1 else '',
            _line('تحويل نقدية في الطريق بين الفروع',
                  InternalTransfer.objects.filter(status=InternalTransfer.IN_TRANSIT), str)]


# --- the list -------------------------------------------------------------------------------------------------------
CORE = (
    Module('purchases', 'المشتريات', 'فواتير الشراء ومرتجعاتها.', '📥', core=True, urls=('invoicing:purchase_invoice*',)),
    Module('sales', 'المبيعات', 'فواتير البيع من المكتب والمرتجعات وسجل الفواتير.', '🧾', core=True,
           urls=('invoicing:*',)),
    Module('partners', 'العملاء والموردين', 'البيانات وكشوف الحساب وأعمار الديون والقطاعات.', '🤝', core=True,
           urls=('partners:*', 'pricing:*')),
    Module('inventory', 'الأصناف والمخازن', 'الأصناف والمخازن والتحويلات والجرد والتسويات.', '📦', core=True,
           urls=('inventory:*',)),
    Module('money', 'السندات والخزن', 'سندات القبض والصرف والخزن والبنوك والمحافظ وخدمات الدفع.', '💵', core=True,
           urls=('accounting:receipt_*', 'accounting:payment_*', 'accounting:voucher_*', 'accounting:treasury_*',
                 'accounting:bank_*', 'accounting:ewallet_*', 'accounting:expense_*', 'accounting:transfer_*',
                 'accounting:eservice_*', 'accounting:pos_machine_*', 'accounting:money_box_*',
                 'accounting:liquidity_dashboard')),
    Module('accounting', 'الحسابات والقوائم', 'شجرة الحسابات والقيود والضرايب وإقفال السنة.', '📒', core=True,
           urls=('accounting:*',)),
    Module('reports', 'التقارير', 'التقارير الشاملة والمتقدمة والقوائم المالية.', '📊', core=True,
           urls=('core:report*', 'advanced_reports:*')),
    Module('settings', 'الإعدادات', 'الشركة والمستخدمين والصلاحيات والنسخ الاحتياطي وسجل التعديلات.', '⚙️', core=True,
           urls=('core:*', 'login', 'logout', 'set_language', 'media')),
)

OPTIONAL = (
    Module('pos', 'نقطة البيع', 'شاشة الكاشير والورديات وتقفيلها وتقارير الورديات.', '🖥️',
           urls=('invoicing:pos', 'invoicing:pos_*', 'invoicing:complete_sale', 'invoicing:shift_report',
                 'invoicing:recent_transactions_api', 'invoicing:closed_shift_payment_correction',
                 'core:report_shifts', 'core:report_shift_detail*'),
           nav=('pos',), cards=('alert:stale_shifts',),
           perms=('invoicing.add_invoice', 'invoicing.correct_closed_shift_payment'), open_items=_open_pos),
    Module('quotations', 'عروض الأسعار', 'عرض سعر للعميل يتطبع ويتحوّل لفاتورة.', '📋',
           urls=('invoicing:quotation_*',), nav=('quotations',), perms=('invoicing.*_quotation',), open_items=_open_quotations),
    Module('pricelists', 'قوايم الأسعار', 'أسعار خاصة لعميل أو لقطاع (جملة، فنادق…).', '🏷️',
           urls=('pricing:pricelist_*',), nav=('pricelists',), perms=('pricing.*_pricelist',),
           open_items=_open_pricelists),
    Module('promotions', 'العروض', '«اشتري X خد Y» في فاتورة المكتب وتطبيق المندوب.', '🎁',
           urls=('pricing:promotion_*',), nav=('promotions',), perms=('pricing.*_promotion',),
           open_items=_open_promotions),
    Module('sales_reps', 'مناديب المبيعات', 'البيع من العربية بالموبايل، التحميل والتفريغ، التوريد، وقفل اليوم.', '🚚',
           urls=('invoicing:rep_*', 'invoicing:loading_*', 'invoicing:unloading_*', 'invoicing:handover_list',
                 'invoicing:van_condition_changes', 'core:rep_credit_limits', 'maintenance:commission_*'),
           nav=('sales_reps', 'loading_orders', 'unloading_orders', 'rep_handovers', 'rep_days', 'rep_app',
                'commission_rules', 'commission_report'),
           cards=('alert:loading_approve', 'alert:loading_issue', 'alert:unloading', 'alert:rep_days'),
           perms=('invoicing.*_salesrep', 'invoicing.add_repcommission', 'invoicing.set_rep_credit_limit',
                  'invoicing.view_rep_*', 'invoicing.manage_rep_routes', 'invoicing.use_rep_app',
                  'invoicing.*_loadingorder', 'invoicing.*_unloadingorder', 'invoicing.add_rep_shortage_invoice',
                  'invoicing.approve_vanconditionchange', 'invoicing.close_rep_day', 'invoicing.*_repcashhandover',
                  'maintenance.*_commission*'),
           settings=('rep_*', 'einvoice_rep_shortage'), reports=('preset:sales_by_rep', 'preset:collections_by_rep'),
           open_items=_open_reps),
    Module('cheques', 'الشيكات', 'شيكات القبض والصرف ودفاترها من الاستلام للتحصيل.', '📝',
           urls=('accounting:cheque_*',), nav=('cheques',), cards=('alert:cheques',), perms=('accounting.*cheque*',),
           reports=('source:cheques',), open_items=_open_cheques),
    Module('custody', 'العهد النقدية', 'صرف عهدة لموظف وتسويتها بمصروفات ومرتجع.', '💼',
           urls=('accounting:custody_*',), nav=('custody',), perms=('accounting.*_custody',), open_items=_open_custody),
    Module('intermediaries', 'الشركات الوسيطة', 'فوري وأمان: توريد المندوب عن طريقها وتسويتها مع البنك.', '🏪',
           urls=('accounting:intermediaries',), nav=('intermediaries',), perms=('accounting.*_intermediary*',),
           open_items=_open_intermediaries),
    Module('einvoicing', 'الفاتورة الإلكترونية', 'إرسال الفواتير لمصلحة الضرايب ومتابعتها والفواتير الواردة.', '🧾',
           urls=('einvoicing:*', 'core:report_einvoicing'),
           nav=('einvoice_approval', 'einvoice_history', 'received_documents', 'egs_codes', 'tax_settings'),
           cards=('alert:einvoice_waiting', 'alert:einvoice_problems'), perms=('einvoicing.*',),
           open_items=_open_einvoices),
    Module('hr_payroll', 'الموظفين والمرتبات', 'ملفات الموظفين والإجازات والسلف ومسير الرواتب.', '👥',
           urls=('hr:payroll_*', 'hr:loan_*', 'hr:employee_*', 'hr:end_of_service', 'hr:leave_list', 'hr:my_portal'),
           nav=('hr_employees', 'hr_leaves', 'hr_loans', 'hr_payroll', 'hr_my_portal'),
           cards=('alert:employee_documents', 'alert:leaves', 'alert:loan_requests'),
           perms=('hr.*_employeeprofile', 'hr.change_department', 'hr.add_endofservice', 'hr.*loan*', 'hr.*payroll*',
                  'hr.*leave*'), open_items=_open_payroll),
    Module('attendance', 'الحضور والانصراف', 'تسجيل الحضور واستيراد جهاز البصمة وتقريره.', '⏰',
           urls=('hr:attendance_*', 'hr:api_attendance_check', 'hr:my_portal'),
           nav=('hr_attendance', 'hr_attendance_manage', 'hr_attendance_import', 'hr_attendance_report', 'hr_my_portal'),
           perms=('hr.*_attendance',), open_items=_open_attendance),
    Module('purchase_orders', 'أوامر الشراء', 'طلب من المورد (أو من اقتراح النواقص) قبل فاتورة الشراء.', '📦',
           urls=('invoicing:purchase_order_*',), nav=('purchase_orders',), perms=('invoicing.*_purchaseorder',),
           open_items=_open_purchase_orders),
    Module('damaged', 'التالف والإعدام', 'مخازن التوالف ومحاضر الإعدام وبيع الخردة.', '🗑️',
           urls=('inventory:damaged_aging', 'inventory:disposal_*', 'inventory:scrap_sale_*'), nav=('damaged_goods',),
           perms=('inventory.view_damageddisposal', 'inventory.dispose_damaged', 'inventory.sell_damaged'),
           open_items=_open_damaged),
    Module('maintenance', 'الصيانة', 'تذاكر الصيانة وقطع الغيار والتسليم وعمولات الفنيين.', '🔧',
           urls=('maintenance:*',), nav=('maintenance_tickets', 'commission_rules', 'commission_report'),
           perms=('maintenance.*',), open_items=_open_maintenance),
    Module('rentals', 'تأجير المعدات', 'المعدات وعقود الإيجار والإرجاع وتقاريرها.', '🚜', urls=('rentals:*',),
           nav=('rentals_equipment', 'rentals_contracts', 'rentals_reports'), perms=('rentals.*',),
           open_items=_open_rentals),
    Module('bank_reconciliation', 'التسوية البنكية', 'مطابقة كشف البنك بحركة الحساب.', '🏦',
           urls=('accounting:bank_reconciliation_*',), nav=('bank_reconciliation',),
           perms=('accounting.*_bankreconciliation',), open_items=_open_bank_reconciliation),
    Module('fixed_assets_loans', 'الأصول الثابتة والقروض', 'تسجيل الأصول وإهلاكها، والقروض وأقساطها.', '🏗️',
           urls=('accounting:fixed_asset_*', 'accounting:loan_*', 'core:report_fixed_assets', 'core:report_loans'),
           perms=('accounting.*_fixedasset', 'accounting.*_loan', 'accounting.revert_loaninstallment'),
           open_items=_open_assets_loans),
    Module('multi_branch', 'الفروع المتعددة', 'أكتر من فرع: إضافة الفروع والتحويل بينها.', '🏢',
           urls=('core:branch_create', 'core:branch_delete'), nav=('branches',), cards=('page:core:branch_list',),
           perms=('core.add_branch', 'core.delete_branch'), open_items=_open_branches),
)

MODULES = {m.key: m for m in CORE + OPTIONAL}
OPTIONAL_KEYS = tuple(m.key for m in OPTIONAL)


@lru_cache(maxsize=None)
def owners(kind, name):
    """The optional modules owning ``name`` — () = it belongs to a core one. ``kind``: urls, nav, cards, perms,
    settings, reports."""
    return tuple(m.key for m in OPTIONAL if any(fnmatchcase(name, p) for p in getattr(m, kind)))


def core_owner(url_name):
    """The core module of a url no optional module owns — None = a url nobody registered."""
    return next((m.key for m in CORE if any(fnmatchcase(url_name, p) for p in m.urls)), None)


# --- the state ------------------------------------------------------------------------------------------------------
# per schema, inside one request (core.middleware.ModuleMiddleware opens and drops it); outside a request: always read
_request_state = ContextVar('company_modules', default=None)


def begin_request():
    return _request_state.set({})


def end_request(token):
    _request_state.reset(token)


def entitled(key):
    """Does the company's licence include the module? No licences yet: everything."""
    return True


def company_state():
    """SimpleNamespace(activity, enabled): ``enabled`` a frozenset of optional keys; ``activity`` '' = the company
    has not chosen yet (everything is open till it does)."""
    from django.db import connection
    from .models import CompanySetup
    schema = getattr(connection, 'schema_name', None)
    if schema == 'public':
        return SimpleNamespace(activity='', enabled=frozenset(OPTIONAL_KEYS))
    cache = _request_state.get()
    if cache is not None and schema in cache:
        return cache[schema]
    row = CompanySetup.objects.filter(pk=1).values_list('activity', 'enabled_modules').first()
    activity, keys = row if row else ('', None)
    state = SimpleNamespace(activity=activity or '',
                            enabled=frozenset(OPTIONAL_KEYS if not activity else keys or ()))
    if cache is not None:
        cache[schema] = state
    return state


def forget():
    """Drop what this request remembers (after a change)."""
    from django.db import connection
    cache = _request_state.get()
    if cache is not None:
        cache.pop(getattr(connection, 'schema_name', None), None)


def module_enabled(key):
    module = MODULES[key]
    return module.core or (key in company_state().enabled and entitled(key))


def is_open(kind, name):
    """Is something (a url, a link, a card, a permission, a settings field, a report) shown: no optional module owns
    it, or one of its owners is on."""
    keys = owners(kind, name)
    return not keys or any(module_enabled(k) for k in keys)


def url_open(url_name):
    return is_open('urls', url_name)


def require_module(key, message=''):
    """Refuse (ValidationError) what belongs to a switched-off module — for forms and services."""
    if not module_enabled(key):
        raise ValidationError(message or f'«{MODULES[key].name}» مش مفعّلة — فعّلها من الإعدادات ← النشاط والمميزات.')


class _Flags:
    """{% if modules_on.cheques %} in the templates."""

    def __getitem__(self, key):
        return module_enabled(key)


modules_on = _Flags()


# --- changing it ----------------------------------------------------------------------------------------------------
class ModuleInUse(ValidationError):
    """Switching off a module with open work; ``blocked``: {key: [what is open]}."""

    def __init__(self, blocked):
        self.blocked = blocked
        super().__init__([f'«{MODULES[k].name}» مش هينفع تتقفل: ' + ' — '.join(v) for k, v in blocked.items()])


def preview(keys):
    """What switching to ``keys`` does: {'opens': [Module], 'closes': [Module], 'blocked': {key: [open work]}}."""
    now, then = company_state().enabled, frozenset(keys)
    closes = [m for m in OPTIONAL if m.key in now - then]
    blocked = {}
    for m in closes:
        still_open = m.can_disable()
        if still_open:
            blocked[m.key] = still_open
    return {'opens': [m for m in OPTIONAL if m.key in then - now], 'closes': closes, 'blocked': blocked}


def set_modules(activity, keys, user=None, request=None, keep_blocked=False):
    """Save the company's activity and its modules, audited (who, when, from what to what). A module with open work
    stops the save (ModuleInUse) — or stays on with ``keep_blocked`` (a change of activity). Returns the preview."""
    from django.db import transaction
    from . import audit
    from .activity_presets import PRESETS
    from .models import CompanySetup
    if activity not in PRESETS or set(keys) - set(OPTIONAL_KEYS):
        raise ValidationError('نشاط أو وحدة مش معروفة.')
    try:
        with transaction.atomic():
            CompanySetup.objects.get_or_create(pk=1)
            setup = CompanySetup.objects.select_for_update().get(pk=1)
            forget()
            change = preview(keys)
            refused = [m.name for m in change['opens'] if not entitled(m.key)]
            if refused:
                raise ValidationError('الترخيص بتاعك مش شامل: ' + '، '.join(refused))
            if change['blocked'] and not keep_blocked:
                raise ModuleInUse(change['blocked'])
            old_activity = setup.activity
            setup.activity = activity
            setup.enabled_modules = [k for k in OPTIONAL_KEYS if k in keys or k in change['blocked']]
            setup.save()
            changes = {}
            if old_activity != activity:
                old = PRESETS.get(old_activity)
                changes['النشاط'] = [old.name if old else None, PRESETS[activity].name]
            changes.update({m.name: ['مقفولة', 'مفعّلة'] for m in change['opens']})
            changes.update({m.name: ['مفعّلة', 'مقفولة'] for m in change['closes'] if m.key not in change['blocked']})
            if changes:
                audit._write('UPDATE', setup, changes=changes, user=user, request=request)
    finally:
        forget()
    return change
