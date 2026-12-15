"""Guard: one company never reaches another one's data. Two companies (each its own schema and its own domain) over the
shared auth_user / sessions tables: company A = the ordinary test schema, company B = test_runner.COMPANY_B.

A user, a session cookie, an administrator, an e-invoice token and a backup of A are tried on B's domain — with numbers
that really exist in B (checked: B's own administrator opens every one of them)."""
import datetime
import io
import os
import re
import shutil
import tempfile
import zipfile
from decimal import Decimal as D
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.public.tenants.test_runner import COMPANY_B, ensure_company_b, ensure_test_tenant
from apps.tenant.core import backup_service
from apps.tenant.core.tests.factories import build_world, close_file, login, make_branch, make_invoice, make_user, system_settings

HOST_A, HOST_B = 'testserver', COMPANY_B['domain']
PASSWORD = 'Right-pass-123'
SECRET = 'سر-شركة-ب'                                # in the name of everything B has: never in an answer to A
PNG = b'\x89PNG\r\n\x1a\n' + b'B-PRIVATE-FILE'


class TwoCompaniesTestCase(TestCase):
    """setUpTestData builds both companies; every test starts in A."""

    @classmethod
    def setUpClass(cls):
        ensure_company_b()                             # its schema, once per database (kept by --keepdb)
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        ensure_test_tenant()

    @classmethod
    def setUpTestData(cls):
        cls.a, cls.b = ensure_test_tenant(), ensure_company_b()
        cls.build_b()
        connection.set_tenant(cls.a)
        system_settings()
        cls.branch_a = make_branch('فرع شركة أ')
        cls.admin_a = make_user('admin_a', PASSWORD, role='ADMIN', branch=cls.branch_a)
        cls.admin_a.user_permissions.set(Permission.objects.all())

    @classmethod
    def build_b(cls):
        from apps.tenant.accounting.models import Cheque, Voucher
        from apps.tenant.core.tests.factories import make_partner
        connection.set_tenant(cls.b)
        cls.w = w = build_world()
        customer = cls.customer_b = make_partner(f'عميل {SECRET}', 'CUSTOMER')
        today = datetime.date.today()
        cls.invoice_b = make_invoice(w, 'PURCHASE', [(w.product, 5, 10)], payment_type='CREDIT',
                                     partner=make_partner(f'مورد {SECRET}', 'SUPPLIER'))
        cls.voucher_b = Voucher.objects.create(
            voucher_type=Voucher.RECEIPT, amount=D('10'), partner=customer, account=customer.receivable_account,
            payment_method=Voucher.CASH, treasury=w.treasury, branch=w.branch, description=SECRET)
        cls.cheque_b = Cheque.objects.create(
            cheque_type='RECEIVABLE', cheque_number='B-77', amount=D('50'), received_date=today, due_date=today,
            partner=customer, treasury=w.treasury, drawer_bank_name=SECRET)
        cls.cheque_b.action_receive()
        cls.admin_b = w.admin

    def setUp(self):
        # a rolled back test takes the search_path back with it: set it again
        connection.set_tenant(self.a)
        self.addCleanup(lambda: connection.set_tenant(self.a))
        self.media = self.folder('media')
        self.backups = self.folder('backups')
        patched = override_settings(MEDIA_ROOT=self.media)
        patched.enable()
        self.addCleanup(patched.disable)
        patcher = mock.patch.object(backup_service, 'BACKUP_DIR', self.backups)
        patcher.start()
        self.addCleanup(patcher.stop)

    def folder(self, name):
        path = tempfile.mkdtemp(prefix=f'iso_{name}_')
        self.addCleanup(shutil.rmtree, path, True)
        return path

    def get(self, url, host, **extra):
        return self.client.get(url, HTTP_HOST=host, **extra)

    def make_backup(self, tenant):
        """A signed backup file of ``tenant`` in its folder: its name."""
        connection.set_tenant(tenant)
        name = f'backup_{tenant.schema_name}_2026-01-01_10-00-00.sql'
        path = os.path.join(backup_service.get_backup_dir(), name)
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write(f'-- PostgreSQL database dump\n-- {SECRET}\n')
        backup_service.write_signature(path, tenant.schema_name, 'postgresql')
        connection.set_tenant(self.a)
        return name

    def assertShutOut(self, response, url):
        """404, or the login page — and nothing of B in the answer."""
        if response.status_code in (301, 302, 303):
            self.assertIn('/login', response['Location'], url)
            return
        self.assertEqual(response.status_code, 404, url)
        self.assertNotIn(SECRET.encode(), response.content, url)


