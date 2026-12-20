"""The settings at the client: the production settings pass `check --deploy` (a LAN install over plain HTTP, and behind
HTTPS), SETTINGS_PROFILE in .env picks the settings, and the first-run .env carries production values."""
import compileall
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase

from config import profile, write_env

ROOT = Path(settings.BASE_DIR)
LAN = {'DB_ENGINE': 'sqlite', 'SECURE_SSL_REDIRECT': 'False', 'SESSION_COOKIE_SECURE': 'False',
       'CSRF_COOKIE_SECURE': 'False', 'SECURE_HSTS_SECONDS': '0'}
HTTPS = {'DB_ENGINE': 'postgresql', 'SECURE_SSL_REDIRECT': 'True', 'SESSION_COOKIE_SECURE': 'True',
         'CSRF_COOKIE_SECURE': 'True', 'SECURE_HSTS_SECONDS': '31536000'}


def deploy_check(values):
    env = {k: v for k, v in os.environ.items() if k != 'DJANGO_SETTINGS_MODULE'}
    env.update(values, SECRET_KEY='k' * 20 + 'Xy9#2fQ' * 8, ALLOWED_HOSTS='.localhost,127.0.0.1')
    return subprocess.run(
        [sys.executable, 'manage.py', 'check', '--deploy', '--settings=config.settings.production',
         '--fail-level', 'WARNING'], cwd=ROOT, env=env, capture_output=True, text=True, timeout=180)


class DeployCheckTests(SimpleTestCase):

    def test_a_lan_install_over_http_passes_the_deploy_check(self):
        res = deploy_check(LAN)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_behind_https_passes_the_deploy_check(self):
        res = deploy_check(HTTPS)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


class ProxyHeaderTests(SimpleTestCase):
    """X-Forwarded-Proto is believed only with BEHIND_PROXY=True (otherwise any browser could send it)."""

    def header(self, **values):
        env = {k: v for k, v in os.environ.items() if k not in ('DJANGO_SETTINGS_MODULE', 'BEHIND_PROXY')}
        env.update({**HTTPS, **values}, SECRET_KEY='k' * 60, ALLOWED_HOSTS='.localhost', PYTHONIOENCODING='utf-8')
        res = subprocess.run([sys.executable, '-c', 'from config.settings import production as p; '
                              'print(p.SECURE_PROXY_SSL_HEADER)'], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res.stdout.strip().splitlines()[-1]

    def test_the_header_follows_the_setting(self):
        self.assertEqual(self.header(BEHIND_PROXY='False'), 'None')
        self.assertEqual(self.header(BEHIND_PROXY='True'), "('HTTP_X_FORWARDED_PROTO', 'https')")

    def test_a_first_run_at_the_client_is_not_behind_a_proxy(self):
        self.assertEqual(write_env.PRODUCTION['BEHIND_PROXY'], 'False')


class ProfileTests(SimpleTestCase):

    def pick(self, value):
        env = {k: v for k, v in os.environ.items() if k != 'SETTINGS_PROFILE'}
        if value is not None:
            env['SETTINGS_PROFILE'] = value
        with mock.patch.dict(os.environ, env, clear=True):
            return profile.settings_module()

    def test_the_profile_picks_the_settings(self):
        self.assertEqual(self.pick('production'), 'config.settings.production')
        self.assertEqual(self.pick('Production '), 'config.settings.production')
        self.assertEqual(self.pick('development'), 'config.settings.development')
        self.assertEqual(self.pick('anything'), 'config.settings.development')


class FirstRunEnvTests(SimpleTestCase):

    def values(self):
        text = write_env.env_text((ROOT / '.env.example').read_text(encoding='utf-8'))
        return dict(line.split('=', 1) for line in text.splitlines() if '=' in line and not line.startswith('#'))

    def test_the_first_run_env_is_production(self):
        values = self.values()
        self.assertEqual(values['SETTINGS_PROFILE'], 'production')
        self.assertEqual(values['DEBUG'], 'False')
        self.assertEqual(values['ALLOW_DEMO_RESET'], 'False')
        for key in ('SECURE_SSL_REDIRECT', 'SESSION_COOKIE_SECURE', 'CSRF_COOKIE_SECURE'):
            self.assertEqual(values[key], 'False')
        self.assertEqual(values['SECURE_HSTS_SECONDS'], '0')

    def test_a_key_of_its_own_and_a_backup_password(self):
        from cryptography.fernet import Fernet
        first, second = self.values(), self.values()
        Fernet(first['FIELD_ENCRYPTION_KEY'].encode())                    # a valid key, not derived from SECRET_KEY
        self.assertNotEqual(first['FIELD_ENCRYPTION_KEY'], second['FIELD_ENCRYPTION_KEY'])
        self.assertGreaterEqual(len(first['BACKUP_PASSWORD']), 20)

    def test_a_random_secret_key_and_the_machine_in_the_hosts(self):
        first, second = self.values(), self.values()
        self.assertNotEqual(first['SECRET_KEY'], 'change-me')
        self.assertGreaterEqual(len(first['SECRET_KEY']), 50)
        self.assertNotEqual(first['SECRET_KEY'], second['SECRET_KEY'])
        hosts = first['ALLOWED_HOSTS'].split(',')
        self.assertIn('.localhost', hosts)
        self.assertIn('127.0.0.1', hosts)
        with mock.patch.dict(os.environ, {'COMPUTERNAME': 'SHOP-PC'}):
            self.assertIn('SHOP-PC', write_env.machine_hosts())

    def test_the_example_is_not_debug(self):
        example = (ROOT / '.env.example').read_text(encoding='utf-8')
        self.assertIn('\nDEBUG=False', example)
        self.assertIn('\nALLOW_DEMO_RESET=False', example)


class ReleaseEnvTests(SimpleTestCase):
    """The release is .pyc only and runs from any folder: it reads the .env beside it, not where it was built."""

    def test_the_env_of_the_folder_it_runs_from(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'config'
            shutil.copytree(ROOT / 'config', target, ignore=shutil.ignore_patterns('__pycache__'))
            self.assertTrue(compileall.compile_dir(target, ddir='Z:/built/elsewhere/config', legacy=True, quiet=1))
            for source in target.rglob('*.py'):
                source.unlink()
            (Path(folder) / '.env').write_text(
                'SETTINGS_PROFILE=production\nDB_ENGINE=sqlite\nBACKUP_PASSWORD=of-this-folder\nSECRET_KEY=' + 'k' * 60,
                encoding='utf-8')
            env = {k: v for k, v in os.environ.items() if k not in (
                'DJANGO_SETTINGS_MODULE', 'SETTINGS_PROFILE', 'DB_ENGINE', 'BACKUP_PASSWORD', 'SECRET_KEY')}
            res = subprocess.run(
                [sys.executable, '-c', 'from config.profile import settings_module as m; '
                 'from config.settings import production as p; print(m(), p.BACKUP_PASSWORD, len(p.SECRET_KEY))'],
                cwd=folder, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.split(), ['config.settings.production', 'of-this-folder', '60'])
