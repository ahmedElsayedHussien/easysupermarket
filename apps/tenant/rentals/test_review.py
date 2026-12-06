"""مراجعة الإيجارات: المعدة في سجل الأصول، قيد المعدة الافتتاحي بتاريخه، وفلوس الإرجاع النقدي."""
import datetime
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.core.tests.factories import build_world, login
from apps.tenant.rentals.models import Equipment, Rental

TODAY = timezone.localdate()


class EquipmentAssetTests(TestCase):
    """5) a new equipment is a fixed asset booked by its cost source; 6) an old one's opening at its date."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def create(self, **kw):
        login(self.client, self.w.admin)
        data = {'name': 'سقالة', 'code': f'EQ-{Equipment.objects.count() + 1}', 'purchase_cost': '3000',
                'daily_rate': '50', 'is_active': 'on', 'cost_source': 'OPENING', 'useful_life_years': '5'}
        data.update(kw)
        return self.client.post(reverse('rentals:equipment_create'), data)

    def test_an_opening_equipment_enters_the_register_at_its_opening_date(self):
        start = datetime.date(TODAY.year, 1, 1)
        self.create(opening_balance_date=start.isoformat())
        eq = Equipment.objects.get(name='سقالة')
        self.assertIsNotNone(eq.fixed_asset_id)
        from apps.tenant.accounting.asset_services import opening_entry
        e = opening_entry(eq.fixed_asset)
        self.assertEqual((e.date, e.status), (start, 'POSTED'))

    def test_a_cash_equipment_never_takes_the_treasury_below_zero(self):
        r = self.create(cost_source='TREASURY', treasury=self.w.treasury.pk)
        self.assertContains(r, 'مش مكفي')
        self.assertFalse(Equipment.objects.filter(name='سقالة').exists())

    def test_an_old_equipment_s_opening_entry_is_dated_its_opening_date(self):
        start = datetime.date(TODAY.year, 2, 1)
        eq = Equipment.objects.create(name='قديمة', code='EQ-OLD', daily_rate=D('10'), purchase_cost=D('900'),
                                      opening_balance_date=start)
        eq.post_opening_balance(user=self.w.admin)
        self.assertEqual(Equipment.objects.get(pk=eq.pk).opening_journal_entry.date, start)
        login(self.client, self.w.admin)
        page = self.client.get(reverse('rentals:equipment_list'))
        self.assertContains(page, 'مش مربوطة بسجل الأصول')


class RefundGuardTests(TestCase):
    """7) the net refund paid in cash never takes the treasury below zero."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_a_cash_refund_beyond_the_treasury_is_refused(self):
        eq = Equipment.objects.create(name='خلاطة', code='EQ-R', daily_rate=D('100'))
        r = Rental.objects.create(equipment=eq, customer=self.w.customer, days_rented=3,
                                  payment_method=Rental.PAYMENT_CREDIT, created_by=self.w.admin)
        r.post_rental(user=self.w.admin)
        r.refresh_from_db()
        with self.assertRaisesMessage(ValidationError, 'مش مكفي'):
            r.return_equipment(refund_amount='200', refund_method='cash', treasury=self.w.treasury, user=self.w.admin)
        self.assertEqual(Rental.objects.get(pk=r.pk).status, Rental.STATUS_ACTIVE)
