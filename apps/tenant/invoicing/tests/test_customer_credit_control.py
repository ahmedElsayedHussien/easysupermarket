"""التحكم في الآجل على مستوى العميل: automatic due dates, blocking credit for a customer with overdue invoices,
the rep's «مستحق التحصيل» page and the reps' debt aging."""
import datetime
from decimal import Decimal as D

from django.test import TestCase

from apps.tenant.accounting.allocation_services import open_invoices
from apps.tenant.core.tests.factories import assertInventoryMatchesLedger, build_world, make_invoice, make_partner


class DueDateTests(TestCase):
    """Phase 1: a credit sale without a due date gets date + the customer's payment terms."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        make_invoice(cls.w, invoice_type='PURCHASE', lines=[(cls.w.product, 1000, 1)], payment_type='CREDIT')

    def setUp(self):
        self.customer = make_partner('عميل 30 يوم', payment_terms_days=30)

    def sell(self, payment_type='CREDIT', **kw):
        return make_invoice(self.w, lines=[(self.w.product, 1, 100)], payment_type=payment_type,
                            partner=kw.pop('partner', self.customer), date=datetime.date(2026, 12, 1), **kw)

    def test_credit_sale_is_due_after_the_customers_terms(self):
        inv = self.sell()
        self.assertEqual(inv.due_date, datetime.date(2026, 12, 31))
        rows = open_invoices([self.customer], 'SALE', as_of=datetime.date(2026, 12, 15))[self.customer.id]['rows']
        self.assertEqual([(r['invoice'].id, r['days_overdue']) for r in rows], [(inv.id, 0)])
        rows = open_invoices([self.customer], 'SALE', as_of=datetime.date(2027, 1, 5))[self.customer.id]['rows']
        self.assertEqual(rows[0]['days_overdue'], 5)
        assertInventoryMatchesLedger(self)

    def test_a_typed_due_date_is_kept(self):
        self.assertEqual(self.sell(due_date=datetime.date(2026, 12, 10)).due_date, datetime.date(2026, 12, 10))

    def test_no_terms_means_due_on_the_invoice_date(self):
        self.assertEqual(self.sell(partner=make_partner('عميل من غير مدة', payment_terms_days=0)).due_date,
                         datetime.date(2026, 12, 1))

    def test_split_with_a_credit_part_gets_it_and_cash_does_not(self):
        inv = make_invoice(self.w, lines=[(self.w.product, 1, 100)], payment_type='SPLIT', partner=self.customer,
                           date=datetime.date(2026, 12, 1), confirm=False, treasury=self.w.treasury)
        from apps.tenant.invoicing.models import Invoice
        from apps.tenant.services.invoice_service import confirm_invoice
        Invoice.objects.filter(pk=inv.pk).update(paid_cash=D('40'), paid_credit=inv.total_amount - D('40'))
        confirm_invoice(inv.id)
        inv.refresh_from_db()
        self.assertEqual(inv.due_date, datetime.date(2026, 12, 31))
        self.assertIsNone(self.sell(payment_type='CASH').due_date)
        assertInventoryMatchesLedger(self)

    def test_a_cash_sale_turned_into_credit_gets_the_terms(self):
        from apps.tenant.services.invoice_service import update_invoice_payment_method
        inv = self.sell(payment_type='CASH')
        update_invoice_payment_method(inv.id, 'CREDIT', user=self.w.admin)
        inv.refresh_from_db()
        self.assertEqual(inv.due_date, datetime.date(2026, 12, 31))
