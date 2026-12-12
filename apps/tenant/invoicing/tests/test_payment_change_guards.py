"""Changing a posted sale's payment method / customer (update_invoice_payment_method):
- it runs in its OWN transaction — select_for_update, reversing the old entry and posting the new one are one
  operation (a TransactionTestCase guard: a TestCase wraps everything in a transaction and would hide it);
- a new customer: his whole credit part is checked against the overdue block, and the due date follows his terms."""
import datetime
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase, TransactionTestCase

from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, make_invoice, make_partner,
                                              make_user)
from apps.tenant.services.invoice_service import update_invoice_payment_method


class OwnTransactionGuardTests(TransactionTestCase):

    def test_it_works_without_an_outer_transaction(self):
        from apps.tenant.core.tests.test_concurrency import _isolated_world
        from apps.tenant.invoicing.models import Invoice
        self.assertTrue(connection.get_autocommit())                 # really no transaction around the call
        w = _isolated_world()
        make_invoice(w, invoice_type='PURCHASE', lines=[(w.product, 10, 1)], payment_type='CREDIT')
        customer = make_partner(payment_terms_days=10)
        sale = make_invoice(w, lines=[(w.product, 2, 50)], payment_type='CASH', partner=customer)
        old_entry = sale.journal_entry_id
        update_invoice_payment_method(sale.id, 'CREDIT', user=w.admin)
        sale = Invoice.objects.get(pk=sale.pk)
        self.assertEqual((sale.payment_type, sale.paid_credit), ('CREDIT', sale.total_amount))
        self.assertNotEqual(sale.journal_entry_id, old_entry)        # reversed + reposted
        self.assertEqual(sale.due_date, sale.date + datetime.timedelta(days=10))


class NewCustomerOnPaymentChangeTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        make_invoice(cls.w, invoice_type='PURCHASE', lines=[(cls.w.product, 1000, 1)], payment_type='CREDIT')

    def setUp(self):
        today = datetime.date.today()
        self.good = make_partner('عميل منتظم', payment_terms_days=30)
        self.late = make_partner('عميل متأخر', payment_terms_days=45)
        make_invoice(self.w, lines=[(self.w.product, 5, 100)], payment_type='CREDIT', partner=self.late,
                     date=today - datetime.timedelta(days=65))                           # due 20 days ago
        self.sale = make_invoice(self.w, lines=[(self.w.product, 1, 100)], payment_type='CREDIT', partner=self.good,
                                 cashier=self.w.cashier)

    def test_moving_a_posted_credit_sale_to_another_customer_is_refused(self):
        from apps.tenant.invoicing.models import Invoice
        with self.assertRaisesMessage(ValidationError, Invoice.POSTED_LOCKED_MSG):
            update_invoice_payment_method(self.sale.id, 'CREDIT', partner_id=self.late.id, user=self.w.cashier)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.partner_id, self.good.id)
        assertInventoryMatchesLedger(self)

    def test_a_posted_invoice_never_changes_customer_even_with_the_override(self):
        from apps.tenant.invoicing.models import Invoice
        manager = make_user('override_manager', role='MANAGER', branch=self.w.branch,
                            perms=('invoicing.override_overdue_block',))
        with self.assertRaisesMessage(ValidationError, Invoice.POSTED_LOCKED_MSG):
            update_invoice_payment_method(self.sale.id, 'CREDIT', partner_id=self.late.id, user=manager)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.partner_id, self.good.id)

    def draft(self, cashier):
        return make_invoice(self.w, lines=[(self.w.product, 1, 100)], payment_type='CREDIT', partner=self.good,
                            cashier=cashier, confirm=False)

    def test_a_draft_moved_to_a_late_customer_is_due_by_his_terms_and_posts(self):
        from apps.tenant.services.invoice_service import confirm_invoice
        d = self.draft(self.w.cashier)
        update_invoice_payment_method(d.id, 'CREDIT', partner_id=self.late.id, user=self.w.cashier)
        d.refresh_from_db()
        self.assertEqual((d.partner_id, d.due_date), (self.late.id, d.date + datetime.timedelta(days=45)))
        confirm_invoice(d.id)                                        # lateness never blocks by itself
        d.refresh_from_db()
        self.assertEqual(d.status, 'POSTED')
        assertInventoryMatchesLedger(self)

    def test_a_due_date_typed_in_the_same_request_is_kept(self):
        d = self.draft(self.w.cashier)
        typed = datetime.date.today() + datetime.timedelta(days=3)
        update_invoice_payment_method(d.id, 'CREDIT', partner_id=self.late.id, user=self.w.cashier, due_date=typed)
        d.refresh_from_db()
        self.assertEqual(d.due_date, typed)

    def test_a_new_customer_paying_cash_keeps_no_old_due_date(self):
        d = self.draft(self.w.cashier)
        from apps.tenant.invoicing.models import Invoice
        Invoice.objects.filter(pk=d.pk).update(due_date=d.date + datetime.timedelta(days=30))   # the old customer's
        update_invoice_payment_method(d.id, 'CASH', partner_id=self.late.id, treasury_id=self.w.treasury.id,
                                      user=self.w.cashier)
        d.refresh_from_db()
        self.assertEqual((d.partner_id, d.payment_type, d.due_date), (self.late.id, 'CASH', None))

    def test_the_same_customer_is_checked_on_the_increase_only(self):
        good2 = make_partner('عميل منتظم 2')
        sale = make_invoice(self.w, lines=[(self.w.product, 1, 100)], payment_type='CREDIT', partner=good2,
                            cashier=self.w.cashier)
        update_invoice_payment_method(sale.id, 'CREDIT', partner_id=good2.id, user=self.w.cashier)   # +0: fine
        sale.refresh_from_db()
        self.assertEqual(sale.payment_type, 'CREDIT')
