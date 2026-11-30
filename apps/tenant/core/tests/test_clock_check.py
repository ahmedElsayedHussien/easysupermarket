"""The startup check of the machine's clock against Cairo time — with the clocks given explicitly, so the
test never depends on the CI machine's own time zone (UTC there)."""
import datetime
from unittest import mock

from django.test import SimpleTestCase

from apps.tenant.core.clock_check import MESSAGE, check_machine_clock

CAIRO = datetime.datetime(2026, 7, 15, 14, 0)          # summer: Cairo is UTC+3


class MachineClockCheckTests(SimpleTestCase):
    def test_on_cairo_time_nothing_is_logged(self):
        with self.assertNoLogs('apps.tenant.core.clock', level='WARNING'):
            self.assertIsNone(check_machine_clock(machine_now=CAIRO + datetime.timedelta(minutes=2), cairo_now=CAIRO))

    def test_a_utc_machine_is_reported(self):
        with self.assertLogs('apps.tenant.core.clock', level='WARNING') as logs:
            offset = check_machine_clock(machine_now=CAIRO - datetime.timedelta(hours=3), cairo_now=CAIRO)
        self.assertEqual(offset, -datetime.timedelta(hours=3))
        self.assertIn(MESSAGE, logs.output[0])
        self.assertIn('متأخرة', logs.output[0])

    def test_daylight_saving_off_is_reported(self):
        # Windows on «Cairo» with DST off: one hour behind all summer
        with self.assertLogs('apps.tenant.core.clock', level='WARNING') as logs:
            check_machine_clock(machine_now=CAIRO - datetime.timedelta(hours=1), cairo_now=CAIRO)
        self.assertIn('60 دقيقة', logs.output[0])

    def test_never_breaks_startup(self):
        with mock.patch('apps.tenant.core.clock_check.clock_offset', side_effect=RuntimeError('boom')):
            self.assertIsNone(check_machine_clock())                                   # no exception

    def test_reads_the_real_clocks_when_not_given(self):
        machine = datetime.datetime(2026, 1, 10, 9, 0)
        with mock.patch('apps.tenant.core.clock_check.datetime') as dt, \
                mock.patch('django.utils.timezone.localtime', return_value=machine.replace(tzinfo=datetime.timezone.utc)):
            dt.datetime.now.return_value = machine
            dt.timedelta = datetime.timedelta
            with self.assertNoLogs('apps.tenant.core.clock', level='WARNING'):
                self.assertIsNone(check_machine_clock())