class LoginTests(TwoCompaniesTestCase):

    def try_login(self, username, host):
        return self.client.post(reverse('login'), {'username': username, 'password': PASSWORD}, HTTP_HOST=host)

    def test_a_user_of_a_cannot_log_in_on_b_even_with_the_right_password(self):
        from apps.tenant.core.usernames import namespace_username
        namespaced = make_user(namespace_username('sameh'), PASSWORD, role='ADMIN', branch=self.branch_a)
        for typed in ('admin_a', 'sameh', namespaced.username):
            with self.subTest(typed=typed):
                r = self.try_login(typed, HOST_B)
                self.assertEqual(r.status_code, 200)
                form = r.context['form']
                wrong = form.error_messages['invalid_login'] % {'username': form.username_field.verbose_name}
                self.assertEqual(form.non_field_errors(), [wrong])              # the same words as a wrong password
                self.assertNotIn('_auth_user_id', self.client.session)

    def test_the_same_user_logs_in_on_his_own_domain(self):
        r = self.try_login('admin_a', HOST_A)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.client.session['_auth_user_id'], str(self.admin_a.pk))


class SessionTests(TwoCompaniesTestCase):

    def test_a_session_of_a_is_a_visitor_on_b(self):
        for url in ('/', reverse('accounting:cheque_list'), reverse('invoicing:sales_invoice_list')):
            with self.subTest(url=url):
                login(self.client, self.admin_a)
                self.assertNotIn('/login', self.get(url, HOST_A).headers.get('Location', ''))     # he is logged in on A
                r = self.get(url, HOST_B)
                self.assertEqual(r.status_code, 302)
                self.assertIn('/login', r['Location'])
                self.assertFalse(r.wsgi_request.user.is_authenticated)

    def test_the_cookies_are_never_shared_between_the_domains(self):
        login(self.client, self.admin_a)
        self.get('/', HOST_A)
        for cookie in self.client.cookies.values():
            self.assertEqual(cookie['domain'], '', cookie.key)                  # host-only


class DocumentTests(TwoCompaniesTestCase):

    def documents(self):
        """B's documents, by their numbers in B."""
        os.makedirs(os.path.join(self.media, self.b.schema_name, 'products'))
        with open(os.path.join(self.media, self.b.schema_name, 'products', 'b.png'), 'wb') as fh:
            fh.write(PNG)
        return {
            'invoice': reverse('invoicing:invoice_detail', args=[self.invoice_b.pk]),
            'voucher': reverse('accounting:voucher_detail', args=[self.voucher_b.pk]),
            'cheque': reverse('accounting:cheque_detail', args=[self.cheque_b.pk]),
            'customer': reverse('partners:partner_edit', args=[self.customer_b.pk]),
            'ledger': reverse('partners:partner_ledger', args=[self.customer_b.pk]),
            'media': f'/media/{self.b.schema_name}/products/b.png',
            'backup': reverse('core:database_backup_download', args=[self.make_backup(self.b)]),
        }

    def test_the_admin_of_a_gets_nothing_on_bs_domain(self):
        for name, url in self.documents().items():
            with self.subTest(document=name):
                login(self.client, self.admin_a)
                self.assertShutOut(self.get(url, HOST_B), url)
                login(self.client, self.admin_a)
                self.assertShutOut(self.client.post(url, HTTP_HOST=HOST_B), url)

    def test_bs_numbers_and_files_are_404_on_as_own_domain(self):
        """The same numbers on his own domain: he is logged in there, and B's rows and files do not exist in it."""
        login(self.client, self.admin_a)
        for name, url in self.documents().items():
            with self.subTest(document=name):
                r = self.get(url, HOST_A)
                self.assertEqual(r.status_code, 404)
                self.assertNotIn(SECRET.encode(), r.content)

    def test_bs_own_admin_opens_every_one_of_them(self):
        """The numbers are real: what stops A's administrator is the company."""
        login(self.client, self.admin_b)
        for name, url in self.documents().items():
            with self.subTest(document=name):
                r = self.get(url, HOST_B)
                self.assertEqual(r.status_code, 200)
                close_file(r)


