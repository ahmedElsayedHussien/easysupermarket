"""A document's serial number carries the year of its own date — in Cairo time, never UTC, never «today»."""
import datetime
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from apps.tenant.core.tests.factories import assertInventoryMatchesLedger, build_world, make_invoice

UTC = datetime.timezone.utc


def at_utc(*args):
    return mock.patch('django.utils.timezone.now', return_value=datetime.datetime(*args, tzinfo=UTC))


class ReferenceYearTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_an_entry_at_00_30_cairo_on_new_year_is_of_the_new_year(self):
        from apps.tenant.services.journal_service import _next_reference
        with at_utc(2025, 12, 31, 22, 30):                          # 2026-01-01 00:30 in Cairo
            self.assertEqual(timezone.localdate(), datetime.date(2026, 1, 1))
            self.assertIn('-2026-', _next_reference('MANUALX'))
            self.assertTrue(_next_reference('X', datetime.date(2026, 1, 1)).startswith('JE-X-2026-'))

    def test_an_invoice_dated_on_the_31st_made_on_new_year_keeps_its_year(self):
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 10, 5)], payment_type='CREDIT',
                     date=datetime.date(2026, 12, 30))
        with at_utc(2027, 1, 1, 8, 0):                              # made on 2027-01-01
            inv = make_invoice(self.w, lines=[(self.w.product, 1, 9)], date=datetime.date(2026, 12, 31))
        self.assertTrue(inv.invoice_number.startswith('SALE-2026-'), inv.invoice_number)
        self.assertTrue(inv.journal_entry.reference.startswith('JE-SALE-2026-'), inv.journal_entry.reference)
        assertInventoryMatchesLedger(self)

    def test_other_documents_take_their_own_year(self):
        from apps.tenant.invoicing.models import _generate_quotation_number
        with at_utc(2027, 1, 1, 8, 0):
            self.assertTrue(_generate_quotation_number(datetime.date(2026, 12, 31)).startswith('QUOTE-2026-'))
            self.assertTrue(_generate_quotation_number().startswith('QUOTE-2027-'))
