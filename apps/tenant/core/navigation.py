"""The sidebar — the one place its sections and links are written (a new screen is added here only). The template
templates/partials/sidebar.html draws it; base.html includes it.

Each item shows only when its screen opens for the user (no link leads to «مالكش صلاحية»):
- ``nav``: a key of core.nav.NAV_ITEMS — the old rules (the «show in the sidebar» setting, admin-only items);
- its module is on (core.modules);
- and ``perm``: the screen's own permission, or ``check``: its own access function; an admin opens every screen.
A section with no item shown is not drawn. The section holding the current page is open; the others are closed
until the user opens them (the browser remembers which — localStorage); a search box finds any link by name.

The order is the way the work flows: the home → selling (the office, the reps) → buying → the stock → the people
sold to and bought from → the cash → the books and the tax authority → the reports → the side lines (maintenance,
rentals) → the staff → the administration. Inside a section: the section's dashboard, then the «new document»
links (``action``: drawn as a button-like row), then the lists, the settings-like screens last.

Icons: every section has its own; inside a section no two links share one (a «new document» link is always «+»);
a section's dashboard carries the section's icon.

``active``: which pages light the item up — 'app:name' exact, 'app:prefix*' a prefix, 'app:*' the whole app (used
only when no more precise item matches)."""
from dataclasses import dataclass, field

from django.urls import reverse

from .modules import url_open


@dataclass(frozen=True)
class Item:
    label: str
    url: str                              # a url name ('app:name')
    icon: str
    nav: str = ''                         # core.nav.NAV_ITEMS key: its old visibility rule
    perm: str = ''                        # the screen's own permission (its decorator / permission_required)
    check: str = ''                       # the screen's own access check: 'module.function(user)'
    admin: bool = False
    action: bool = False                  # opens a new document («فاتورة جديدة»): drawn as a button-like row
    active: tuple = ()                    # patterns (see the module docstring); default: the item's own url


@dataclass(frozen=True)
class Section:
    key: str
    title: str
    icon: str
    items: tuple = field(default_factory=tuple)


NEW = '+'                                 # the icon of every «new document» link


