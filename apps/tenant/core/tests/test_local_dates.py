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


# «today» from anything but timezone.localdate(): the UTC date of timezone.now(), or the machine's own clock
# (date.today(), datetime.now().date(), datetime.today()) — wrong when the server is not on Cairo time
TODAY_CALLS = re.compile(r'timezone\.now\(\)\.date\(\)|\bdate\.today\(\)|\bdatetime\.now\(\)\.date\(\)'
                         r'|\bdatetime\.today\(\)'
                         # a field / form default read from the machine's clock (no parentheses: it is called later)
                         r'|\b(?:default|initial)\s*=\s*(?:datetime\.)?date\.today\b')


class NoUtcTodayTests(SimpleTestCase):
    def test_no_timezone_now_date_in_the_code(self):
        found = []
        for path in (Path(settings.BASE_DIR) / 'apps').rglob('*.py'):
            rel = path.relative_to(settings.BASE_DIR).as_posix()
            if ('/migrations/' in rel or '/tests/' in rel or rel.endswith('tests.py')
                    or path.name.startswith('test_')):
                continue
            for n, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
                if not line.lstrip().startswith('#') and TODAY_CALLS.search(line):
                    found.append(f'{rel}:{n}: {line.strip()}')
        self.assertEqual(found, [], 'use timezone.localdate()')

    def test_the_guard_catches_every_form(self):
        for bad in ('x = timezone.now().date()', 'x = datetime.date.today()', 'x = date.today()',
                    'x = datetime.datetime.now().date()', 'x = datetime.now().date()', 'x = datetime.today()',
                    'date = models.DateField(default=datetime.date.today)', 'f = forms.DateField(initial=date.today)'):
            self.assertTrue(TODAY_CALLS.search(bad), bad)
        for fine in ('x = timezone.localdate()', 'default=timezone.localdate', 'x = self.date.today_total'):
            self.assertFalse(TODAY_CALLS.search(fine), fine)


class OpenInvoicesUseTheLocalDateTests(TestCase):
    """open_invoices counts days overdue from timezone.localdate() — pinned here to a given day."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_days_overdue_from_the_local_date(self):
        from apps.tenant.accounting.allocation_services import open_invoices
        from apps.tenant.core.tests.factories import make_invoice, make_partner
        customer = make_partner('عميل التاريخ المحلي')
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 5, 1)], payment_type='CREDIT')
        make_invoice(self.w, lines=[(self.w.product, 1, 100)], payment_type='CREDIT', partner=customer,
                     date=datetime.date(2026, 11, 20), due_date=datetime.date(2026, 12, 1))
        with mock.patch.object(timezone, 'localdate', return_value=datetime.date(2026, 12, 11)):
            rows = open_invoices([customer], 'SALE')[customer.pk]['rows']
        self.assertEqual([r['days_overdue'] for r in rows], [10])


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
