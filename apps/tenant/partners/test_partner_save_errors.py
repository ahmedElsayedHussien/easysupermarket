"""Saving a customer / supplier is ONE transaction with its sub-account and opening-balance entry: a ledger
error (missing parent account, closed period) refuses the save with a message — never swallowed, never a 500,
never a half-saved partner."""
import datetime

from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import build_world, login
from apps.tenant.partners.models import Partner


class PartnerSaveErrorTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        login(self.client, self.w.admin)

    def create(self, name, **extra):
        data = {'name': name, 'partner_type': 'CUSTOMER', 'opening_balance': '0', 'opening_balance_type': 'DEBIT'}
        data.update(extra)
        return self.client.post(reverse('partners:partner_create'), data, follow=True)

    def test_missing_parent_account_refuses_the_save(self):
        from apps.tenant.accounting.models import Account
        Account.objects.filter(code='1130').update(code='1130-OLD')                # the parent is gone
        r = self.create('عميل بلا حساب أب')
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'لم يتم حفظ الشريك')
        self.assertFalse(Partner.objects.filter(name='عميل بلا حساب أب').exists())  # nothing half-saved
        with self.assertRaises(ValueError):                                          # the model raises too
            Partner.objects.create(name='مباشر', partner_type='CUSTOMER')
        self.assertFalse(Partner.objects.filter(name='مباشر').exists())

    def test_opening_balance_in_a_closed_period_is_refused_not_a_500(self):
        from apps.tenant.accounting import periods
        periods.close_until(datetime.date(2025, 3, 31), self.w.admin, 'مارس')
        r = self.create('عميل رصيد قديم', opening_balance='500', opening_balance_date='2025-02-01')
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'لم يتم حفظ الشريك')
        self.assertFalse(Partner.objects.filter(name='عميل رصيد قديم').exists())

    def test_a_normal_customer_still_saves_with_its_account(self):
        r = self.create('عميل عادي', opening_balance='100', opening_balance_date=datetime.date.today().isoformat())
        self.assertEqual(r.status_code, 200)
        p = Partner.objects.get(name='عميل عادي')
        self.assertEqual(p.receivable_account.code, f'1130-{p.pk}')
        self.assertEqual(p.customer_balance, 100)