class EInvoiceTokenTests(TwoCompaniesTestCase):

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from apps.tenant.einvoicing.models import EInvoiceLog, TaxIntegrationSettings
        for tenant, token in ((cls.b, 'token-of-b'), (cls.a, 'token-of-a')):
            connection.set_tenant(tenant)
            row = TaxIntegrationSettings.objects.first() or TaxIntegrationSettings()
            row.api_token = token
            row.save()
        connection.set_tenant(cls.b)
        EInvoiceLog.objects.get_or_create(invoice=cls.invoice_b, defaults={'status': 'PENDING'})
        connection.set_tenant(cls.a)

    def test_the_token_of_a_is_refused_by_bs_api(self):
        pending, signed = reverse('einvoicing:api_pending'), reverse('einvoicing:api_signed', args=[self.invoice_b.pk])
        as_a, as_b = ({'HTTP_AUTHORIZATION': f'Bearer {t}'} for t in ('token-of-a', 'token-of-b'))
        self.assertEqual(self.get(pending, HOST_B, **as_a).status_code, 401)
        r = self.client.post(signed, '{}', content_type='application/json', HTTP_HOST=HOST_B, **as_a)
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.get(pending, HOST_A, **as_a).status_code, 200)             # each one opens its own
        self.assertEqual(self.get(pending, HOST_B, **as_b).status_code, 200)


class BackupTests(TwoCompaniesTestCase):

    def bundle(self, name, inner=None, schema=None):
        """The downloaded .zip of A's backup — as it is, or with its file renamed / its signature's schema rewritten."""
        folder = os.path.join(self.backups, self.a.schema_name)
        out = io.BytesIO()
        with zipfile.ZipFile(out, 'w') as zf:
            sig = Path(folder, name + '.sig').read_text(encoding='utf-8')
            if schema:
                sig = sig.replace(f'"{self.a.schema_name}"', f'"{schema}"')
            zf.write(os.path.join(folder, name), inner or name)
            zf.writestr((inner or name) + '.sig', sig.replace(name, inner or name))
        return SimpleUploadedFile('backup.zip', out.getvalue(), content_type='application/zip')

    def test_a_backup_of_a_is_refused_on_b(self):
        from apps.tenant.core.tests.factories import ADMIN_PASSWORD
        name = self.make_backup(self.a)
        renamed = name.replace(self.a.schema_name, self.b.schema_name)
        for label, uploaded in (('as it is', self.bundle(name)), ('renamed', self.bundle(name, renamed)),
                                ('renamed, the signature rewritten', self.bundle(name, renamed, self.b.schema_name))):
            with self.subTest(label), mock.patch.object(backup_service, 'restore_with_safety_copy') as restore:
                login(self.client, self.admin_b)
                r = self.client.post(reverse('core:database_backup_restore'), HTTP_HOST=HOST_B,
                                     data={'backup_file': uploaded, 'password': ADMIN_PASSWORD}, follow=True)
                restore.assert_not_called()
                self.assertIn('توقيع النسخة الاحتياطية غير صالح أو أنها تخص مساحة عمل أخرى',
                              ' '.join(str(m) for m in r.context['messages']))
                self.assertEqual(os.listdir(os.path.join(self.backups, self.b.schema_name)), [])     # nothing stays

    def test_the_same_bundle_is_accepted_by_its_own_company(self):
        name = self.make_backup(self.a)
        uploaded = self.bundle(name)
        os.remove(os.path.join(self.backups, self.a.schema_name, name))
        self.assertTrue(os.path.isfile(backup_service.import_uploaded_bundle(uploaded)))


class CookieDomainGuardTests(SimpleTestCase):
    """A cookie with a parent domain (.example.com) would be sent to every company's sub-domain: never, in any settings."""
    NAMES = ('SESSION_COOKIE_DOMAIN', 'CSRF_COOKIE_DOMAIN')

    def test_the_running_settings(self):
        for name in self.NAMES:
            self.assertIsNone(getattr(settings, name), name)

    def test_no_settings_file_sets_them(self):
        files = sorted(Path(settings.BASE_DIR, 'config').rglob('*.py'))
        self.assertGreater(len(files), 5)
        bad = []
        for path in files:
            for n, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
                code = line.split('#', 1)[0]
                if any(name in code for name in self.NAMES) and not re.match(r'\s*\w+\s*=\s*None\s*$', code):
                    bad.append(f'{path.name}:{n}: {line.strip()}')
        self.assertEqual(bad, [], 'مشاركة الكوكي بين دومينات الشركات ممنوعة (لازم تفضل None):\n' + '\n'.join(bad))
