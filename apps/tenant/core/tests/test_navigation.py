"""القايمة الجانبية (core.navigation): كل url name موجود، مفيش لينك من القايمة القديمة اختفى، الترتيب زي المطلوب،
والظهور بالصلاحيات (والقسم الفاضي بيختفي، والقسم بتاع الصفحة الحالية مفتوح)."""
from django.contrib.auth.models import Permission
from django.test import RequestFactory, TestCase
from django.urls import resolve, reverse

from apps.tenant.core import navigation
from apps.tenant.core.tests.factories import build_world, login, make_user

# the old sidebar (base.html before core.navigation) — every one of them must still be there
OLD_LINKS = {
    'accounting:account_mapping', 'accounting:accounting_dashboard', 'accounting:bank_reconciliation_list',
    'accounting:custody_list', 'accounting:fiscal_years', 'accounting:intermediaries', 'accounting:liquidity_dashboard',
    'accounting:tax_settlement', 'advanced_reports:index', 'core:admin_dashboard', 'core:audit_log',
    'core:branch_list', 'core:main_screen', 'core:reports_index', 'core:user_list', 'einvoicing:egs_codes',
    'einvoicing:invoice_approval_list', 'einvoicing:invoice_history', 'einvoicing:received_documents',
    'einvoicing:tax_settings', 'hr:attendance_dashboard', 'hr:attendance_manage', 'hr:attendance_report',
    'hr:employee_list', 'hr:leave_list', 'hr:loan_list', 'hr:my_portal', 'hr:payroll_list', 'inventory:dashboard',
    'invoicing:handover_list', 'invoicing:loading_list', 'invoicing:pos', 'invoicing:purchase_invoice',
    'invoicing:purchase_invoice_list', 'invoicing:purchase_order_list', 'invoicing:quotation_list',
    'invoicing:rep_app_home', 'invoicing:rep_list', 'invoicing:sales_invoice_list', 'invoicing:unloading_list',
    'maintenance:commission_report', 'maintenance:commission_rules', 'maintenance:ticket_list', 'partners:dashboard',
    'pricing:pricelist_list', 'pricing:promotion_list', 'rentals:equipment_list', 'rentals:rental_list',
    'rentals:rental_reports',
    'accounting:eservice_dashboard',              # was the plain path /accounting/eservice/dashboard/
}
ORDER = ['الرئيسية', 'المبيعات', 'العملاء والموردين', 'الخزينة والتحصيل', 'المندوبين', 'المخزون', 'المشتريات',
         'الفاتورة الإلكترونية', 'التقارير', 'الصيانة', 'تأجير المعدات', 'شؤون الموظفين', 'المحاسبة',
         'الإدارة والإعدادات']


class NavigationTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def titles_for(self, user, path='/'):          # also used by ScreenPermissionTests
        from apps.tenant.core.decorators import is_admin_user
        from apps.tenant.core.models import SystemSetting
        from apps.tenant.core.nav import build_sidebar_nav
        user = type(user).objects.get(pk=user.pk)                          # fresh permissions
        request = RequestFactory().get(path)
        request.user = user
        request.resolver_match = resolve(path)
        is_admin = is_admin_user(user)
        return navigation.sidebar(request, build_sidebar_nav(user, SystemSetting.get_settings(), is_admin), is_admin)

    def test_every_link_resolves_and_none_of_the_old_ones_is_gone(self):
        names = navigation.all_url_names()
        for name in names:
            reverse(name)                                                    # never raises
        self.assertTrue(OLD_LINKS <= set(names), OLD_LINKS - set(names))
        self.assertEqual([s.title for s in navigation.SECTIONS], ORDER)

    def test_the_admin_sees_everything(self):
        sections = self.titles_for(self.w.admin)
        self.assertEqual([s['title'] for s in sections], ORDER)
        self.assertEqual(sum(len(s['items']) for s in sections), sum(len(s.items) for s in navigation.SECTIONS))

    def test_the_accountant_never_sees_the_administration(self):
        from apps.tenant.core.forms import save_user_permissions
        from apps.tenant.core.permission_catalog import role_defaults_ids
        accountant = make_user(role='ACCOUNTANT', branch=self.w.branch)
        save_user_permissions(accountant, 'ACCOUNTANT',
                              Permission.objects.filter(id__in=role_defaults_ids()['ACCOUNTANT']))
        titles = [s['title'] for s in self.titles_for(accountant)]
        self.assertNotIn('الإدارة والإعدادات', titles)
        self.assertNotIn('الفاتورة الإلكترونية', titles)
        self.assertIn('المحاسبة', titles)

    def test_a_section_with_nothing_shown_is_not_drawn_and_the_current_one_is_open(self):
        from apps.tenant.core.forms import save_user_permissions
        from apps.tenant.core.permission_catalog import role_defaults_ids
        cashier = make_user(role='CASHIER', branch=self.w.branch)
        save_user_permissions(cashier, 'CASHIER', Permission.objects.filter(id__in=role_defaults_ids()['CASHIER']))
        sections = self.titles_for(cashier, reverse('invoicing:pos'))
        titles = [s['title'] for s in sections]
        self.assertEqual(titles[:2], ['الرئيسية', 'المبيعات'])
        for hidden in ('الإدارة والإعدادات', 'الفاتورة الإلكترونية', 'التقارير'):
            self.assertNotIn(hidden, titles)
        home = sections[0]
        self.assertTrue(home['open'])
        self.assertEqual([i['label'] for i in home['items'] if i['active']], ['نقطة البيع'])
        self.assertEqual(sum(i['active'] for s in sections for i in s['items']), 1)   # one item lit

    def test_the_page_draws_the_sidebar(self):
        login(self.client, self.w.admin)
        page = self.client.get(reverse('core:main_screen'))
        self.assertContains(page, 'nav-group-toggle')
        self.assertContains(page, 'الخزينة والتحصيل')
        self.assertContains(page, reverse('accounting:cheque_list'))


