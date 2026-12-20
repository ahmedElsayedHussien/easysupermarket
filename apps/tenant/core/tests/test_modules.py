"""The modules and the activities (core.modules, core.activity_presets): every url belongs to a module; a switched-off
module's screens, links, alerts, permissions and fields are gone and the server refuses them; open work stops the
switch; nothing is deleted and no figure changes; the wizard, the settings screen and the audit."""
import datetime
import importlib
import json
import re
from decimal import Decimal as D
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import URLPattern, URLResolver, get_resolver, reverse
from django.utils import timezone

from apps.tenant.core import modules
from apps.tenant.core.activity_presets import ACTIVITIES, PRESETS
from apps.tenant.core.models import AuditLog, CompanySetup
from apps.tenant.core.nav import NAV_ITEMS
from apps.tenant.core.navigation import SECTIONS
from apps.tenant.core.permission_catalog import ALL_PERMS
from apps.tenant.core.tests.factories import (build_world, company_modules, login, make_bank_account, make_branch,
                                              make_user, make_warehouse, stock_in)

HTML = {'HTTP_ACCEPT': 'text/html'}
ITEMS = [i for s in SECTIONS for i in s.items]


def all_urls(resolver=None, namespace=''):
    """[('app:name', kwargs the url needs)] — from the URL resolver itself, never a written list."""
    out = []
    for p in (resolver or get_resolver()).url_patterns:
        if isinstance(p, URLResolver):
            ns = ':'.join(x for x in (namespace, p.namespace) if x)
            out += all_urls(p, ns)
        elif isinstance(p, URLPattern) and p.name:
            kwargs = {k: 'x' if type(c).__name__ in ('SlugConverter', 'StringConverter', 'PathConverter') else 1
                      for k, c in p.pattern.converters.items()}
            if not p.pattern.converters:                              # a re_path: its named groups
                kwargs = {k: 'x' for k in p.pattern.regex.groupindex}
            out.append((f'{namespace}:{p.name}' if namespace else p.name, kwargs))
    return out


def trial_balance():
    """{account code: (debit, credit)} of everything posted."""
    from django.db.models import Sum
    from apps.tenant.accounting.models import JournalItem
    return {r['account__code']: (r['d'], r['c']) for r in JournalItem.objects.filter(entry__status='POSTED').order_by()
            .values('account__code').annotate(d=Sum('debit'), c=Sum('credit'))}


