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
                                  side_effect=lambda path: calls.append(('restore', path)) or (True, 'تمت')):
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
