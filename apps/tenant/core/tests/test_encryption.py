"""تشفير البيانات وحمايتها: النسخة الاحتياطية متشفرة (مفيش SQL مقروء فيها)، الاسترجاع بكلمة السر الصح بيرجّع نفس
البيانات والغلط بيترفض من غير ما يلمس حاجة، النسخ القديمة بتسترجع بتحذير، الحقول الحساسة متشفرة في القاعدة،
rotate_field_key بينقلها للمفتاح الجديد، وشاشة المفتاح للأدمن بس بكلمة السر."""
import io
import os
import shutil
import tempfile
from unittest import mock

from cryptography.fernet import Fernet
from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.tenant.core import backup_crypto, backup_service
from apps.tenant.core.crypto import PREFIX, encrypt_existing
from apps.tenant.core.models import AuditLog
from apps.tenant.core.tests.factories import ADMIN_PASSWORD, build_world, login, make_partner, make_user

DUMP = (b'-- PostgreSQL database dump\nCREATE TABLE partners_partner (id integer, name text);\n'
        b"INSERT INTO partners_partner VALUES (1, 'Secret Customer 29801011234567');\n") * 3000
PASSWORD = 'backup-pass-123'
KEY = Fernet.generate_key().decode()


def raw(model, field, pk):
    q = connection.ops.quote_name
    with connection.cursor() as cur:
        cur.execute(f'SELECT {q(field)} FROM {q(model._meta.db_table)} WHERE id = %s', [pk])
        return cur.fetchone()[0]


class BackupFileCryptoTests(SimpleTestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='bkcrypto_')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.plain, self.sealed, self.out = (os.path.join(self.tmp, n) for n in ('a.sql', 'a.sql.enc', 'b.sql'))
        with open(self.plain, 'wb') as fh:
            fh.write(DUMP)
        backup_crypto.encrypt_file(self.plain, self.sealed, PASSWORD)

    def test_the_encrypted_file_has_no_readable_sql(self):
        data = open(self.sealed, 'rb').read()
        self.assertTrue(data.startswith(backup_crypto.MAGIC))
        for text in (b'CREATE TABLE', b'INSERT INTO', b'Secret Customer', b'29801011234567'):
            self.assertNotIn(text, data)
        self.assertTrue(backup_crypto.is_encrypted(self.sealed))
        self.assertFalse(backup_crypto.is_encrypted(self.plain))

    def test_the_right_password_gives_the_dump_back(self):
        backup_crypto.decrypt_file(self.sealed, self.out, PASSWORD)
        self.assertEqual(open(self.out, 'rb').read(), DUMP)                       # several chunks, in order

    def test_a_wrong_password_or_a_cut_file_writes_nothing(self):
        with self.assertRaises(backup_crypto.WrongPassword):
            backup_crypto.decrypt_file(self.sealed, self.out, 'wrong')
        self.assertFalse(os.path.exists(self.out))
        self.assertFalse(backup_crypto.check_password(self.sealed, 'wrong'))
        self.assertTrue(backup_crypto.check_password(self.sealed, PASSWORD))
        data = open(self.sealed, 'rb').read()
        with open(self.sealed, 'wb') as fh:
            fh.write(data[:len(data) - 100])
        with self.assertRaises(backup_crypto.BadBackup):
            backup_crypto.decrypt_file(self.sealed, self.out, PASSWORD)
        self.assertFalse(os.path.exists(self.out))