class RegistryTests(TestCase):
    """The list itself: complete, and with no name that exists nowhere."""

    def test_every_url_belongs_to_a_module(self):
        names = {name for name, _ in all_urls()}
        self.assertGreater(len(names), 300)                                     # really walking the site
        lost = sorted(n for n in names if not modules.owners('urls', n) and not modules.core_owner(n))
        self.assertEqual(lost, [], 'رابط مش تبع أي وحدة — زوّده في core/modules.py')

    def test_every_pattern_names_something_real(self):
        from fnmatch import fnmatchcase
        from apps.tenant.advanced_reports.engine.registry import DATASETS, PRESETS as REPORTS
        from apps.tenant.core.models import SystemSetting
        home = Path(settings.BASE_DIR, 'apps/tenant/core/home_dashboard.py').read_text(encoding='utf-8')
        real = {'urls': {n for n, _ in all_urls()}, 'nav': set(NAV_ITEMS), 'perms': set(ALL_PERMS),
                'settings': {f.name for f in SystemSetting._meta.fields},
                'reports': {f'source:{k}' for k in DATASETS} | {f'preset:{k}' for k in REPORTS},
                'cards': {f'alert:{k}' for k in re.findall(r"card='(\w+)'", home)} | {'page:core:branch_list'}}
        dead = [(m.key, kind, p) for m in modules.CORE + modules.OPTIONAL for kind, names in real.items()
                for p in getattr(m, kind) if not any(fnmatchcase(n, p) for n in names)]
        self.assertEqual(dead, [])
        alerts = {k for k in real['cards'] if k.startswith('alert:')}
        self.assertEqual({k for k in alerts if not modules.owners('cards', k)}, set())

    def test_the_permissions_of_a_wholly_optional_app_all_have_a_module(self):
        loose = [p for p in ALL_PERMS if p.split('.')[0] in ('maintenance', 'rentals', 'einvoicing', 'hr')
                 and not modules.owners('perms', p)]
        self.assertEqual(loose, [])

    def test_the_links_belong_to_the_module_of_their_screen(self):
        wrong = [i.nav for i in ITEMS if modules.owners('urls', i.url) != modules.owners('nav', i.nav)
                 and i.nav != 'branches']                       # «الفروع»: the list itself opens from the settings
        self.assertEqual(wrong, [])

    def test_templates_ask_about_real_modules(self):
        asked = set()
        for path in Path(settings.BASE_DIR, 'templates').rglob('*.html'):
            asked |= set(re.findall(r'modules_on\.(\w+)', path.read_text(encoding='utf-8')))
        self.assertTrue(asked)
        self.assertEqual(asked - set(modules.OPTIONAL_KEYS), set())

    def test_the_activities_name_real_modules(self):
        for a in ACTIVITIES:
            self.assertEqual(set(a.modules) - set(modules.OPTIONAL_KEYS), set(), a.key)
            self.assertEqual(len(a.modules), len(set(a.modules)), a.key)
        self.assertEqual(set(PRESETS['custom'].modules), set(modules.OPTIONAL_KEYS))


class ClosedModuleTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        login(self.client, self.w.admin)

    def sidebar(self):
        r = self.client.get(reverse('core:system_settings'), **HTML)
        self.assertEqual(r.status_code, 200)
        return {i['label'] for s in r.context['sidebar'] for i in s['items']}

    def test_each_activity_shows_the_links_of_its_modules_only(self):
        everything = self.sidebar()
        for a in ACTIVITIES:
            company_modules(*set(modules.OPTIONAL_KEYS) - set(a.modules), activity=a.key)
            shown = self.sidebar()
            for item in ITEMS:
                if item.label not in everything:
                    continue                                     # not this user's («صفحتي» without an HR file)
                keys = modules.owners('nav', item.nav)
                self.assertEqual(item.label in shown, not keys or bool(set(keys) & set(a.modules)), (a.key, item.label))

    def test_every_url_of_a_closed_module_is_refused(self):
        """Page → «مش مفعّلة» (403); AJAX / JSON → 403 JSON; a url two modules own closes with the last of them."""
        for module in modules.OPTIONAL:
            mine = [(n, kw) for n, kw in all_urls() if module.key in modules.owners('urls', n)]
            self.assertTrue(mine, module.key)
            company_modules(*{k for n, _ in mine for k in modules.owners('urls', n)})
            for name, kwargs in mine:
                url = reverse(name, kwargs=kwargs)
                for method in ('get', 'post'):
                    page = getattr(self.client, method)(url, **HTML)
                    if '/api/' not in url:
                        self.assertContains(page, 'الميزة دي مش مفعّلة', status_code=403, msg_prefix=name)
                    ajax = getattr(self.client, method)(url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
                    self.assertEqual((ajax.status_code, ajax['Content-Type']), (403, 'application/json'), name)
                    self.assertIn('مش مفعّلة', ajax.json()['error'], name)

    def test_a_shared_screen_stays_with_either_module(self):
        company_modules('maintenance')
        self.assertEqual(self.client.get(reverse('maintenance:commission_rules'), **HTML).status_code, 200)
        self.assertEqual(self.client.get(reverse('maintenance:ticket_list'), **HTML).status_code, 403)

    def test_the_rep_app_the_pos_and_the_signing_api(self):
        company_modules('sales_reps', 'pos', 'einvoicing')
        for name in ('invoicing:rep_app_home', 'invoicing:pos'):
            self.assertContains(self.client.get(reverse(name), **HTML), 'الميزة دي مش مفعّلة', status_code=403)
        sale = self.client.post(reverse('invoicing:complete_sale'), '{}', content_type='application/json')
        self.assertEqual((sale.status_code, sale.json()['module']), (403, 'pos'))
        self.client.logout()                                                   # the signer has a token, not a user
        self.assertEqual(self.client.get(reverse('einvoicing:api_pending')).status_code, 403)

    def test_a_visitor_goes_to_the_login_page(self):
        company_modules('cheques')
        self.client.logout()
        r = self.client.get(reverse('accounting:cheque_list'), **HTML)
        self.assertEqual(r.status_code, 302)
        self.assertIn('login', r.url)

    def test_the_core_screens_open_with_every_module_closed(self):
        company_modules(*modules.OPTIONAL_KEYS)
        for item in ITEMS:
            if not modules.owners('urls', item.url) and item.url != 'invoicing:rep_app_home':
                self.assertEqual(self.client.get(reverse(item.url), follow=True, **HTML).status_code, 200, item.url)
        for name in ('core:main_screen', 'core:settings_dashboard', 'core:user_create', 'core:reports_index',
                     'invoicing:office_sale_create', 'partners:partner_create', 'inventory:transfer_stock',
                     'inventory:warehouse_create', 'advanced_reports:index'):
            self.assertEqual(self.client.get(reverse(name), **HTML).status_code, 200, name)

    def test_home_cards_and_alerts(self):
        from apps.tenant.invoicing.models import POSSession
        POSSession.objects.create(user=self.w.cashier, branch=self.w.branch, treasury=self.w.treasury)
        POSSession.objects.update(start_time=timezone.now() - datetime.timedelta(days=3))
        home, bell = reverse('core:main_screen'), reverse('core:alerts_api')
        r = self.client.get(home)
        self.assertIn('وردية مفتوحة', str(r.context['alerts']))
        self.assertIn('نقطة البيع', [m['title'] for m in r.context['modules']])
        company_modules('pos', 'einvoicing', 'multi_branch', 'quotations')
        r = self.client.get(home)
        self.assertNotIn('وردية مفتوحة', str(r.context['alerts']))
        titles = {m['title'] for m in r.context['modules']}
        self.assertEqual(titles & {'نقطة البيع', 'الفاتورة الإلكترونية', 'الفروع'}, set())
        self.assertNotIn('عرض سعر', [a['label'] for a in r.context['quick_actions']])
        self.assertNotContains(r, 'الكاش في الأدراج')
        self.assertNotIn('وردية', self.client.get(bell).content.decode())

    def test_a_report_source_of_a_closed_module(self):
        url = reverse('advanced_reports:source', args=['cheques'])
        self.assertEqual(self.client.get(url, **HTML).status_code, 200)
        company_modules('cheques')
        self.assertEqual(self.client.get(url, **HTML).status_code, 403)
        self.assertNotContains(self.client.get(reverse('advanced_reports:index')), url)

    # --- the permissions ----------------------------------------------------------------------------------------
    def test_hidden_permissions_are_kept(self):
        user = make_user('mod_clerk', role='ACCOUNTANT', branch=self.w.branch,
                         perms=('accounting.view_cheque', 'accounting.view_voucher'))
        company_modules('cheques')
        url = reverse('core:user_update', args=[user.pk])
        r = self.client.get(url)
        codes = {i['code'] for s in r.context['permission_sections'] for i in s['items']}
        self.assertNotIn('accounting.view_cheque', codes)
        self.assertIn('accounting.view_voucher', codes)
        self.assertEqual(r.context['hidden_permissions'], 1)
        add_cheque = Permission.objects.get(content_type__app_label='accounting', codename='add_cheque')
        form = {'username': 'mod_clerk', 'first_name': 'أ', 'last_name': 'ب', 'branch': self.w.branch.pk,
                'role': 'ACCOUNTANT', 'is_active': 'on', 'user_permissions': [add_cheque.pk]}
        r = self.client.post(url, form)
        self.assertEqual(r.status_code, 302, getattr(r, 'context', None) and r.context['form'].errors)
        held = set(user.user_permissions.values_list('codename', flat=True))
        self.assertEqual(held & {'view_cheque', 'view_voucher', 'add_cheque'}, {'view_cheque'})
        self.client.post(url, {**form, 'role': 'ADMIN'})
        self.client.post(url, {**form, 'role': 'CASHIER'})                     # an admin no more: nothing hidden stays
        self.assertFalse(user.user_permissions.filter(codename__in=('view_cheque', 'add_cheque')).exists())

    def test_the_rep_role_is_offered_with_its_module_only(self):
        url = reverse('core:user_create')
        self.assertIn('SALES_REP', dict(self.client.get(url).context['form'].fields['role'].choices))
        company_modules('sales_reps')
        self.assertNotIn('SALES_REP', dict(self.client.get(url).context['form'].fields['role'].choices))

    # --- the forms ----------------------------------------------------------------------------------------------
    def test_paying_by_cheque(self):
        """A cheque is taken or given on its own two screens (no document has a «شيك» payment choice): closed, both are
        gone from the screens and their POST is refused."""
        from apps.tenant.accounting.models import Cheque
        company_modules('cheques')
        self.assertNotContains(self.client.get(reverse('accounting:accounting_dashboard')),
                               reverse('accounting:cheque_list'))
        data = {'cheque_number': '5001', 'amount': '100', 'partner': self.w.customer.pk, 'drawer_bank_name': 'بنك',
                'received_date': timezone.localdate(), 'due_date': timezone.localdate()}
        for name in ('accounting:cheque_receivable_create', 'accounting:cheque_payable_create'):
            self.assertEqual(self.client.post(reverse(name), data, **HTML).status_code, 403)
        self.assertFalse(Cheque.objects.exists())

    def test_the_rep_on_an_office_invoice(self):
        from apps.tenant.core.tests.factories import make_user as user
        from apps.tenant.invoicing.models import Invoice, SalesRep
        rep = SalesRep.objects.create(employee=user('mod_rep', role='SALES_REP', branch=self.w.branch).employee_profile)
        stock_in(self.w.product, self.w.warehouse, 50, 6)
        body = {'partner_id': self.w.customer.pk, 'warehouse_id': self.w.warehouse.pk, 'sales_rep_id': rep.pk,
                'date': timezone.localdate().isoformat(), 'payment': 'CREDIT',
                'lines': [{'product_id': self.w.product.pk, 'qty': '1'}]}
        url = reverse('invoicing:office_sale_create')
        self.assertEqual([r['id'] for r in self.client.get(url).context['reps']], [rep.pk])
        company_modules('sales_reps')
        r = self.client.get(url)
        self.assertEqual(list(r.context['reps']), [])
        self.assertContains(r, '<label hidden>المندوب (اختياري)')
        r = self.client.post(url, {'payload': json.dumps(body), 'action': 'draft'})
        self.assertContains(r, 'مش مفعّلة')
        self.assertFalse(Invoice.objects.exists())
        company_modules()                                                      # on again: the same invoice is saved
        self.client.post(url, {'payload': json.dumps(body), 'action': 'draft'})
        self.assertEqual(Invoice.objects.get().sales_rep_id, rep.pk)

    def test_the_responsible_rep_of_a_customer(self):
        url = reverse('partners:partner_edit', args=[self.w.customer.pk])
        self.assertContains(self.client.get(url), 'name="sales_rep"')
        company_modules('sales_reps')
        self.assertNotContains(self.client.get(url), 'name="sales_rep"')

    def test_no_goods_into_a_damaged_warehouse(self):
        from apps.tenant.inventory.transfer_services import post_transfer
        damaged = make_warehouse(self.w.branch, 'توالف', is_damaged=True)
        stock_in(self.w.product, self.w.warehouse, 10, 6)
        rows = [{'product': self.w.product, 'uom': None, 'factor': D('1'), 'qty': D('1'), 'base_qty': D('1')}]
        company_modules('damaged')
        with self.assertRaisesMessage(ValueError, 'مش مفعّلة'):
            post_transfer(self.w.warehouse, damaged, rows, user=self.w.admin)
        self.assertNotIn('is_damaged', self.client.get(reverse('inventory:warehouse_create')).context['form'].fields)

    def test_the_settings_of_a_closed_module_are_kept(self):
        from apps.tenant.core.tests.test_settings_screen import form_post_data
        from apps.tenant.core.models import SystemSetting
        SystemSetting.objects.filter(pk=1).update(rep_allow_cancel_invoice=True, show_nav_pos=True)
        company_modules('sales_reps', 'pos')
        url = reverse('core:system_settings')
        r = self.client.get(url)
        self.assertNotIn('rep_allow_cancel_invoice', r.context['form'].fields)
        self.assertNotIn('show_nav_pos', r.context['form'].fields)
        self.assertNotContains(r, 'المناديب (البيع من الموبايل)')
        form = r.context['form']
        r = self.client.post(url, {**form_post_data(form), 'weekly_off_days': form['weekly_off_days'].value() or []})
        self.assertEqual(r.status_code, 302, r.context and r.context['form'].errors)
        s = SystemSetting.objects.get(pk=1)
        self.assertTrue(s.rep_allow_cancel_invoice and s.show_nav_pos)

    def test_a_salary_without_the_attendance_module_has_no_absence(self):
        from apps.tenant.core.models import Employee
        from apps.tenant.hr.models import Payroll
        Employee.objects.filter(user=self.w.cashier).update(base_salary=D('3000'))
        last = timezone.localdate().replace(day=1) - datetime.timedelta(days=1)
        self.w.cashier.__class__.objects.filter(pk=self.w.cashier.pk).update(
            date_joined=timezone.now() - datetime.timedelta(days=400))
        company_modules('attendance')
        self.client.post(reverse('hr:payroll_process'), {'month': last.month, 'year': last.year})
        self.assertEqual(Payroll.objects.get(employee__user=self.w.cashier).net_salary, D('3000'))


class SwitchTests(TestCase):
    """Switching off and on: refused by open work, audited, and no figure changes."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.all = set(modules.OPTIONAL_KEYS)

    def setUp(self):
        login(self.client, self.w.admin)
        self.url = reverse('core:activity_settings')

    def save(self, keys, activity='custom', step='save'):
        return self.client.post(self.url, {'activity': activity, 'modules': sorted(keys), 'modules_sent': '1',
                                           'step': step}, follow=True)

    def cheque(self):
        from apps.tenant.accounting.models import Cheque, ChequeType
        c = Cheque.objects.create(cheque_type=ChequeType.RECEIVABLE, cheque_number='7001', amount=D('500'),
                                  received_date=timezone.localdate(), due_date=timezone.localdate(),
                                  partner=self.w.customer, drawer_bank_name='بنك مصر')
        c.action_receive(user=self.w.admin)
        return Cheque.objects.get(pk=c.pk)

    def test_a_cheque_under_collection_holds_the_module(self):
        cheque = self.cheque()
        r = self.save(self.all - {'cheques'})
        self.assertContains(r, 'شيك قبض تحت التحصيل: 7001')
        self.assertTrue(modules.module_enabled('cheques'))
        self.assertContains(self.save(self.all - {'cheques'}, step='preview'), '7001')
        cheque.action_confirm_collection(destination=make_bank_account(), clearance_date=timezone.localdate(),
                                         user=self.w.admin)
        before = trial_balance()
        self.save(self.all - {'cheques'})
        self.assertFalse(modules.module_enabled('cheques'))
        self.assertEqual(trial_balance(), before)
        self.assertEqual(self.client.get(reverse('accounting:cheque_detail', args=[cheque.pk]), **HTML).status_code, 403)
        self.save(self.all)
        self.assertEqual(self.client.get(reverse('accounting:cheque_detail', args=[cheque.pk]), **HTML).status_code, 200)
        self.assertEqual(trial_balance(), before)
        cheque.refresh_from_db()
        self.assertEqual(cheque.status, 'COLLECTED')

    def test_every_change_is_audited(self):
        self.save(self.all - {'rentals'})
        log = AuditLog.objects.filter(content_type__model='companysetup').latest('pk')
        self.assertEqual((log.user, log.changes), (self.w.admin, {'تأجير المعدات': ['مفعّلة', 'مقفولة']}))
        self.save(self.all)
        log = AuditLog.objects.filter(content_type__model='companysetup').latest('pk')
        self.assertEqual(log.changes, {'تأجير المعدات': ['مقفولة', 'مفعّلة']})

    def test_a_change_of_activity_shows_the_difference_and_keeps_what_has_open_work(self):
        self.cheque()
        rental = PRESETS['rental']
        wanted = set(rental.modules) - {'cheques'}
        r = self.save(wanted, 'rental', step='preview')
        self.assertTemplateUsed(r, 'core/activity_preview.html')
        self.assertIn('pos', {m.key for m in r.context['closes']})
        self.assertEqual([b['module'].key for b in r.context['blocked']], ['cheques'])
        self.assertEqual(CompanySetup.objects.get(pk=1).activity, 'custom')                       # nothing saved yet
        r = self.save(wanted, 'rental')
        self.assertContains(r, 'فضلت مفتوحة')
        state = modules.company_state()
        self.assertEqual((state.activity, set(state.enabled)), ('rental', wanted | {'cheques'}))

    def test_the_open_work_of_every_module(self):
        """can_disable runs for every module on an empty company, and each named case stops it."""
        for m in modules.OPTIONAL:
            self.assertEqual(m.can_disable(), [], m.key)
        from apps.tenant.accounting.models import Custody, FixedAsset
        from apps.tenant.invoicing.models import POSSession, RepDay, SalesRep
        from apps.tenant.maintenance.models import MaintenanceTicket
        from apps.tenant.pricing.models import PriceList
        from apps.tenant.rentals.models import Equipment, Rental
        today = timezone.localdate()
        POSSession.objects.create(user=self.w.cashier, branch=self.w.branch, treasury=self.w.treasury)
        MaintenanceTicket.objects.create(branch=self.w.branch, customer=self.w.customer, device_model='x',
                                         issue_description='y')
        PriceList.objects.create(name='قايمة', list_type=PriceList.GENERAL)
        Custody.objects.create(employee=self.w.cashier.employee_profile, amount=D('5'), purpose='x',
                               treasury=self.w.treasury)
        Rental.objects.create(equipment=Equipment.objects.create(name='مولد', code='E1', daily_rate=D('1'),
                                                                 purchase_cost=D('1')),
                              customer=self.w.customer, days_rented=1, start_date=today, payment_method='CREDIT')
        rep = SalesRep.objects.create(employee=make_user('open_rep', role='SALES_REP',
                                                         branch=self.w.branch).employee_profile)
        RepDay.objects.create(rep=rep, date=today)
        stock_in(self.w.product, make_warehouse(self.w.branch, 'توالف', is_damaged=True), 1, 1)
        make_branch('فرع تاني')
        for key in ('pos', 'maintenance', 'pricelists', 'custody', 'rentals', 'sales_reps', 'damaged', 'multi_branch'):
            self.assertTrue(modules.MODULES[key].can_disable(), key)
            with self.assertRaises(modules.ModuleInUse):
                modules.set_modules('custom', self.all - {key})
        self.assertTrue(FixedAsset)

    def test_an_invoice_waiting_for_the_tax_authority_holds_it(self):
        from apps.tenant.core.tests.factories import make_partner
        from apps.tenant.einvoicing.models import EInvoiceLog
        from apps.tenant.invoicing.models import Invoice
        inv = Invoice.objects.create(invoice_type=Invoice.SALE, branch=self.w.branch, warehouse=self.w.warehouse,
                                     partner=make_partner('ع', 'CUSTOMER'), date=timezone.localdate())
        EInvoiceLog.objects.create(invoice=inv)
        self.assertIn('مستنية الإرسال', modules.MODULES['einvoicing'].can_disable()[0])

    def test_admins_only(self):
        login(self.client, self.w.cashier)
        self.save(set())
        self.assertEqual(set(modules.company_state().enabled), self.all)
        self.assertRedirects(self.client.get(self.url), reverse('core:main_screen'))

    def test_an_unknown_module_or_activity_is_refused(self):
        self.save(self.all | {'nope'})
        self.save(self.all, 'nope')
        self.assertEqual(CompanySetup.objects.get(pk=1).activity, 'custom')

    def test_one_read_per_request(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection, ) as queries:
            self.client.get(reverse('core:main_screen'))
        reads = [q for q in queries.captured_queries if 'core_companysetup' in q['sql']]
        self.assertEqual(len(reads), 1)


class WizardTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        CompanySetup.objects.all().delete()                                         # a new company: nothing chosen

    def setUp(self):
        login(self.client, self.w.admin)
        self.home, self.url = reverse('core:main_screen'), reverse('core:setup_wizard')

    def test_the_admin_chooses_on_the_first_login(self):
        self.assertRedirects(self.client.get(self.home), self.url)
        r = self.client.get(self.url)
        for a in ACTIVITIES:
            self.assertContains(r, a.name)
        keys = set(PRESETS['wholesale'].modules) - {'damaged'}
        r = self.client.post(self.url, {'activity': 'wholesale', 'modules': sorted(keys), 'modules_sent': '1'})
        self.assertRedirects(r, self.home)
        state = modules.company_state()
        self.assertEqual((state.activity, set(state.enabled)), ('wholesale', keys))
        self.assertTrue(AuditLog.objects.filter(content_type__model='companysetup').exists())
        self.assertRedirects(self.client.get(self.url), reverse('core:activity_settings'))

    def test_skipping_opens_everything(self):
        self.client.post(self.url, {'skip': '1'})
        state = modules.company_state()
        self.assertEqual((state.activity, set(state.enabled)), ('custom', set(modules.OPTIONAL_KEYS)))
        self.assertEqual(self.client.get(self.home).status_code, 200)

    def test_before_the_choice_everything_is_open_and_the_others_are_not_asked(self):
        self.assertTrue(all(modules.module_enabled(k) for k in modules.OPTIONAL_KEYS))
        login(self.client, self.w.cashier)
        self.assertEqual(self.client.get(self.home).status_code, 200)

    def test_the_migration(self):
        """An existing company: «مخصص», every module on, every link as before. A new one: no row (the wizard)."""
        migration = importlib.import_module('apps.tenant.core.migrations.0058_companysetup')
        migration.existing_company(apps, None)
        setup = CompanySetup.objects.get(pk=1)
        self.assertEqual((setup.activity, set(setup.enabled_modules)), ('custom', set(modules.OPTIONAL_KEYS)))
        r = self.client.get(self.home)
        self.assertEqual(r.status_code, 200)
        shown = {i['label'] for s in r.context['sidebar'] for i in s['items']}
        missing = {i.label for i in ITEMS} - shown - {'صفحتي', 'الحضور والانصراف'}              # personal: an HR file
        self.assertEqual(missing, set())