SECTIONS = (
    Section('home', 'الرئيسية', '🏠', (
        Item('لوحة التحكم', 'core:main_screen', '⚡', nav='dashboard'),
        Item('نقطة البيع', 'invoicing:pos', '🖥️', nav='pos', perm='invoicing.view_invoice'),
    )),
    Section('sales', 'المبيعات', '🛍️', (
        Item('فاتورة مبيعات جديدة', 'invoicing:office_sale_create', NEW, nav='office_sale', perm='invoicing.add_office_sale',
             action=True, active=('invoicing:office_sale*',)),
        Item('فواتير المبيعات', 'invoicing:sales_invoice_list', '📄', nav='sales_invoices', perm='invoicing.view_invoice'),
        Item('عروض الأسعار', 'invoicing:quotation_list', '📋', nav='quotations', perm='invoicing.view_quotation', active=('invoicing:quotation*',)),
        Item('قوائم الأسعار', 'pricing:pricelist_list', '💲', nav='pricelists', perm='pricing.view_pricelist', active=('pricing:pricelist*',)),
        Item('العروض', 'pricing:promotion_list', '🎁', nav='promotions', perm='pricing.view_promotion', active=('pricing:promotion*',)),
    )),
    Section('reps', 'المندوبين', '🚚', (
        Item('مناديب المبيعات', 'invoicing:rep_list', '🚐', nav='sales_reps', perm='invoicing.view_salesrep',
             active=('invoicing:rep_list', 'invoicing:rep_detail')),
        Item('واجهة المندوب', 'invoicing:rep_app_home', '📱', nav='rep_app', active=('invoicing:rep_app*',)),
        Item('طلبات التحميل', 'invoicing:loading_list', '⬆️', nav='loading_orders', perm='invoicing.view_loadingorder', active=('invoicing:loading*',)),
        Item('طلبات التفريغ', 'invoicing:unloading_list', '⬇️', nav='unloading_orders', perm='invoicing.view_unloadingorder',
             active=('invoicing:unloading*',)),
        Item('توريدات المناديب', 'invoicing:handover_list', '💰', nav='rep_handovers', perm='invoicing.view_repcashhandover'),
        Item('يوميات المناديب', 'invoicing:rep_days', '📆', nav='rep_days', perm='invoicing.close_rep_day',
             active=('invoicing:rep_days', 'invoicing:rep_day_*')),
    )),
    Section('purchases', 'المشتريات', '🛒', (
        Item('فاتورة مشتريات جديدة', 'invoicing:purchase_invoice', NEW, nav='create_purchase', perm='invoicing.add_purchase_invoice',
             action=True),
        Item('فواتير المشتريات', 'invoicing:purchase_invoice_list', '📃', nav='purchase_invoices', perm='invoicing.view_invoice'),
        Item('أوامر الشراء', 'invoicing:purchase_order_list', '📝', nav='purchase_orders', perm='invoicing.view_purchaseorder',
             active=('invoicing:purchase_order*',)),
    )),
    Section('inventory', 'المخزون', '📦', (
        Item('لوحة المخزون', 'inventory:dashboard', '📦', nav='inventory_dashboard', check='apps.tenant.inventory.dashboard_views._can_view', active=('inventory:*',)),
        Item('الأصناف', 'inventory:product_list', '🏷️', nav='products', perm='inventory.view_product', active=('inventory:product*',)),
        Item('التحويلات', 'inventory:stock_transfer_list', '🔁', nav='stock_transfers', perm='inventory.view_inventorybatch',
             active=('inventory:stock_transfer*', 'inventory:transfer_stock')),
        Item('الجرد', 'inventory:stocktake', '🧮', nav='stocktake', perm='inventory.perform_stocktake', active=('inventory:stocktake*',)),
        Item('التسويات', 'inventory:adjustment_list', '⚖️', nav='adjustments', perm='inventory.view_stockadjustment',
             active=('inventory:adjustment*',)),
        Item('التالف', 'inventory:damaged_aging', '🗑️', nav='damaged_goods', perm='inventory.view_damageddisposal',
             active=('inventory:damaged_aging', 'inventory:disposal*', 'inventory:scrap_sale*')),
    )),
    Section('partners', 'العملاء والموردين', '🤝', (
        Item('لوحة الشركاء', 'partners:dashboard', '🤝', nav='partners_dashboard', check='apps.tenant.partners.dashboard_views._can_view', active=('partners:*',)),
        Item('العملاء', 'partners:customer_list', '👥', nav='customers', perm='partners.view_partner'),
        Item('الموردين', 'partners:supplier_list', '🚛', nav='suppliers', perm='partners.view_partner'),
        Item('أعمار الديون', 'partners:aging_report', '⏳', nav='aging', perm='partners.view_partner'),
    )),
    Section('money', 'الخزينة والتحصيل', '💵', (
        Item('سند قبض جديد', 'accounting:receipt_create', NEW, nav='receipt_create', perm='accounting.add_voucher', action=True),
        Item('سند صرف جديد', 'accounting:payment_create', NEW, nav='payment_create', perm='accounting.add_voucher', action=True),
        Item('السندات', 'accounting:receipt_list', '🧾', nav='vouchers', perm='accounting.view_voucher',
             active=('accounting:receipt_list', 'accounting:payment_list', 'accounting:voucher*')),
        Item('الشيكات', 'accounting:cheque_list', '🖊️', nav='cheques', perm='accounting.view_cheque', active=('accounting:cheque*',)),
        Item('الخزن والبنوك والمحافظ', 'accounting:treasury_list', '🏦', nav='treasuries', perm='accounting.view_treasury',
             active=('accounting:treasury*', 'accounting:bank_list', 'accounting:bank_create', 'accounting:bank_update',
                     'accounting:ewallet*')),
        Item('تسويات معلّقة', 'accounting:pending_settlements', '🧩', nav='pending_settlements',
             perm='accounting.change_voucher'),
        Item('العهد النقدية', 'accounting:custody_list', '💼', nav='custody', perm='accounting.view_custody', active=('accounting:custody*',)),
        Item('خدمات الدفع', 'accounting:eservice_dashboard', '💳', nav='eservices', check='apps.tenant.accounting.eservice_dashboard_views._can_view',
             active=('accounting:eservice*', 'accounting:pos_machine*')),
        Item('الشركات الوسيطة', 'accounting:intermediaries', '🏪', nav='intermediaries', perm='accounting.view_intermediarycompany'),
        Item('إدارة السيولة', 'accounting:liquidity_dashboard', '💧', nav='liquidity_dashboard', check='apps.tenant.accounting.liquidity_views._can_view'),
    )),
    Section('accounting', 'المحاسبة', '📒', (
        Item('لوحة المحاسبة', 'accounting:accounting_dashboard', '📒', nav='accounting_dashboard', check='apps.tenant.accounting.accounting_dashboard_views._can_view',
             active=('accounting:*',)),
        Item('دليل الحسابات', 'accounting:chart_of_accounts', '🌳', nav='chart_of_accounts', perm='accounting.view_account',
             active=('accounting:chart_of_accounts', 'accounting:account_*')),
        Item('القيود', 'accounting:journal_list', '📓', nav='journals', perm='accounting.view_journalentry',
             active=('accounting:journal*',)),
        Item('التسوية البنكية', 'accounting:bank_reconciliation_list', '✅', nav='bank_reconciliation', perm='accounting.view_bankreconciliation',
             active=('accounting:bank_reconciliation*',)),
        Item('التسوية الضريبية', 'accounting:tax_settlement', '🏛️', nav='tax_settlement', perm='accounting.view_taxsettlement'),
        Item('ربط الحسابات', 'accounting:account_mapping', '🔗', nav='account_mapping', perm='accounting.change_accountmapping'),
        Item('إقفال السنة المالية', 'accounting:fiscal_years', '📕', nav='fiscal_years', perm='accounting.view_fiscalyearclose'),
    )),
    Section('einvoice', 'الفاتورة الإلكترونية', '📡', (
        Item('إرسال للتوقيع', 'einvoicing:invoice_approval_list', '✍️', nav='einvoice_approval', perm='einvoicing.view_einvoicelog'),
        Item('سجل الفواتير المرسلة', 'einvoicing:invoice_history', '📖', nav='einvoice_history', perm='einvoicing.view_einvoicelog'),
        Item('الفواتير الواردة', 'einvoicing:received_documents', '📨', nav='received_documents', perm='einvoicing.view_einvoicelog'),
        Item('تسجيل أكواد الأصناف', 'einvoicing:egs_codes', '🔖', nav='egs_codes', perm='einvoicing.manage_egs_codes'),
    )),
    Section('reports', 'التقارير', '📊', (
        Item('التقارير المتقدمة', 'advanced_reports:index', '📊', nav='advanced_reports_link', check='apps.tenant.advanced_reports.views.can_open_section', active=('advanced_reports:*',)),
        Item('القوائم المالية', 'advanced_reports:statements', '📘', nav='statements', perm='core.view_accounting_reports',
             active=('advanced_reports:statements*',)),
        Item('التقارير الشاملة (القديمة)', 'core:reports_index', '🗂️', nav='reports'),
    )),
    Section('maintenance', 'الصيانة', '🔧', (
        Item('تذاكر الصيانة', 'maintenance:ticket_list', '🎫', nav='maintenance_tickets', perm='maintenance.view_maintenanceticket', active=('maintenance:*',)),
    )),
    Section('rentals', 'تأجير المعدات', '🚜', (
        Item('المعدات', 'rentals:equipment_list', '🛠️', nav='rentals_equipment', perm='rentals.view_equipment', active=('rentals:equipment*',)),
        Item('عقود الإيجار', 'rentals:rental_list', '📜', nav='rentals_contracts', perm='rentals.view_rental', active=('rentals:*',)),
        Item('تقارير الإيجارات', 'rentals:rental_reports', '📊', nav='rentals_reports', perm='rentals.view_rental'),
    )),
    Section('hr', 'شؤون الموظفين', '👔', (
        Item('الموظفين', 'hr:employee_list', '📇', nav='hr_employees', perm='hr.view_employeeprofile',
             active=('hr:employee_list', 'hr:employee_file', 'hr:end_of_service')),
        Item('الحضور والانصراف', 'hr:attendance_dashboard', '⏰', nav='hr_attendance', check='apps.tenant.core.nav._has_employee_profile'),
        Item('إدخال الحضور اليدوي', 'hr:attendance_manage', '⌨️', nav='hr_attendance_manage', perm='hr.change_attendance'),
        Item('استيراد من جهاز البصمة', 'hr:attendance_import', '🖐️', nav='hr_attendance_import', perm='hr.change_attendance',
             active=('hr:attendance_import*',)),
        Item('الإجازات', 'hr:leave_list', '🌴', nav='hr_leaves', perm='hr.view_leaverequest'),
        Item('سلف الموظفين', 'hr:loan_list', '🤲', nav='hr_loans', perm='hr.view_employeeloan'),
        Item('مسير الرواتب', 'hr:payroll_list', '💸', nav='hr_payroll', perm='hr.view_payroll', active=('hr:payroll*',)),
        # the cashiers' sales commissions (maintenance.commission_*): with the payroll, where they are paid
        Item('قواعد العمولات', 'maintenance:commission_rules', '📏', nav='commission_rules', perm='maintenance.view_commissionrule'),
        Item('تقرير العمولات', 'maintenance:commission_report', '💹', nav='commission_report', perm='maintenance.view_commissionrecord'),
        Item('تقرير الحضور والرواتب', 'hr:attendance_report', '📊', nav='hr_attendance_report', perm='hr.view_attendance'),
        Item('صفحتي', 'hr:my_portal', '🙋', nav='hr_my_portal'),
    )),
    Section('admin', 'الإدارة والإعدادات', '⚙️', (
        Item('لوحة المدير', 'core:admin_dashboard', '📈', nav='admin_dashboard'),
        Item('الفروع والكيانات', 'core:branch_list', '🏢', nav='branches', active=('core:branch*',)),
        Item('المستخدمين', 'core:user_list', '👤', nav='users', active=('core:user*',)),
        Item('أسباب الحركات', 'core:reason_list', '🗒️', nav='reasons', perm='core.view_reasoncode'),
        Item('إعدادات الضرائب', 'einvoicing:tax_settings', '🔐', nav='tax_settings', perm='einvoicing.change_taxintegrationsettings'),
        Item('سجل التعديلات', 'core:audit_log', '🕵️', nav='audit_log', perm='core.view_auditlog'),
    )),
)


