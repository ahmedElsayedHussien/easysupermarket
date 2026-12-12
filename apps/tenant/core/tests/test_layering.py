"""Guard: a service / an engine never imports a views module (the rules live below the screens: the screens import
them, never the other way round — e.g. invoicing.sale_rules, hr.calendar)."""
import os
import re

from django.conf import settings
from django.test import SimpleTestCase

# modules that hold rules used by services, besides the *services*.py files and the engine packages
RULE_MODULES = {'sale_rules.py', 'calendar.py', 'bonus.py', 'office_sale.py', 'rep_shortage.py', 'money.py',
                'crypto.py', 'media.py', 'excel.py', 'punch_files.py'}
# the application's own views modules (absolute «apps.…» or relative); Django's (django.contrib.auth.views) are fine
IMPORTS_VIEWS = re.compile(r'^\s*(from\s+(apps\.[\w.]*|\.[\w.]*)views\s+import|from\s+(apps\.[\w.]*|\.+)\s+import\s+[\w, ]*'
                           r'\bviews\b|import\s+apps\.[\w.]*views\b)', re.M)


def _guarded_files():
    root = os.path.join(str(settings.BASE_DIR), 'apps')
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in ('tests', 'migrations', '__pycache__')]
        for name in files:
            if not name.endswith('.py') or name.startswith('test'):
                continue
            path = os.path.join(folder, name)
            parts = path.replace('\\', '/').split('/')
            if 'services' in name or 'engine' in parts or name in RULE_MODULES:
                yield path


class ServicesNeverImportViewsTests(SimpleTestCase):
    def test_no_service_or_engine_imports_a_views_module(self):
        files = list(_guarded_files())
        self.assertGreater(len(files), 10)
        offenders = []
        for path in files:
            with open(path, encoding='utf-8') as fh:
                for m in IMPORTS_VIEWS.finditer(fh.read()):
                    offenders.append(f'{os.path.relpath(path, settings.BASE_DIR)}: {m.group(0).strip()}')
        self.assertEqual(offenders, [], 'a service / engine imports a views module:\n' + '\n'.join(offenders))