@override_settings(BACKUP_PASSWORD=PASSWORD)
class EncryptedBackupTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='bkenc_')
        patcher = mock.patch.object(backup_service, 'BACKUP_DIR', self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.folder = backup_service.get_backup_dir()
        login(self.client, self.w.admin)

    def fake_pg_dump(self, cmd, **kwargs):
        with open(cmd[cmd.index('-f') + 1], 'wb') as fh:
            fh.write(DUMP)
        return mock.Mock(returncode=0, stderr='')

    def make_backup(self, **kw):
        with mock.patch.object(backup_service, 'find_pg_tool', return_value='pg_dump'), \
                mock.patch.object(backup_service.subprocess, 'run', side_effect=self.fake_pg_dump):
            return backup_service.create_backup(**kw)

    def test_a_new_backup_is_encrypted_and_signed(self):
        ok, name, path = self.make_backup()
        self.assertTrue(ok, name)
        self.assertTrue(name.endswith('.sql.enc'))
        self.assertEqual(sorted(os.listdir(self.folder)), [name, name + '.sig'])        # the plain dump is gone
        self.assertNotIn(b'CREATE TABLE', open(path, 'rb').read())
        self.assertTrue(backup_service.verify_signature(path))
        self.assertTrue([b for b in backup_service.list_backups() if b['filename'] == name][0]['encrypted'])
        ok, auto, _ = self.make_backup(auto=True)                       # the scheduled backup: the same way
        self.assertTrue(auto.startswith('auto_') and auto.endswith('.enc'))

    def test_the_right_password_restores_the_same_data(self):
        ok, name, path = self.make_backup()
        restored = {}

        def plain_restore(plain, schema, kind):
            restored['data'], restored['kind'] = open(plain, 'rb').read(), kind
            return True, 'تمت'
        with mock.patch.object(backup_service, '_restore_plain', side_effect=plain_restore):
            self.assertEqual(backup_service.restore_backup(path, password=PASSWORD), (True, 'تمت'))
        self.assertEqual(restored, {'data': DUMP, 'kind': name[:-len('.enc')]})
        self.assertEqual(sorted(os.listdir(self.folder)), [name, name + '.sig'])        # no plain copy left

    def test_a_wrong_password_is_refused_before_anything(self):
        ok, name, path = self.make_backup()
        with mock.patch.object(backup_service, '_restore_plain') as restore, \
                mock.patch.object(backup_service, 'create_backup') as safety:
            r = self.client.post(reverse('core:database_backup_restore_file', args=[name]),
                                 {'password': ADMIN_PASSWORD, 'backup_password': 'wrong'}, follow=True)
            self.assertEqual(backup_service.restore_backup(path, password=''), (False, backup_service.NO_PASSWORD))
        restore.assert_not_called()
        safety.assert_not_called()                                       # not even the safety copy
        self.assertContains(r, 'كلمة سر النسخ الاحتياطية غلط')
        self.assertEqual(sorted(os.listdir(self.folder)), [name, name + '.sig'])

    def test_an_old_plain_backup_still_restores_with_a_warning(self):
        with override_settings(BACKUP_PASSWORD=''):
            ok, name, path = self.make_backup()
        self.assertTrue(name.endswith('.sql'))
        with mock.patch.object(backup_service, '_restore_plain', return_value=(True, 'تمت')) as restore:
            ok, msg = backup_service.restore_backup(path)
        self.assertTrue(ok)
        self.assertIn(backup_service.PLAIN_WARNING, msg)
        self.assertEqual(restore.call_args[0][0], path)

    def test_the_download_bundle_carries_the_encrypted_file(self):
        import zipfile
        ok, name, path = self.make_backup()
        tmp, download = backup_service.build_download_bundle(name)
        self.addCleanup(os.remove, tmp)
        with zipfile.ZipFile(tmp) as zf:
            self.assertEqual(sorted(zf.namelist()), [name, name + '.sig'])
            self.assertNotIn(b'CREATE TABLE', zf.read(name))


class SensitiveFieldsTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_national_ids_are_encrypted_in_the_database(self):
        from apps.tenant.hr.models import EmployeeDocument, EmployeeProfile
        from apps.tenant.partners.models import Partner
        partner = make_partner(national_id='29801011234567')
        self.assertTrue(raw(Partner, 'national_id', partner.pk).startswith(PREFIX))
        self.assertEqual(Partner.objects.get(pk=partner.pk).national_id, '29801011234567')
        employee = make_user(role='CASHIER').employee_profile
        profile = EmployeeProfile.objects.create(employee=employee, national_id='29902021234567')
        self.assertNotIn('29902021234567', raw(EmployeeProfile, 'national_id', profile.pk))
        self.assertEqual(EmployeeProfile.objects.get(pk=profile.pk).national_id, '29902021234567')
        doc = EmployeeDocument.objects.create(employee=employee, doc_type='ID', number='A-123456')
        self.assertTrue(raw(EmployeeDocument, 'number', doc.pk).startswith(PREFIX))
        self.assertEqual(EmployeeDocument.objects.get(pk=doc.pk).number, 'A-123456')

    def test_the_longest_values_fit_their_columns_on_postgresql(self):
        """The columns were widened for the ciphertext (PostgreSQL enforces the length; SQLite would not)."""
        from django.core.exceptions import ValidationError
        from apps.tenant.hr.models import EmployeeDocument, EmployeeProfile
        from apps.tenant.partners.models import Partner
        self.assertEqual(connection.vendor, 'postgresql')
        for model, field, longest in ((Partner, 'national_id', 20), (EmployeeProfile, 'national_id', 20),
                                      (EmployeeDocument, 'number', 60)):
            column = model._meta.get_field(field)
            self.assertEqual(column.max_length, 255, f'{model.__name__}.{field}')
            stored = column.get_prep_value('9' * longest)
            self.assertLessEqual(len(stored), column.max_length)
            with self.assertRaises(ValidationError):          # the value itself is still limited
                column.run_validators('9' * (longest + 1))
        employee = make_user(role='CASHIER').employee_profile
        profile = EmployeeProfile.objects.create(employee=employee, national_id='2' * 14)
        doc = EmployeeDocument.objects.create(employee=employee, doc_type='ID', number='N' * 60)
        partner = make_partner(national_id='3' * 20)
        self.assertEqual(EmployeeProfile.objects.get(pk=profile.pk).national_id, '2' * 14)
        self.assertEqual(EmployeeDocument.objects.get(pk=doc.pk).number, 'N' * 60)
        self.assertEqual(Partner.objects.get(pk=partner.pk).national_id, '3' * 20)
        self.assertNotIn('2' * 14, raw(EmployeeProfile, 'national_id', profile.pk))

    def test_the_identity_check_reads_the_plain_value(self):
        from django.core.exceptions import ValidationError
        from apps.tenant.partners.models import Partner
        self.assertEqual(Partner.clean_identity('', '2980-101 1234567'), ('', '29801011234567'))
        with self.assertRaises(ValidationError):
            Partner.clean_identity('', '123')
        partner = make_partner(national_id='29801011234567')
        partner = Partner.objects.get(pk=partner.pk)
        self.assertEqual(Partner.clean_identity(partner.tax_id, partner.national_id)[1], '29801011234567')
        Partner._meta.get_field('national_id').clean(partner.national_id, partner)   # the field's own checks: plain

    def test_the_data_migration_encrypts_what_is_already_there(self):
        from django.db import connection as conn
        from apps.tenant.partners.models import Partner
        partner = make_partner()
        q = conn.ops.quote_name
        with conn.cursor() as cur:
            cur.execute(f'UPDATE {q(Partner._meta.db_table)} SET national_id = %s WHERE id = %s',
                        ['29801011234567', partner.pk])
        with conn.schema_editor(atomic=False) as editor:
            encrypt_existing(Partner, 'national_id', editor)
            first = raw(Partner, 'national_id', partner.pk)
            encrypt_existing(Partner, 'national_id', editor)             # again: left as it is
        self.assertTrue(first.startswith(PREFIX))
        self.assertEqual(raw(Partner, 'national_id', partner.pk), first)
        self.assertEqual(Partner.objects.get(pk=partner.pk).national_id, '29801011234567')

    def test_rotate_moves_the_values_to_the_new_key(self):
        from apps.tenant.core.crypto import legacy_key
        from apps.tenant.partners.models import Partner
        with override_settings(FIELD_ENCRYPTION_KEY=''):
            partner = make_partner(national_id='29801011234567')            # under the key from SECRET_KEY
        old_value = raw(Partner, 'national_id', partner.pk)
        new_key = Fernet.generate_key().decode()
        with override_settings(FIELD_ENCRYPTION_KEY=new_key):
            self.assertEqual(Partner.objects.get(pk=partner.pk).national_id, '29801011234567')    # still reads
            out = io.StringIO()
            call_command('rotate_field_key', '--dry-run', stdout=out)
            self.assertIn('هيتنقل', out.getvalue())
            self.assertEqual(raw(Partner, 'national_id', partner.pk), old_value)                # nothing written
            call_command('rotate_field_key', stdout=io.StringIO())
            moved = raw(Partner, 'national_id', partner.pk)
            self.assertNotEqual(moved, old_value)
            token = moved[len(PREFIX):].encode()
            self.assertEqual(Fernet(new_key.encode()).decrypt(token), b'29801011234567')
            with self.assertRaises(Exception):
                Fernet(legacy_key()).decrypt(token)
            out = io.StringIO()
            call_command('rotate_field_key', stdout=out)                       # again: nothing left to move
            self.assertIn('اتنقل 0 قيمة', out.getvalue())
        with override_settings(FIELD_ENCRYPTION_KEY=''):
            from django.core.management.base import CommandError
            with self.assertRaises(CommandError):
                call_command('rotate_field_key', stdout=io.StringIO())


@override_settings(FIELD_ENCRYPTION_KEY=KEY, BACKUP_PASSWORD=PASSWORD)
class EncryptionKeyScreenTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_admin_only_and_shown_once_after_the_password(self):
        url = reverse('core:encryption_key')
        cashier = make_user(role='CASHIER', password='pass-123')
        self.client.login(username=cashier.username, password='pass-123')
        self.assertRedirects(self.client.get(url), reverse('core:main_screen'), fetch_redirect_response=False)
        login(self.client, self.w.admin)
        r = self.client.get(url)
        self.assertContains(r, 'لو ضاعوا')
        self.assertNotContains(r, KEY)
        r = self.client.post(url, {'password': 'wrong'})
        self.assertNotContains(r, KEY)
        before = AuditLog.objects.count()
        r = self.client.post(url, {'password': ADMIN_PASSWORD})
        self.assertContains(r, KEY)
        self.assertContains(r, PASSWORD)
        self.assertEqual(r['Cache-Control'], 'no-store')
        self.assertEqual(AuditLog.objects.count(), before + 1)
        self.assertNotContains(self.client.get(url), KEY)                  # not kept anywhere


KEY_A, KEY_B = Fernet.generate_key().decode(), Fernet.generate_key().decode()


class WrongKeyKeepsTheDataTests(TestCase):
    """The key in .env changed (A → B): nothing encrypted is wiped — saved back as it was, A brings it back."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        with override_settings(FIELD_ENCRYPTION_KEY=KEY_A):
            cls.partner = make_partner(national_id='29801011234567', phone='0100')
        from apps.tenant.partners.models import Partner
        cls.stored = raw(Partner, 'national_id', cls.partner.pk)

    def setUp(self):
        login(self.client, self.w.admin)

    def edit(self, **data):
        return self.client.post(reverse('partners:partner_edit', args=[self.partner.pk]),
                                {'name': self.partner.name, 'partner_type': 'CUSTOMER', 'phone': '0100',
                                 'national_id': '', **data}, follow=True)

    def test_saving_with_the_wrong_key_keeps_the_encrypted_number(self):
        from apps.tenant.core.crypto import UnreadableValue
        from apps.tenant.partners.models import Partner
        with override_settings(FIELD_ENCRYPTION_KEY=KEY_B):
            p = Partner.objects.get(pk=self.partner.pk)
            self.assertIsInstance(p.national_id, UnreadableValue)
            self.assertEqual(str(p.national_id), '')                          # shown empty
            self.assertContains(self.client.get(reverse('partners:partner_edit', args=[p.pk])),
                                'الرقم مش مقروء بالمفتاح الحالي')
            self.edit(phone='0111')                                           # the field left blank
            p.refresh_from_db()
            self.assertEqual(p.phone, '0111')
            self.assertEqual(raw(Partner, 'national_id', p.pk), self.stored)  # the ciphertext as it was
            p.save()                                                          # any other save too
            self.assertEqual(raw(Partner, 'national_id', p.pk), self.stored)
        with override_settings(FIELD_ENCRYPTION_KEY=KEY_A):
            self.assertEqual(Partner.objects.get(pk=p.pk).national_id, '29801011234567')

    def test_the_red_card_shows_the_count(self):
        with override_settings(FIELD_ENCRYPTION_KEY=KEY_B):
            from apps.tenant.core.crypto import check_encryption_keys
            self.assertEqual(check_encryption_keys(), 1)
            for url in (reverse('core:admin_dashboard'), reverse('accounting:accounting_dashboard')):
                self.assertContains(self.client.get(url), 'مفتاح التشفير في .env مش بيفتح 1 قيمة', msg_prefix=url)
            err = io.StringIO()
            call_command('check_encryption', stdout=io.StringIO(), stderr=err)
            self.assertIn('مش بيفتح 1 قيمة', err.getvalue())
        with override_settings(FIELD_ENCRYPTION_KEY=KEY_A):
            self.assertEqual(check_encryption_keys(), 0)
            self.assertNotContains(self.client.get(reverse('core:admin_dashboard')), 'مش بيفتح')
            out = io.StringIO()
            call_command('check_encryption', stdout=out, stderr=io.StringIO())
            self.assertIn('سليم', out.getvalue())

    def test_a_new_number_after_the_wrong_key_is_saved_with_the_current_key(self):
        from apps.tenant.partners.models import Partner
        with override_settings(FIELD_ENCRYPTION_KEY=KEY_B):
            self.edit(national_id='29902021234567')
            stored = raw(Partner, 'national_id', self.partner.pk)
            self.assertEqual(Fernet(KEY_B.encode()).decrypt(stored[len(PREFIX):].encode()), b'29902021234567')
            self.assertEqual(Partner.objects.get(pk=self.partner.pk).national_id, '29902021234567')

    def test_an_employee_file_saved_with_the_wrong_key_keeps_the_number(self):
        from apps.tenant.hr.models import EmployeeProfile
        employee = make_user(role='CASHIER', branch=self.w.branch).employee_profile
        with override_settings(FIELD_ENCRYPTION_KEY=KEY_A):
            profile = EmployeeProfile.objects.create(employee=employee, national_id='29001011234567')
        stored = raw(EmployeeProfile, 'national_id', profile.pk)
        with override_settings(FIELD_ENCRYPTION_KEY=KEY_B):
            r = self.client.post(reverse('hr:employee_file', args=[employee.pk]),
                                 {'action': 'profile', 'national_id': '', 'phone': '0122'}, follow=True)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(EmployeeProfile.objects.get(pk=profile.pk).phone, '0122')
            self.assertEqual(raw(EmployeeProfile, 'national_id', profile.pk), stored)
