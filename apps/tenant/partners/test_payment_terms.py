"""Payment terms: only the fixed list (0, 10 … 60), from the invoice date or from the month end — one rule,
partners.terms.compute_due_date. A term not in the list is refused on the card and on the model (API / import)."""
import datetime

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import build_world, login
from apps.tenant.partners.models import Partner
from apps.tenant.partners.terms import (BASIS_INVOICE_DATE, BASIS_MONTH_END, compute_due_date, round_up_term,
                                        clean_payment_terms)

D = datetime.date


class ComputeDueDateTests(SimpleTestCase):
    def test_from_invoice_date(self):
        self.assertEqual(compute_due_date(D(2026, 3, 5), 30, BASIS_INVOICE_DATE), D(2026, 4, 4))

    def test_from_month_end(self):
        self.assertEqual(compute_due_date(D(2026, 3, 5), 30, BASIS_MONTH_END), D(2026, 4, 30))
        self.assertEqual(compute_due_date(D(2026, 3, 25), 30, BASIS_MONTH_END), D(2026, 4, 30))
        self.assertEqual(compute_due_date(D(2026, 1, 15), 30, BASIS_MONTH_END), D(2026, 3, 2))
        self.assertEqual(compute_due_date(D(2027, 2, 10), 15, BASIS_MONTH_END), D(2027, 3, 15))

    def test_immediate_is_the_invoice_date(self):
        self.assertEqual(compute_due_date(D(2026, 3, 5), 0, BASIS_INVOICE_DATE), D(2026, 3, 5))

    def test_round_up(self):
        self.assertEqual(round_up_term(7), 10)
        self.assertEqual(round_up_term(33), 35)
        self.assertEqual(round_up_term(30), 30)
        self.assertEqual(round_up_term(90), 60)

    def test_only_the_list(self):
        with self.assertRaises(ValidationError):
            clean_payment_terms(33)
        with self.assertRaises(ValidationError):
            clean_payment_terms(30, 'WEEKLY')
        self.assertEqual(clean_payment_terms('45', BASIS_MONTH_END), (45, BASIS_MONTH_END))


class PartnerPaymentTermsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        login(self.client, self.w.admin)

    def create(self, name, **extra):
        data = {'name': name, 'partner_type': 'CUSTOMER', 'opening_balance': '0', 'opening_balance_type': 'DEBIT'}
        data.update(extra)
        return self.client.post(reverse('partners:partner_create'), data, follow=True)

    def test_the_card_saves_term_and_basis(self):
        self.create('عميل 45 نهاية شهر', payment_terms_days='45', payment_terms_basis=BASIS_MONTH_END)
        p = Partner.objects.get(name='عميل 45 نهاية شهر')
        self.assertEqual((p.payment_terms_days, p.payment_terms_basis), (45, BASIS_MONTH_END))

    def test_the_card_refuses_33(self):
        r = self.create('عميل 33', payment_terms_days='33')
        self.assertContains(r, 'مدة السداد لازم تكون واحدة من')
        self.assertFalse(Partner.objects.filter(name='عميل 33').exists())

    def test_the_model_refuses_33_from_any_path(self):        # the API / an import save through the model
        with self.assertRaises(ValidationError):
            Partner.objects.create(name='استيراد 33', partner_type='CUSTOMER', payment_terms_days=33)
        self.assertFalse(Partner.objects.filter(name='استيراد 33').exists())

    def test_edit_keeps_the_term_when_not_posted_and_changes_it_when_posted(self):
        self.create('عميل للتعديل', payment_terms_days='15')
        p = Partner.objects.get(name='عميل للتعديل')
        url = reverse('partners:partner_edit', args=[p.pk])
        self.client.post(url, {'name': p.name, 'partner_type': 'CUSTOMER'})
        p.refresh_from_db()
        self.assertEqual(p.payment_terms_days, 15)
        self.client.post(url, {'name': p.name, 'partner_type': 'CUSTOMER', 'payment_terms_days': '60',
                               'payment_terms_basis': BASIS_MONTH_END})
        p.refresh_from_db()
        self.assertEqual((p.payment_terms_days, p.payment_terms_basis), (60, BASIS_MONTH_END))

    def test_the_card_shows_both_fields_and_the_example(self):
        r = self.client.get(reverse('partners:partner_create'))
        self.assertContains(r, 'name="payment_terms_days"')
        self.assertContains(r, 'name="payment_terms_basis"')
        self.assertContains(r, 'من نهاية شهر الفاتورة')
        self.assertContains(r, 'termsExample')
