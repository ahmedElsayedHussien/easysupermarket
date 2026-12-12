"""Due dates on sales AND purchases: fill_due_date through partners.terms.compute_due_date (the partner's term and
basis), credit only; a typed date is kept. The screens get the term + basis to fill the date themselves."""
import datetime
from decimal import Decimal as D

from django.test import TestCase

from apps.tenant.core.tests.factories import assertInventoryMatchesLedger, build_world, make_invoice, make_partner
from apps.tenant.partners.terms import BASIS_MONTH_END

DT = datetime.date


class DueDateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        make_invoice(cls.w, invoice_type='PURCHASE', lines=[(cls.w.product, 1000, 1)], payment_type='CREDIT')

    def buy(self, supplier, date, **kw):
        return make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 2, 5)], partner=supplier,
                            date=date, **kw)

    def test_a_credit_purchase_gets_the_suppliers_terms(self):
        supplier = make_partner('مورد 45 يوم', partner_type='SUPPLIER', payment_terms_days=45)
        inv = self.buy(supplier, DT(2026, 1, 1), payment_type='CREDIT')
        self.assertEqual(inv.due_date, DT(2026, 2, 15))
        assertInventoryMatchesLedger(self)

    def test_a_typed_purchase_due_date_is_kept(self):
        supplier = make_partner('مورد 45 يوم ب', partner_type='SUPPLIER', payment_terms_days=45)
        inv = self.buy(supplier, DT(2026, 1, 1), payment_type='CREDIT', due_date=DT(2026, 1, 20))
        self.assertEqual(inv.due_date, DT(2026, 1, 20))
        assertInventoryMatchesLedger(self)

    def test_a_cash_purchase_has_no_due_date(self):
        supplier = make_partner('مورد كاش', partner_type='SUPPLIER', payment_terms_days=45)
        self.assertIsNone(self.buy(supplier, DT(2026, 1, 1), payment_type='CASH').due_date)
        assertInventoryMatchesLedger(self)

    def test_a_sale_from_the_month_end(self):
        customer = make_partner('عميل نهاية شهر', payment_terms_days=30, payment_terms_basis=BASIS_MONTH_END)
        inv = make_invoice(self.w, lines=[(self.w.product, 1, 100)], payment_type='CREDIT', partner=customer,
                           date=DT(2026, 3, 5))
        self.assertEqual(inv.due_date, DT(2026, 4, 30))
        assertInventoryMatchesLedger(self)

    def test_the_screens_get_term_and_basis(self):
        from apps.tenant.invoicing.office_sale import customer_panel
        from apps.tenant.invoicing.rep_app import _customer_info
        customer = make_partner('عميل الشاشات', payment_terms_days=15, payment_terms_basis=BASIS_MONTH_END)
        panel = customer_panel(customer)
        self.assertEqual((panel['payment_terms_days'], panel['payment_terms_basis']), (15, BASIS_MONTH_END))
        self.assertIn('من نهاية الشهر', panel['payment_terms_label'])
        info = _customer_info(customer)
        self.assertEqual((info['payment_terms_days'], info['payment_terms_basis']), (15, BASIS_MONTH_END))
