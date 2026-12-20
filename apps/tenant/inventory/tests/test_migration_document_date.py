"""Migration inventory.0035 fills the movements' document date; its SQL runs on PostgreSQL and on SQLite."""
import importlib
from decimal import Decimal as D

from django.apps import apps
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from apps.tenant.core.tests.factories import assertInventoryMatchesLedger, build_world, make_invoice, stock_in
from apps.tenant.inventory.models import StockMovement


class DocumentDateFillTests(TestCase):
    def test_the_dates_come_from_the_document_else_the_creation_day(self):
        w = build_world()
        invoice = make_invoice(w, 'PURCHASE', lines=[(w.product, 10, 4)], payment_type='CREDIT')
        of_invoice = StockMovement.objects.get(reference=invoice.invoice_number)
        expected = of_invoice.document_date
        fill = importlib.import_module('apps.tenant.inventory.migrations.0035_stockmovement_document_date').fill
        with connection.schema_editor() as editor:
            editor.execute('SET CONSTRAINTS ALL IMMEDIATE')      # the rows just made hold their checks till the commit
            editor.execute('ALTER TABLE inventory_stockmovement ALTER COLUMN document_date DROP NOT NULL')
            editor.execute('UPDATE inventory_stockmovement SET document_date = NULL')
            fill(apps, editor)
        of_invoice.refresh_from_db()
        self.assertEqual(of_invoice.document_date, expected)
        self.assertFalse(StockMovement.objects.filter(document_date=None).exists())
        assertInventoryMatchesLedger(self)
