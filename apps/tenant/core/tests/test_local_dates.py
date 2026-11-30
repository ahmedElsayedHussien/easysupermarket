"""«Today» is the local (Cairo) date — never the UTC date of timezone.now(): between midnight and 2 AM the UTC
date is still yesterday, and today's shifts / documents fell out of the reports."""
import datetime
import re
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.core.tests.factories import build_world, login


class NoUtcTodayTests(SimpleTestCase):
    def test_no_timezone_now_date_in_the_code(self):
        found = []
        for path in (Path(settings.BASE_DIR) / 'apps').rglob('*.py'):
            rel = path.relative_to(settings.BASE_DIR).as_posix()
            if '/migrations/' in rel or '/tests/' in rel or rel.endswith('tests.py'):
                continue
            for n, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
                if re.search(r'timezone\.now\(\)\.date\(\)', line):
                    found.append(f'{rel}:{n}')
        self.assertEqual(found, [], 'use timezone.localdate()')


class ShiftReportAfterMidnightTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_a_shift_opened_at_half_past_midnight_is_in_todays_report(self):
        from apps.tenant.invoicing.models import POSSession
        utc_moment = datetime.datetime(2026, 11, 30, 22, 30, tzinfo=datetime.timezone.utc)   # 00:30 Cairo, 1 Dec
        with mock.patch('django.utils.timezone.now', return_value=utc_moment):
            self.assertEqual(timezone.localdate(), datetime.date(2026, 12, 1))
            session = POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.admin)
            login(self.client, self.w.admin)
            r = self.client.get(reverse('core:report_shifts'))
        self.assertEqual(r.context['date_to'], '2026-12-01')
        self.assertIn(session.id, [row['session'].id for row in r.context['sessions_data']])
