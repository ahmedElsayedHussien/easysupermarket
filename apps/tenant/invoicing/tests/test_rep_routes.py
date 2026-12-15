"""تخصيص العملاء للمناديب وخط السير."""
import datetime
import uuid
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import (test_reason, assertInventoryMatchesLedger, build_world, login, make_invoice,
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
                         (Partner.cash_customer(), 'عميل نقدي'),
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


from django.utils import timezone                                                         # noqa: E402

from apps.tenant.invoicing.tests.test_van_fixes import VanBase                            # noqa: E402


class _VisitsBase(VanBase):
    """A rep with five customers on today's route (no tests here)."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from apps.tenant.inventory.models import Product
        Product.objects.filter(pk=cls.w.product.pk).update(sale_price=D('100'), is_taxable=False)
        cls.w.product.refresh_from_db()
        cls.load(cls, 100, cost=1)
        cls.today = timezone.localdate()
        cls.cs = [make_partner(f'عميل زيارة {i}') for i in range(5)]
        svc.transfer_customers(cls.cs, cls.rep)
        for c in cls.cs:
            c.refresh_from_db()
            svc.add_stop(cls.rep, c, svc.route_weekday(cls.today))

    def setUp(self):
        login(self.client, self.rep_user)

    def sell(self, partner, payment='CASH'):
        from apps.tenant.invoicing import van_services as van
        return van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 1}], partner=partner,
                            payment=payment)

    def collect(self, partner, amount='50'):
        from apps.tenant.invoicing import van_services as van
        return van.rep_collect(self.rep, self.rep_user, partner, D(amount))

    def statuses(self):
        return svc.visit_status(self.rep, self.today, self.cs)



class TodaysVisitsTests(_VisitsBase):
    """Phase 2: «زيارات النهارده» — the status is computed from the day's invoices and receipts."""

    def test_every_status(self):
        c = self.cs
        self.sell(c[0])
        self.collect(c[1])
        self.sell(c[2], payment='CREDIT')
        self.collect(c[2])
        svc.record_no_sale(self.rep, c[3], self.today, 'CLOSED', user=self.rep_user)
        st = self.statuses()
        self.assertEqual([st[p.pk]['label'] for p in c],
                         ['اتباع', 'اتحصّل', 'اتباع واتحصّل', 'المحل مقفول', 'ما اتزارش'])
        self.assertEqual((st[c[2].pk]['sold'], st[c[2].pk]['collected']), (True, True))
        r = self.client.get(reverse('invoicing:rep_app_visits'))
        self.assertEqual([x['label'] for x in r.context['v']['planned']],
                         ['اتباع', 'اتحصّل', 'اتباع واتحصّل', 'المحل مقفول', 'ما اتزارش'])
        self.assertEqual((r.context['v']['done'], r.context['v']['total']), (4, 5))
        third = r.context['v']['planned'][2]                # 100 on credit; the 50 collected waits to be settled
        self.assertEqual((third['owed'], third['on_account']), (D('100'), D('50')))
        home = self.client.get(reverse('invoicing:rep_app_home'))
        self.assertContains(home, '4 من 5')
        assertInventoryMatchesLedger(self)

    def test_cancelling_the_invoice_brings_the_status_back(self):
        from apps.tenant.core.tests.factories import cancel_invoice
        inv = self.sell(self.cs[0])
        self.assertEqual(self.statuses()[self.cs[0].pk]['label'], 'اتباع')
        cancel_invoice(inv.id, user=self.w.admin)
        self.assertEqual(self.statuses()[self.cs[0].pk]['label'], 'ما اتزارش')
        assertInventoryMatchesLedger(self)

    def test_a_shortage_invoice_is_not_a_sale(self):
        from apps.tenant.partners.models import rep_shortage_partner
        shortage = rep_shortage_partner()
        make_invoice(self.w, lines=[(self.w.product, 1, 15)], partner=shortage, sales_rep=self.rep,
                     warehouse=self.rep.van_warehouse, treasury=self.rep.treasury)
        self.assertEqual(svc.visit_status(self.rep, self.today, [shortage])[shortage.pk]['label'], 'ما اتزارش')
        self.assertEqual(svc.todays_visits(self.rep, self.today)['outside'], [])
        assertInventoryMatchesLedger(self)

    def test_a_visit_off_the_route_is_listed_below(self):
        stranger = make_partner('عميل خارج الخط')
        self.sell(stranger)
        v = svc.todays_visits(self.rep, self.today)
        self.assertEqual([(x['partner'].pk, x['label']) for x in v['outside']], [(stranger.pk, 'اتباع')])
        assertInventoryMatchesLedger(self)

    def test_no_sale_reasons_from_the_page(self):
        url = reverse('invoicing:rep_app_visits')
        r = self.client.post(url, {'partner': self.cs[4].pk, 'reason': 'OTHER', 'note': ''}, follow=True)
        self.assertContains(r, 'لازم تكتب ملاحظة')
        self.client.post(url, {'partner': self.cs[4].pk, 'reason': 'REFUSED'})
        self.client.post(url, {'partner': self.cs[4].pk, 'reason': 'OTHER', 'note': 'هيطلب بكرة'})   # same day: edited
        from apps.tenant.invoicing.models import RepVisit
        self.assertEqual(list(RepVisit.objects.filter(rep=self.rep, partner=self.cs[4]).values_list('reason', 'note')),
                         [('OTHER', 'هيطلب بكرة')])

    def test_no_route_today(self):
        RouteStop.objects.filter(rep=self.rep).delete()
        r = self.client.get(reverse('invoicing:rep_app_visits'))
        self.assertContains(r, 'مفيش خط سير النهارده')
        self.assertContains(self.client.get(reverse('invoicing:rep_app_home')), 'مفيش خط سير النهارده')

    def test_a_fixed_number_of_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        svc.visit_status(self.rep, self.today, self.cs[:1])                 # warm-up (one-time lookups)
        with CaptureQueriesContext(connection) as one:
            svc.visit_status(self.rep, self.today, self.cs[:1])
        with self.assertNumQueries(len(one)):
            svc.visit_status(self.rep, self.today, self.cs)

    def test_the_bottom_bar_links_to_it(self):
        self.assertContains(self.client.get(reverse('invoicing:rep_app_home')),
                            f'href="{reverse("invoicing:rep_app_visits")}"')


def set_assigned_only(on):
    from apps.tenant.core.models import SystemSetting
    s = SystemSetting.get_settings()
    s.rep_sell_assigned_only = on
    s.save()


class AssignedOnlyTests(VanBase):
    """Phase 3: «المندوب يبيع لعملائه بس» — the rep app only; the POS, the shop and the office never."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from apps.tenant.inventory.models import Product
        Product.objects.filter(pk=cls.w.product.pk).update(sale_price=D('100'), is_taxable=False)
        cls.w.product.refresh_from_db()
        cls.load(cls, 100, cost=1)
        cls.other = make_rep(cls.w, 'assigned_other_rep')
        cls.mine, cls.theirs, cls.free = make_partner('عميلي'), make_partner('عميل غيري'), make_partner('عميل حر')
        svc.transfer_customers([cls.mine], cls.rep)
        svc.transfer_customers([cls.theirs], cls.other)
        for p in (cls.mine, cls.theirs):
            p.refresh_from_db()

    def setUp(self):
        set_assigned_only(True)

    def sell(self, partner, payment='CASH'):
        from apps.tenant.invoicing import van_services as van
        return van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 1}], partner=partner,
                            payment=payment)

    def test_selling(self):
        for payment in ('CASH', 'CREDIT'):
            with self.subTest(payment), self.assertRaisesMessage(ValidationError, 'العميل ده تبع المندوب'):
                self.sell(self.theirs, payment)
        self.sell(self.mine, 'CREDIT')
        self.sell(self.free, 'CREDIT')
        self.assertEqual(self.sell(None).payment_type, 'CASH')                  # «عميل نقدي»: always
        assertInventoryMatchesLedger(self)

    def test_setting_off_is_the_old_behaviour(self):
        set_assigned_only(False)
        self.assertEqual(self.sell(self.theirs, 'CREDIT').partner_id, self.theirs.pk)
        assertInventoryMatchesLedger(self)

    def test_collecting(self):
        from apps.tenant.invoicing import van_services as van
        van.rep_collect(self.rep, self.rep_user, self.mine, D('10'))
        with self.assertRaisesMessage(ValidationError, 'العميل ده تبع المندوب'):
            van.rep_collect(self.rep, self.rep_user, self.theirs, D('10'))
        set_assigned_only(False)
        self.sell(self.theirs, 'CREDIT')                                          # owes on MY invoice
        set_assigned_only(True)
        v = van.rep_collect(self.rep, self.rep_user, self.theirs, D('60'))
        self.assertEqual(v.amount, D('60'))
        assertInventoryMatchesLedger(self)

    def test_returns(self):
        from apps.tenant.invoicing import van_services as van
        set_assigned_only(False)
        sale = self.sell(self.theirs, 'CREDIT')
        set_assigned_only(True)
        rows = [{'product_id': self.w.product.id, 'qty': 1}]
        ret = van.rep_return(self.rep, self.rep_user, rows, self.theirs, invoice=sale,
                             reason=test_reason('RETURN'))                        # his own invoice: allowed
        self.assertEqual(ret.invoice_type, 'RETURN_SALE')
        with self.assertRaisesMessage(ValidationError, 'العميل ده تبع المندوب'):
            van.rep_return(self.rep, self.rep_user, rows, self.theirs, without_invoice=True, reason=test_reason('RETURN'))
        assertInventoryMatchesLedger(self)

    def test_a_customer_added_from_the_app_is_his(self):
        from apps.tenant.partners.models import Partner
        from apps.tenant.core.tests.factories import add_perms
        set_assigned_only(False)
        add_perms(self.rep_user, 'partners.add_partner')
        login(self.client, self.rep_user)
        self.client.post(reverse('invoicing:rep_app_customers'), {'name': 'عميل جديد من التطبيق'})
        self.assertEqual(Partner.objects.get(name='عميل جديد من التطبيق').sales_rep_id, self.rep.pk)

    def test_the_customers_list(self):
        login(self.client, self.rep_user)
        url = reverse('invoicing:rep_app_customers') + '?json=1'
        set_assigned_only(False)
        names = [x['name'] for x in self.client.get(url).json()['items']]
        mine, free, theirs = names.index('عميلي'), names.index('عميل حر'), names.index('عميل غيري')
        self.assertLess(mine, free)
        self.assertLess(free, theirs)
        set_assigned_only(True)
        names = [x['name'] for x in self.client.get(url).json()['items']]
        self.assertIn('عميلي', names)
        self.assertIn('عميل حر', names)
        self.assertNotIn('عميل غيري', names)

    def test_guard_the_pos_and_the_office_are_never_affected(self):
        import json
        from apps.tenant.invoicing.models import Invoice, POSSession
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 10, 1)], payment_type='CREDIT')
        POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.admin)
        login(self.client, self.w.admin)
        r = self.client.post(reverse('invoicing:complete_sale'), content_type='application/json', data=json.dumps({
            'idempotency_key': str(uuid.uuid4()), 'partner_id': self.theirs.pk,
            'cart': [{'product_id': self.w.product.id, 'quantity': 1}], 'payment_type': 'CASH',
            'warehouse_id': self.w.warehouse.id, 'branch_id': self.w.branch.id, 'treasury_id': self.w.treasury.id,
            'invoice_type': 'SALE', 'discount_percentage': 0}))
        self.assertTrue(r.json().get('success'), r.json())
        office = make_invoice(self.w, lines=[(self.w.product, 1, 100)], payment_type='CREDIT', partner=self.theirs,
                              sales_rep=self.rep)                                 # an accountant's invoice tagged
        self.assertEqual(office.status, Invoice.POSTED)
        assertInventoryMatchesLedger(self)


class VisitsReportTests(_VisitsBase):
    """Phase 4: تقرير التزام الزيارات — the same rule as the rep's page (status_of)."""

    def report_row(self, date_from=None, date_to=None):
        return svc.rep_visits_report([self.rep], date_from or self.today, date_to or self.today)[0]

    def test_one_day_matches_the_reps_page(self):
        c = self.cs
        self.sell(c[0])
        self.collect(c[1])
        self.sell(c[2], payment='CREDIT')
        self.collect(c[2])
        svc.record_no_sale(self.rep, c[3], self.today, 'CLOSED', user=self.rep_user)
        self.sell(make_partner('عميل برا الخط'))
        page = svc.todays_visits(self.rep, self.today)
        row = self.report_row()
        labels = [x['label'] for x in page['planned']]
        self.assertEqual(row['planned'], page['total'])
        self.assertEqual(row['planned'] - row['not_visited'], page['done'])
        self.assertEqual(row['sold'], sum(1 for x in page['planned'] if x['sold']))
        self.assertEqual(row['collected'], sum(1 for x in page['planned'] if x['collected']))
        self.assertEqual(row['outside'], len(page['outside']))
        self.assertEqual((row['planned'], row['sold'], row['collected'], row['reason'], row['not_visited'],
                          row['outside'], row['compliance']), (5, 2, 2, 1, 1, 1, 80.0))
        self.assertEqual([m['partner'].pk for m in row['missed']], [c[4].pk])
        self.assertEqual(row['reasons'], [('المحل مقفول', 1)])
        self.assertEqual(labels.count('ما اتزارش'), row['not_visited'])
        assertInventoryMatchesLedger(self)

    def test_a_week_counts_every_route_day(self):
        import datetime as dt
        other_day = (svc.route_weekday(self.today) + 1) % 7
        svc.add_stop(self.rep, self.cs[0], other_day)                    # one more stop on another weekday
        row = self.report_row(self.today - dt.timedelta(days=6), self.today)
        self.assertEqual(row['planned'], 5 + 1)                          # 5 on today's weekday, 1 on the other
        self.assertEqual(row['not_visited'], 6)
        self.assertEqual(row['compliance'], 0.0)

    def test_the_screen_excel_and_permission(self):
        import io
        import openpyxl
        from apps.tenant.core.permission_catalog import ROLE_DEFAULTS
        self.sell(self.cs[0])
        login(self.client, self.w.admin)
        url = reverse('invoicing:rep_visits_report')
        r = self.client.get(url)
        self.assertContains(r, 'خط السير بحالته الحالية')
        row = next(x for x in r.context['rows'] if x['rep'].pk == self.rep.pk)
        self.assertEqual((row['planned'], row['sold']), (5, 1))
        x = self.client.get(url + '?export=xlsx')
        wb = openpyxl.load_workbook(io.BytesIO(x.content))
        self.assertEqual(wb.sheetnames, ['الالتزام', 'ما اتزارش', 'أسباب مفيش بيع'])
        self.assertEqual(sorted(role for role, codes in ROLE_DEFAULTS.items() if 'invoicing.view_rep_visits' in codes),
                         ['ACCOUNTANT', 'MANAGER'])
        login(self.client, make_user('visits_nobody', branch=self.w.branch, perms=('invoicing.view_salesrep',)))
        self.assertEqual(self.client.get(url).status_code, 302)
        assertInventoryMatchesLedger(self)

    def test_no_n_plus_one(self):
        import datetime as dt
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        others = [make_rep(self.w, f'visits_rep_{i}') for i in range(3)]
        svc.rep_visits_report([self.rep], self.today, self.today)        # warm-up
        with CaptureQueriesContext(connection) as one:
            svc.rep_visits_report([self.rep], self.today, self.today)
        with self.assertNumQueries(len(one)):
            svc.rep_visits_report([self.rep] + others, self.today - dt.timedelta(days=13), self.today)

    def test_a_too_long_period_is_refused(self):
        import datetime as dt
        with self.assertRaisesMessage(ValidationError, 'الفترة أطول'):
            svc.rep_visits_report([self.rep], self.today - dt.timedelta(days=200), self.today)


class RouteReviewFixTests(_VisitsBase):
    """After review: stopped customers are not planned; «مفيش بيع» only for a customer the rep is responsible for."""

    def stop_customer(self, partner):
        from apps.tenant.partners.models import Partner
        Partner.objects.filter(pk=partner.pk).update(is_active=False)

    def test_a_stopped_customer_is_not_planned_anywhere(self):
        self.stop_customer(self.cs[0])
        v = svc.todays_visits(self.rep, self.today)
        self.assertNotIn(self.cs[0].pk, [x['partner'].pk for x in v['planned']])
        self.assertEqual(v['total'], 4)
        row = svc.rep_visits_report([self.rep], self.today, self.today)[0]
        self.assertEqual((row['planned'], row['visited'], row['not_visited']), (4, 0, 4))
        login(self.client, self.w.admin)
        r = self.client.get(reverse('invoicing:rep_route', args=[self.rep.pk]))
        day = r.context['days'][svc.route_weekday(self.today)]
        self.assertEqual((len(day['stops']), day['active']), (5, 4))           # listed, not counted
        self.assertContains(r, 'موقوف')

    def test_no_sale_only_for_his_route_his_customers_or_unassigned(self):
        from apps.tenant.invoicing.tests.test_rep_routes import set_assigned_only
        other = make_rep(self.w, 'nosale_other_rep')
        theirs, free = make_partner('عميل المندوب التاني'), make_partner('عميل من غير مندوب')
        svc.transfer_customers([theirs], other)
        theirs.refresh_from_db()
        svc.record_no_sale(self.rep, self.cs[0], self.today, 'CLOSED')           # on his route today
        svc.record_no_sale(self.rep, free, self.today, 'NO_NEED')               # unassigned
        set_assigned_only(False)
        with self.assertRaisesMessage(ValidationError, 'العميل ده مش في خط سيرك ولا من عملائك'):
            svc.record_no_sale(self.rep, theirs, self.today, 'CLOSED')
        set_assigned_only(True)
        with self.assertRaisesMessage(ValidationError, f'العميل ده تبع المندوب {other}'):
            svc.record_no_sale(self.rep, theirs, self.today, 'CLOSED')

    def test_a_customer_moved_mid_day_leaves_the_old_reps_hands(self):
        other = make_rep(self.w, 'nosale_new_rep')
        svc.record_no_sale(self.rep, self.cs[1], self.today, 'CLOSED')
        svc.transfer_customers([self.cs[1]], other)
        self.cs[1].refresh_from_db()
        with self.assertRaisesMessage(ValidationError, 'مش في خط سيرك ولا من عملائك'):
            svc.record_no_sale(self.rep, self.cs[1], self.today, 'REFUSED')

    def test_the_partner_screen_takes_the_rep_from_the_users_branches(self):
        from apps.tenant.core.tests.factories import make_branch
        far_user = make_user('far_branch_rep', role='SALES_REP', branch=make_branch('فرع بعيد'))
        far = SalesRep.objects.create(employee=far_user.employee_profile, source_warehouse=self.w.warehouse)
        manager = make_user('branch_manager', role='MANAGER', branch=self.w.branch,
                            perms=('partners.change_partner', 'invoicing.manage_rep_routes'))
        login(self.client, manager)
        p = make_partner('عميل الفرع')
        url = reverse('partners:partner_edit', args=[p.pk])
        data = {'name': p.name, 'partner_type': 'CUSTOMER', 'opening_balance': '0', 'opening_balance_type': 'DEBIT'}
        r = self.client.post(url, dict(data, sales_rep=far.pk), follow=True)
        self.assertContains(r, 'مش من فروعك')
        p.refresh_from_db()
        self.assertIsNone(p.sales_rep_id)
        self.client.post(url, dict(data, sales_rep=self.rep.pk))
        p.refresh_from_db()
        self.assertEqual(p.sales_rep_id, self.rep.pk)


class VisitsReportPeriodTests(_VisitsBase):
    """The report never plans the future, and junk in the filters is ignored."""

    def test_a_period_ending_tomorrow_stops_today_and_says_so(self):
        import datetime as dt
        tomorrow = self.today + dt.timedelta(days=1)
        svc.add_stop(self.rep, self.cs[0], svc.route_weekday(tomorrow))
        login(self.client, self.w.admin)
        r = self.client.get(reverse('invoicing:rep_visits_report'),
                            {'from': self.today.isoformat(), 'to': tomorrow.isoformat()})
        self.assertEqual(r.context['date_to'], self.today)
        row = next(x for x in r.context['rows'] if x['rep'].pk == self.rep.pk)
        self.assertEqual(row['planned'], 5)                                      # tomorrow's stop not counted
        self.assertContains(r, 'النهارده لسه ما خلصش')

    def test_a_junk_rep_filter_is_ignored(self):
        login(self.client, self.w.admin)
        r = self.client.get(reverse('invoicing:rep_visits_report'), {'rep': "1' or 1=1"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context['rep_filter'], '')
