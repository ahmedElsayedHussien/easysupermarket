"""مراجعة سجل التعديلات: المندوب (العمولة والتارجت والعربية)، العروض، الأصول، القروض، المعدات والإيجار، خطوط السير."""
from decimal import Decimal as D

from django.test import TestCase

from apps.tenant.core.audit import TRACKED
from apps.tenant.core.models import AuditLog
from apps.tenant.core.tests.factories import build_world, make_user


def last(obj, action='UPDATE'):
    return AuditLog.objects.filter(object_id=str(obj.pk), action=action,
                                   content_type__model=obj._meta.model_name).latest('id')


class AuditReviewTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def rep(self):
        from apps.tenant.invoicing.models import SalesRep
        user = make_user(role='SALES_REP', branch=self.w.branch)
        return SalesRep.objects.create(employee=user.employee_profile, commission_rate=D('2'))

    def test_a_reps_commission_rate_change_is_logged_old_and_new(self):
        rep = self.rep()
        self.assertTrue(AuditLog.objects.filter(object_id=str(rep.pk), action='CREATE',
                                                content_type__model='salesrep').exists())
        rep.commission_rate = D('3.5')
        rep.monthly_target = D('50000')
        rep.save()
        changes = last(rep).changes
        rate = [v for k, v in changes.items() if 'عمولة' in k or 'commission' in k]
        self.assertEqual(len(rate), 1)
        self.assertEqual([D(str(x)) for x in rate[0]], [D('2'), D('3.5')])
        self.assertEqual(len(changes), 2)                                  # the target too

    def test_route_stops_are_logged_when_added_and_removed(self):
        from apps.tenant.invoicing.models import RouteStop
        stop = RouteStop.objects.create(rep=self.rep(), partner=self.w.customer, weekday=0, sequence=1)
        last(stop, 'CREATE')
        pk = stop.pk
        stop.delete()
        self.assertTrue(AuditLog.objects.filter(object_id=str(pk), action='DELETE',
                                                content_type__model='routestop').exists())

    def test_the_equipment_and_the_rental_return_are_logged(self):
        from apps.tenant.rentals.models import Equipment, Rental
        eq = Equipment.objects.create(name='خلاطة', code='EQ-AUD', daily_rate=D('100'))
        eq.daily_rate = D('120')
        eq.save()
        self.assertEqual(len(last(eq).changes), 1)
        r = Rental.objects.create(equipment=eq, customer=self.w.customer, days_rented=1,
                                  payment_method=Rental.PAYMENT_CREDIT, created_by=self.w.admin)
        r.post_rental(user=self.w.admin)
        r.return_equipment(user=self.w.admin)
        self.assertIn('الحالة', last(r).changes)

    def test_the_review_models_are_tracked(self):
        for label in ('pricing.Promotion', 'accounting.FixedAsset', 'accounting.Loan', 'rentals.Equipment',
                      'rentals.Rental', 'invoicing.RouteStop', 'invoicing.SalesRep'):
            self.assertIn(label, TRACKED)
        self.assertIn('commission_rate', TRACKED['invoicing.SalesRep']['fields'])
        self.assertIn('useful_life_years', TRACKED['accounting.FixedAsset']['fields'])
        self.assertIn('sales_rep', TRACKED['partners.Partner']['fields'])
