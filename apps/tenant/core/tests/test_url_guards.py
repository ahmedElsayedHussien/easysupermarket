"""Guard: every page of apps/tenant is closed to a visitor who is not logged in.

Walks every URL pattern of the tenant site (config.urls) whose view lives in apps/tenant, fills the path converters
(<int:…> = 1, <str:…> = 'x', …) and requests it anonymously. A page must answer with a redirect that ends on the
login page, or 401 / 403. A 405 (POST only) is tried again as a POST. Anything else — a 200, or a 404 / 500 meaning
the view ran before any check — fails, except the explicit OPEN list below. This replaces checking by hand that a
helper inserted above a view did not steal its decorators."""
import re
import uuid

from django.conf import settings
from django.test import TestCase
from django.urls import URLPattern, URLResolver, get_resolver

from apps.tenant.core.tests.factories import build_world

# pages that are meant to be open without logging in (url name or path)
OPEN = {
    'login', 'logout', 'pwa_manifest', 'pwa_sw',
}

CONVERTERS = {'int': '1', 'str': 'x', 'slug': 'x', 'path': 'x', 'uuid': str(uuid.uuid4())}


def tenant_pages():
    """(path, name, view module) of every non-regex URL pattern whose view is in apps/tenant."""
    out = []

    def walk(patterns, prefix, ns):
        for p in patterns:
            if isinstance(p, URLResolver):
                walk(p.url_patterns, prefix + str(p.pattern), (ns + ':' if ns else '') + (p.namespace or '') if
                     p.namespace else ns)
            elif isinstance(p, URLPattern):
                route = prefix + str(p.pattern)
                if '^' in route or '(?' in route:                 # regex patterns: favicon / static helpers
                    continue
                view = p.callback
                module = getattr(view, '__module__', '') or ''
                if hasattr(view, 'view_class'):
                    module = view.view_class.__module__
                if not module.startswith('apps.tenant'):
                    continue
                path = '/' + re.sub(r'<(?:(\w+):)?\w+>', lambda m: CONVERTERS.get(m.group(1) or 'str', 'x'), route)
                out.append((path, p.name or '', module))

    walk(get_resolver('config.urls').url_patterns, '', '')
    return out


class AnonymousIsShutOutTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def verdict(self, path, method='get'):
        r = getattr(self.client, method)(path, follow=True)
        chain = [url for url, _ in r.redirect_chain]
        if r.status_code in (401, 403):
            return 'ok'
        if chain and r.request['PATH_INFO'].startswith(settings.LOGIN_URL):
            return 'ok'
        if r.status_code == 405 and method == 'get':
            return self.verdict(path, 'post')
        return f'{method.upper()} {r.status_code} (redirects: {chain})'

    def test_no_tenant_page_opens_without_logging_in(self):
        pages = tenant_pages()
        self.assertGreater(len(pages), 100)                       # really walking the site
        leaks = []
        for path, name, module in pages:
            if name in OPEN or path in OPEN:
                continue
            v = self.verdict(path)
            if v != 'ok':
                leaks.append(f'{path} [{name}] {module}: {v}')
        self.assertEqual(leaks, [], 'open without logging in:\n' + '\n'.join(leaks))


# pages open to ANY logged-in user, each with its reason
OPEN_TO_ANY_USER = {
    'main_screen': 'الرئيسية — محتواها (الأرقام، التنبيهات، الاختصارات) بيتفلتر بصلاحيات المستخدم',
    'alerts_api': 'تنبيهات الجرس — نفس تنبيهات الرئيسية، بتتفلتر بالصلاحيات',
    'reports_index': 'فهرس التقارير — هيكل تابات بس، وكل تقرير بيشيّك صلاحيته بنفسه',
    'my_portal': '«بوابتي» — بيانات الموظف نفسه (طلبات الإجازة والسلف ومستنداته)',
    'attendance_dashboard': 'الحضور — تسجيل حضور الموظف نفسه',
    'api_attendance_check': 'تسجيل الحضور بالموقع — للموظف نفسه',
    'shift_report': 'تقرير ورديتي — فواتير المستخدم نفسه النهارده بس (cashier=request.user)',
}

# open to any logged-in user TODAY but meant to be closed (agreed map; next commit closes them) — kept here so the
# test stays green and any NEW page opened without a permission still fails
PENDING_REVIEW = {
    'product_by_barcode': 'لسه هتتقفل: invoicing.view_invoice (نقطة البيع)',
    'api_customer_prices': 'لسه هتتقفل: invoicing.view_invoice (نقطة البيع)',
    'pos_shift_stats_api': 'لسه هتتقفل: invoicing.view_invoice (نقطة البيع)',
    'get_available_serials': 'لسه هتتقفل: invoicing.view_invoice أو صلاحية الصيانة',
    'get_product_last_prices': 'لسه هتتقفل: invoicing.view_invoice أو add_purchase_invoice',
    'api_products': 'لسه هتتقفل: أي صلاحية من الشاشات اللي بتستخدمها',
    'api_resolve_price': 'لسه هتتقفل: invoicing.add_quotation',
    'receipt': 'لسه هتتقفل: view_invoice أو use_rep_app لفواتيره، والصلاحية قبل البحث عن الفاتورة',
    'branch_status_api': 'لسه هتتقفل: الأدمن (لوحة الإدارة)',
    'warehouses_by_branch_api': 'لسه هتتقفل: الأدمن (لوحة الإدارة)',
    'recent_transactions_api': 'لسه هتتقفل: الأدمن (لوحة الإدارة)',
    'add_to_cart': 'لسه هتتمسح: مش مستخدمة في أي شاشة',
}


class NoPermissionUserIsShutOutTests(TestCase):
    """A logged-in user holding no permission at all (not staff, not superuser): every page redirects him or answers
    403, except the explicit OPEN_TO_ANY_USER list. A 404 means the view looked the id up before checking — a
    failure."""

    @classmethod
    def setUpTestData(cls):
        from apps.tenant.core.tests.factories import make_user
        cls.w = build_world()
        cls.user = make_user('no_perm_user', role='CASHIER', branch=cls.w.branch)

    def verdict(self, path, method='get'):
        r = getattr(self.client, method)(path)
        if r.status_code in (301, 302, 303, 401, 403):
            return 'ok'
        if r.status_code == 405 and method == 'get':
            return self.verdict(path, 'post')
        return f'{method.upper()} {r.status_code}'

    def test_no_page_opens_without_its_permission(self):
        from apps.tenant.core.tests.factories import login
        self.assertFalse(self.user.user_permissions.exists() or self.user.groups.exists()
                         or self.user.is_staff or self.user.is_superuser)
        login(self.client, self.user)
        leaks = []
        for path, name, module in tenant_pages():
            if name in OPEN or name in OPEN_TO_ANY_USER or name in PENDING_REVIEW:
                continue
            v = self.verdict(path)
            if v != 'ok':
                leaks.append(f'{path} [{name}] {module}: {v}')
        self.assertEqual(leaks, [], 'open to a user with no permission:\n' + '\n'.join(leaks))