def all_url_names():
    return [item.url for section in SECTIONS for item in section.items]


def _check(path):
    from importlib import import_module
    module, _, name = path.rpartition('.')
    return getattr(import_module(module), name)


def _visible(item, nav, user, is_admin):
    """The old rule (``nav``: the setting, admin-only items) AND the screen's own access: the link shows only when
    the screen opens for the user — an admin opens every screen (custom_permission_required)."""
    if item.nav and not nav.get(f'item_{item.nav}'):
        return False
    if not url_open(item.url):                        # its module is switched off (core.modules)
        return False
    if item.admin and not is_admin:
        return False
    if item.check and not _check(item.check)(user):
        return False
    return is_admin or not item.perm or user.has_perm(item.perm)


def _matches(pattern, current):
    if pattern.endswith('*'):
        return current.startswith(pattern[:-1])
    return current == pattern


def sidebar(request, nav, is_admin):
    """[{'key', 'title', 'icon', 'open', 'items': [{'label', 'href', 'icon', 'action', 'active'}]}] — what this
    user sees."""
    user = request.user
    match = getattr(request, 'resolver_match', None)
    current = f'{match.namespace}:{match.url_name}' if match and match.url_name else ''
    sections = []
    for section in SECTIONS:
        items = []
        for item in section.items:
            if not _visible(item, nav, user, is_admin):
                continue
            patterns = item.active or (item.url,)
            exact = any(_matches(p, current) for p in patterns if not p.endswith(':*'))
            wide = any(_matches(p, current) for p in patterns if p.endswith(':*'))
            items.append({'label': item.label, 'href': reverse(item.url), 'icon': item.icon, 'action': item.action,
                          'exact': exact, 'wide': wide})
        if items:
            sections.append({'key': section.key, 'title': section.title, 'icon': section.icon, 'items': items})
    # one item lights up: a precise match first; an app-wide one only when nothing precise does
    lit = next((i for s in sections for i in s['items'] if i['exact']), None) or \
        next((i for s in sections for i in s['items'] if i['wide']), None)
    for s in sections:
        for i in s['items']:
            i['active'] = i is lit
        s['open'] = any(i['active'] for i in s['items'])
    return sections
