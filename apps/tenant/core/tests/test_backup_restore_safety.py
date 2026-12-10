"""مراجعة النسخ الاحتياطي: نسخة أمان قبل الاستعادة، وتأكيد الاستعادة بكلمة السر، وتسجيلها في سجل التعديلات."""
import datetime
import os
import shutil
import tempfile
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from apps.tenant.core import backup_service
from apps.tenant.core.models import AuditLog
from apps.tenant.core.tests.factories import ADMIN_PASSWORD, build_world, login


class RestoreSafetyTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='restore_test_')
        patcher = mock.patch.object(backup_service, 'BACKUP_DIR', self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.folder = backup_service.get_backup_dir()
        self.name = 'backup_old.sql'
        open(os.path.join(self.folder, self.name), 'w').close()
        login(self.client, self.w.admin)

    def restore(self, password=ADMIN_PASSWORD):
        return self.client.post(reverse('core:database_backup_restore_file', args=[self.name]),
                                {'password': password}, follow=True)

    def test_a_wrong_password_restores_nothing(self):
        with mock.patch.object(backup_service, 'create_backup') as create, \
                mock.patch.object(backup_service, 'restore_backup') as restore:
            r = self.restore('wrong')
        create.assert_not_called()
        restore.assert_not_called()
        self.assertContains(r, 'كلمة السر غلط')
        with mock.patch.object(backup_service, 'restore_backup') as restore:
            self.client.post(reverse('core:database_backup_restore_file', args=[self.name]))   # no password
        restore.assert_not_called()

    def test_a_safety_copy_first_named_in_the_message_and_logged(self):
        calls = []
        with mock.patch.object(backup_service, 'create_backup',
                               side_effect=lambda **kw: calls.append(('backup', kw)) or
                               (True, 'pre_restore_backup_x.sql', 'p')), \
                mock.patch.object(backup_service, 'restore_backup',
                                  side_effect=lambda path, **kw: calls.append(('restore', path)) or (True, 'تمت')):
            r = self.restore()
        self.assertEqual([c[0] for c in calls], ['backup', 'restore'])            # the safety copy first
        self.assertEqual(calls[0][1], {'prefix': backup_service.PRE_RESTORE_PREFIX})
        self.assertContains(r, 'pre_restore_backup_x.sql')
        self.assertContains(r, 'لو عايز ترجع زي ما كنت')
        log = AuditLog.objects.filter(object_repr='استعادة نسخة احتياطية').latest('id')
        self.assertEqual(log.user, self.w.admin)
        text = ' '.join(log.changes['استعادة نسخة احتياطية'])
        self.assertIn(self.name, text)
        self.assertIn('pre_restore_backup_x.sql', text)

    def test_if_the_safety_copy_fails_nothing_is_restored(self):
        with mock.patch.object(backup_service, 'create_backup', return_value=(False, 'no disk', '')), \
                mock.patch.object(backup_service, 'restore_backup') as restore:
            r = self.restore()
        restore.assert_not_called()
        self.assertContains(r, 'الاستعادة اتلغت')

    def test_the_safety_copies_are_never_pruned(self):
        for i, name in enumerate(('auto_backup_b.sql', 'auto_backup_a.sql', 'pre_restore_backup_c.sql')):
            path = os.path.join(self.folder, name)
            for p in (path, path + '.sig'):
                open(p, 'w').close()
                ts = (datetime.datetime.now() - datetime.timedelta(hours=10 * (i + 1))).timestamp()
                os.utime(p, (ts, ts))
        backup_service.prune_auto_backups(1)                              # keeps the newest automatic one
        files = os.listdir(self.folder)
        self.assertNotIn('auto_backup_a.sql', files)
        self.assertIn('pre_restore_backup_c.sql', files)


class SecondCopyTests(TestCase):
    """4) «مسار نسخة تانية»: the automatic backup is copied there too; a failure never touches the original."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='copy_test_')
        self.second = tempfile.mkdtemp(prefix='copy_second_')
        patcher = mock.patch.object(backup_service, 'BACKUP_DIR', self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(shutil.rmtree, self.second, True)
        self.path = os.path.join(backup_service.get_backup_dir(), 'auto_backup_x.sql')
        for p in (self.path, self.path + '.sig'):
            with open(p, 'w') as fh:
                fh.write('x')

    def test_the_backup_and_its_signature_are_copied(self):
        from apps.tenant.core.tests.factories import system_settings
        system_settings(backup_copy_dir=self.second)
        self.assertIs(backup_service.copy_to_second_location(self.path), True)
        target = os.path.join(self.second, backup_service.current_schema_name())
        self.assertEqual(sorted(os.listdir(target)), ['auto_backup_x.sql', 'auto_backup_x.sql.sig'])

    def test_a_failed_copy_is_a_warning_and_the_original_stays(self):
        from apps.tenant.core.tests.factories import system_settings
        blocker = os.path.join(self.second, 'not_a_dir')
        open(blocker, 'w').close()                                         # a file where the folder should be
        system_settings(backup_copy_dir=blocker)
        with self.assertLogs(backup_service.logger, level='WARNING'):
            result = backup_service.copy_to_second_location(self.path)
        self.assertTrue(isinstance(result, str) and result)
        self.assertTrue(os.path.isfile(self.path))
        system_settings(backup_copy_dir='')
        self.assertIsNone(backup_service.copy_to_second_location(self.path))

    def test_the_auto_backup_command_copies_it(self):
        import io
        from django.core.management import call_command
        from apps.tenant.core.tests.factories import system_settings
        system_settings(auto_backup_enabled=True, backup_copy_dir=self.second)
        with mock.patch.object(backup_service, 'create_backup', return_value=(True, 'auto_backup_x.sql', self.path)):
            out = io.StringIO()
            call_command('auto_backup', '--force', stdout=out, stderr=io.StringIO())
        self.assertIn('copied to the second location', out.getvalue())

    def test_only_a_superuser_sets_or_tests_the_path(self):
        from apps.tenant.core.models import SystemSetting
        login(self.client, self.w.admin)
        r = self.client.post(reverse('core:database_backup_copy_dir'),
                             {'backup_copy_dir': self.second, 'action': 'save'}, follow=True)
        self.assertContains(r, 'مدير المنصة')
        self.assertEqual(SystemSetting.get_settings().backup_copy_dir, '')
        type(self.w.admin).objects.filter(pk=self.w.admin.pk).update(is_superuser=True)
        login(self.client, type(self.w.admin).objects.get(pk=self.w.admin.pk))
        r = self.client.post(reverse('core:database_backup_copy_dir'),
                             {'backup_copy_dir': self.second, 'action': 'test'}, follow=True)
        self.assertContains(r, 'المسار شغال')
        self.client.post(reverse('core:database_backup_copy_dir'), {'backup_copy_dir': self.second, 'action': 'save'})
        self.assertEqual(SystemSetting.get_settings().backup_copy_dir, self.second)
        r = self.client.post(reverse('core:database_backup_copy_dir'),
                             {'backup_copy_dir': 'relative/path', 'action': 'test'}, follow=True)
        self.assertContains(r, 'مسار كامل')
