"""تخصيص العملاء للمناديب وخط السير."""
import datetime
import uuid
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_partner, make_user)
from apps.tenant.invoicing import route_services as svc
from apps.tenant.invoicing.models import RouteStop, SalesRep


def make_rep(w, username):
    user = make_user(username, role='SALES_REP', branch=w.branch)
    return SalesRep.objects.create(employee=user.employee_profile, source_warehouse=w.warehouse)


class RouteWeekdayTests(TestCase):
    def test_the_seven_days_in_egyptian_order(self):
        saturday = datetime.date(2026, 12, 5)
        self.assertEqual(saturday.weekday(), 5)
        self.assertEqual([svc.route_weekday(saturday + datetime.timedelta(days=i)) for i in range(7)],
                         [0, 1, 2, 3, 4, 5, 6])
        self.assertEqual([name for _, name in RouteStop.WEEKDAY_CHOICES],
                         ['السبت', 'الأحد', 'الاتنين', 'التلات', 'الأربع', 'الخميس', 'الجمعة'])


class AssignmentTests(TestCase):
    """Phase 1: customers given to reps, their route stops moving with them."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        self.a = make_rep(self.w, 'route_rep_a')
        self.b = make_rep(self.w, 'route_rep_b')
        self.c1, self.c2, self.c3 = (make_partner(f'عميل خط {i}') for i in (1, 2, 3))
        login(self.client, self.w.admin)

    def post(self, url, data):
        return self.client.post(url, dict(data, idempotency_key=str(uuid.uuid4())), follow=True)

    def test_only_real_customers_get_a_rep(self):
        from apps.tenant.partners.models import Partner, rep_shortage_partner
        for p, words in ((make_partner('مورد', partner_type='SUPPLIER'), 'مش عميل'),
                         (make_partner('عميل نقدي'), 'عميل نقدي'),
                         (rep_shortage_partner(), 'عجز مبيعات')):
            with self.subTest(p.name), self.assertRaisesMessage(ValidationError, words):
                svc.transfer_customers([p], self.a)
            p.sales_rep = self.a
            with self.subTest(p.name + ' save'), self.assertRaisesMessage(ValidationError, words):
                p.save()
            self.assertIsNone(Partner.objects.get(pk=p.pk).sales_rep_id)

    def test_bulk_assignment_from_the_screen_is_audited(self):
        from apps.tenant.core.models import AuditLog
        r = self.post(reverse('invoicing:rep_customer_assignment'),
                      {'action': 'assign', 'rep': self.a.pk, 'partner': [self.c1.pk, self.c2.pk, self.c3.pk]})
        self.assertContains(r, 'اتخصص 3 عميل')
        for c in (self.c1, self.c2, self.c3):
            c.refresh_from_db()
            self.assertEqual(c.sales_rep_id, self.a.pk)
            self.assertTrue(AuditLog.objects.filter(object_id=str(c.pk), changes__has_key='المندوب المسؤول').exists())

    def test_a_transfer_moves_the_stops_to_the_end_of_the_same_days(self):
        svc.transfer_customers([self.c1, self.c2], self.a)
        svc.transfer_customers([self.c3], self.b)
        for c in (self.c1, self.c2, self.c3):
            c.refresh_from_db()
        svc.add_stop(self.a, self.c1, 0)                      # A: السبت c1, c2 ; الاتنين c1
        svc.add_stop(self.a, self.c2, 0)
        svc.add_stop(self.a, self.c1, 2)
        svc.add_stop(self.b, self.c3, 0)                      # B: السبت c3
        svc.transfer_customers([self.c1], self.b)
        self.assertEqual(list(RouteStop.objects.filter(rep=self.a).values_list('weekday', 'partner_id')),
                         [(0, self.c2.pk)])
        self.assertEqual(list(RouteStop.objects.filter(rep=self.b).values_list('weekday', 'partner_id', 'sequence')),
                         [(0, self.c3.pk, 1), (0, self.c1.pk, 2), (2, self.c1.pk, 1)])
        svc.transfer_customers([self.c2], None)                # no rep: off every route
        self.assertFalse(RouteStop.objects.filter(partner=self.c2).exists())

    def test_move_all_customers_of_a_rep(self):
        svc.transfer_customers([self.c1, self.c2], self.a)
        self.c1.refresh_from_db()
        svc.add_stop(self.a, self.c1, 3)
        self.post(reverse('invoicing:rep_customer_assignment'),
                  {'action': 'move_all', 'from_rep': self.a.pk, 'to_rep': self.b.pk})
        self.assertEqual(set(self.b.customers.values_list('pk', flat=True)), {self.c1.pk, self.c2.pk})
        self.assertEqual(list(RouteStop.objects.filter(partner=self.c1).values_list('rep_id', 'weekday')),
                         [(self.b.pk, 3)])

    def test_a_stop_is_refused_for_a_customer_not_his_or_inactive(self):
        with self.assertRaisesMessage(ValidationError, 'مش من عملاء المندوب'):
            svc.add_stop(self.a, self.c1, 0)
        svc.transfer_customers([self.c1], self.a)
        self.c1.refresh_from_db()
        self.c1.is_active = False
        self.c1.save()
        with self.assertRaisesMessage(ValidationError, 'مش نشط'):
            svc.add_stop(self.a, self.c1, 0)

    def test_the_suggestion_picks_the_rep_who_sold_most_and_applies_nothing_by_itself(self):
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 200, 1)], payment_type='CREDIT')
        today = datetime.date.today()
        make_invoice(self.w, lines=[(self.w.product, 50, 100)], payment_type='CREDIT', partner=self.c1,
                     sales_rep=self.a, date=today - datetime.timedelta(days=120))    # big, but too old
        make_invoice(self.w, lines=[(self.w.product, 5, 100)], payment_type='CREDIT', partner=self.c1,
                     sales_rep=self.a, date=today - datetime.timedelta(days=10))
        make_invoice(self.w, lines=[(self.w.product, 9, 100)], payment_type='CREDIT', partner=self.c1,
                     sales_rep=self.b, date=today - datetime.timedelta(days=20))
        r = self.client.get(reverse('invoicing:rep_customer_assignment') + '?rep=none&suggest=1')
        row = next(p for p in r.context['rows'] if p.pk == self.c1.pk)
        self.assertEqual(row.suggestion[0].pk, self.b.pk)
        self.c1.refresh_from_db()
        self.assertIsNone(self.c1.sales_rep_id)                                     # only shown
        self.post(reverse('invoicing:rep_customer_assignment') + '?rep=none&suggest=1',
                  {'action': 'apply_suggestions', 'apply': [f'{self.c1.pk}:{self.b.pk}']})
        self.c1.refresh_from_db()
        self.assertEqual(self.c1.sales_rep_id, self.b.pk)
        assertInventoryMatchesLedger(self)

    def test_the_route_screen(self):
        svc.transfer_customers([self.c1, self.c2, self.c3], self.a)
        url = reverse('invoicing:rep_route', args=[self.a.pk])
        for c in (self.c1, self.c2):
            self.post(url, {'action': 'add', 'partner': c.pk, 'weekday': 1})
        r = self.post(url, {'action': 'add', 'partner': self.c1.pk, 'weekday': 1})
        self.assertContains(r, 'موجود في اليوم ده بالفعل')
        second = RouteStop.objects.get(rep=self.a, weekday=1, partner=self.c2)
        self.post(url, {'action': 'up', 'stop': second.pk})
        self.assertEqual(list(RouteStop.objects.filter(rep=self.a, weekday=1).values_list('partner_id', flat=True)),
                         [self.c2.pk, self.c1.pk])
        self.post(url, {'action': 'copy', 'from_weekday': 1, 'to_weekday': 4})
        self.assertEqual(list(RouteStop.objects.filter(rep=self.a, weekday=4).values_list('partner_id', flat=True)),
                         [self.c2.pk, self.c1.pk])
        r = self.client.get(url)
        self.assertEqual([c.pk for c in r.context['off_route']], [self.c3.pk])
        self.assertEqual([len(d['stops']) for d in r.context['days']], [0, 2, 0, 0, 2, 0, 0])

    def test_the_partner_screen_sets_the_rep_with_the_permission_only(self):
        url = reverse('partners:partner_edit', args=[self.c1.pk])
        r = self.client.get(url)
        self.assertContains(r, 'المندوب المسؤول')
        data = {'name': self.c1.name, 'partner_type': 'CUSTOMER', 'opening_balance': '0',
                'opening_balance_type': 'DEBIT', 'sales_rep': self.a.pk}
        self.client.post(url, data)
        self.c1.refresh_from_db()
        self.assertEqual(self.c1.sales_rep_id, self.a.pk)
        clerk = make_user('route_clerk', branch=self.w.branch, perms=('partners.change_partner',))
        login(self.client, clerk)
        self.assertNotContains(self.client.get(url), 'المندوب المسؤول')
        self.client.post(url, dict(data, sales_rep=self.b.pk))
        self.c1.refresh_from_db()
        self.assertEqual(self.c1.sales_rep_id, self.a.pk)                   # unchanged without the permission

    def test_permission_in_the_catalog_for_the_manager_and_screens_closed_without_it(self):
        from apps.tenant.core.permission_catalog import ALL_PERMS, ROLE_DEFAULTS
        self.assertIn('invoicing.manage_rep_routes', ALL_PERMS)
        self.assertIn('invoicing.manage_rep_routes', ROLE_DEFAULTS['MANAGER'])
        login(self.client, make_user('route_nobody', branch=self.w.branch, perms=('invoicing.view_salesrep',)))
        self.assertEqual(self.client.get(reverse('invoicing:rep_customer_assignment')).status_code, 302)
        self.assertEqual(self.client.get(reverse('invoicing:rep_route', args=[self.a.pk])).status_code, 302)

    def test_the_rep_screens_link_to_them(self):
        self.assertContains(self.client.get(reverse('invoicing:rep_list')), reverse('invoicing:rep_customer_assignment'))
        self.assertContains(self.client.get(reverse('invoicing:rep_detail', args=[self.a.pk])),
                            reverse('invoicing:rep_route', args=[self.a.pk]))