class ScreenPermissionTests(TestCase):
    """Every link shows only when its screen opens for the user — none leads to «مالكش صلاحية»."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def visible(self, user):
        return {s['title']: [i['label'] for i in s['items']] for s in NavigationTests.titles_for(self, user)}

    def test_a_pos_cashier_sees_only_what_opens_for_him(self):
        cashier = make_user(role='CASHIER', branch=self.w.branch,
                            perms=('invoicing.view_invoice', 'invoicing.add_invoice'))
        self.assertEqual(self.visible(cashier), {
            'الرئيسية': ['لوحة التحكم', 'نقطة البيع'],
            'المبيعات': ['فواتير المبيعات'],               # the same permission as the POS (view_invoice)
            'المشتريات': ['فواتير المشتريات'],
            'شؤون الموظفين': ['الحضور والانصراف', 'صفحتي'],   # every employee's own
        })

    def test_every_link_shown_really_opens(self):
        from apps.tenant.core.forms import save_user_permissions
        from apps.tenant.core.permission_catalog import role_defaults_ids
        for role in ('CASHIER', 'ACCOUNTANT', 'INVENTORY', 'SALES_REP'):
            user = make_user(role=role, branch=self.w.branch)
            save_user_permissions(user, role, Permission.objects.filter(id__in=role_defaults_ids()[role]))
            login(self.client, user)
            for section in NavigationTests.titles_for(self, user):
                for item in section['items']:
                    r = self.client.get(item['href'])
                    refused = r.status_code in (302, 403) and 'login' not in r.get('Location', '') and \
                        r.get('Location', '') in (reverse('core:main_screen'), '/')
                    self.assertFalse(refused, f'{role}: «{item["label"]}» → {r.status_code} {r.get("Location")}')


class HidingFromTheSettingsTests(TestCase):
    """Every sidebar link has its «إظهار / إخفاء» in the settings (the newer ones too), on cards as the sidebar."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        login(self.client, self.w.admin)

    def test_every_setting_is_on_the_settings_page_once_and_every_link_has_one(self):
        from apps.tenant.core.models import SystemSetting
        from apps.tenant.core.nav import NAV_ITEMS
        fields = [f.name for f in SystemSetting._meta.fields if f.name.startswith('show_nav_')]
        page = self.client.get(reverse('core:system_settings')).content.decode()
        for name in fields:
            self.assertEqual(page.count(f'name="{name}"'), 2, name)            # إظهار + إخفاء, once
        for section in navigation.SECTIONS:
            for item in section.items:
                self.assertTrue(item.nav and NAV_ITEMS[item.nav][0], f'«{item.label}» has no setting')

    def test_hiding_a_newer_link_hides_it(self):
        from apps.tenant.core.tests.factories import system_settings
        sidebar = lambda: self.client.get(reverse('core:main_screen')).content.decode().split('<aside')[1].split('</aside>')[0]  # noqa: E731
        self.assertIn(reverse('accounting:cheque_list'), sidebar())
        system_settings(show_nav_cheques=False, show_nav_products=False)
        html = sidebar()
        self.assertNotIn(f'href="{reverse("accounting:cheque_list")}"', html)
        self.assertNotIn(f'href="{reverse("inventory:product_list")}"', html)
        self.assertIn(f'href="{reverse("accounting:receipt_list")}"', html)           # its neighbours stay
