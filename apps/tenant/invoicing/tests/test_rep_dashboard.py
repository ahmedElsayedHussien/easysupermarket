"""لوحة المناديب: the cards show what the other screens show, computed for all reps at once."""
from decimal import Decimal as D

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.tenant.core.tests.factories import assertInventoryMatchesLedger, login, make_partner, make_user
from apps.tenant.invoicing import route_services as svc
from apps.tenant.invoicing import van_services as van
from apps.tenant.invoicing.models import SalesRep
from apps.tenant.invoicing.rep_dashboard import rep_dashboard
from apps.tenant.invoicing.tests.test_rep_routes import _VisitsBase


def extra_rep(w, username):
    user = make_user(username, role='SALES_REP', branch=w.branch, perms=('invoicing.use_rep_app',))
    rep = SalesRep.objects.create(employee=user.employee_profile, source_warehouse=w.warehouse)
    van.ensure_rep_setup(rep, create_van=True, create_treasury=True)
    rep.refresh_from_db()
    return rep


class RepDashboardTests(_VisitsBase):

    def card(self):
        reps = SalesRep.objects.filter(pk=self.rep.pk).select_related('treasury')
        return rep_dashboard(reps, self.today)['cards'][0]

    def test_the_card_equals_the_reps_page_and_app(self):
        from apps.tenant.invoicing.models import SalesRep as SR
        SR.objects.filter(pk=self.rep.pk).update(credit_limit=D('1000'))
        self.rep.refresh_from_db()
        self.sell(self.cs[0])                                     # cash 100
        self.sell(self.cs[1], payment='CREDIT')                   # credit 100
        self.collect(self.cs[1], '40')
        svc.record_no_sale(self.rep, self.cs[2], self.today, 'CLOSED')
        c = self.card()
        page = svc.todays_visits(self.rep, self.today)
        self.assertEqual((c['visited'], c['planned']), (page['done'], page['total']))
        login(self.client, self.rep_user)
        home = self.client.get(reverse('invoicing:rep_app_home')).context
        self.assertEqual((c['sales_n'], c['sales_cash'] + c['sales_credit'], c['sales_credit']),
                         (home['day']['n'], home['day']['total'], home['day']['credit']))
        self.assertEqual(c['cash'], van.cash_balance(self.rep))
        self.assertEqual((c['credit_limit'], c['credit_used'], c['credit_available']),
                         (home['credit']['limit'], home['credit']['used'], home['credit']['available']))
        day = self.client.get(reverse('invoicing:rep_app_day')).context
        self.assertEqual(c['collected'], day['collected'])
        self.assertEqual((c['sales_cash'], c['sales_credit'], c['collected'], c['credit_used'], c['credit_pct']),
                         (D('100'), D('100'), D('40'), D('100'), D('10')))   # the 40 waits to be settled
        self.assertEqual((c['unsettled'], home['due']['on_account']), (D('40'), D('40')))
        self.assertIsNotNone(c['last_activity'])
        login(self.client, self.w.admin)
        r = self.client.get(reverse('invoicing:rep_dashboard'))
        mine = next(x for x in r.context['cards'] if x['rep'].pk == self.rep.pk)
        self.assertEqual(mine['visited'], c['visited'])
        self.assertContains(r, reverse('invoicing:rep_detail', args=[self.rep.pk]))
        assertInventoryMatchesLedger(self)

    def test_the_totals_add_the_cards(self):
        other = extra_rep(self.w, 'dash_other_rep')
        self.sell(self.cs[0])
        data = rep_dashboard(SalesRep.objects.filter(pk__in=[self.rep.pk, other.pk]).select_related('treasury'),
                             self.today)
        for k in ('planned', 'visited', 'sales_n', 'sales_cash', 'collected', 'cash', 'credit_used'):
            self.assertEqual(data['totals'][k], sum(c[k] for c in data['cards']), k)
        assertInventoryMatchesLedger(self)

    def test_the_same_queries_for_2_and_5_reps(self):
        reps = [self.rep] + [extra_rep(self.w, f'dash_rep_{i}') for i in range(4)]
        for r in reps[1:]:
            c = make_partner(f'عميل لوحة {r.pk}')
            svc.transfer_customers([c], r)
            c.refresh_from_db()
            svc.add_stop(r, c, svc.route_weekday(self.today))
        qs = lambda ids: SalesRep.objects.filter(pk__in=ids).select_related('treasury')       # noqa: E731
        rep_dashboard(qs([r.pk for r in reps[:2]]), self.today)                               # warm-up
        with CaptureQueriesContext(connection) as two:
            rep_dashboard(qs([r.pk for r in reps[:2]]), self.today)
        with self.assertNumQueries(len(two)):
            rep_dashboard(qs([r.pk for r in reps]), self.today)

    def test_permission_and_link(self):
        from apps.tenant.core.permission_catalog import ROLE_DEFAULTS
        self.assertEqual(sorted(role for role, codes in ROLE_DEFAULTS.items()
                                if 'invoicing.view_rep_dashboard' in codes), ['ACCOUNTANT', 'MANAGER'])
        login(self.client, make_user('dash_nobody', branch=self.w.branch, perms=('invoicing.view_salesrep',)))
        self.assertEqual(self.client.get(reverse('invoicing:rep_dashboard')).status_code, 302)
        login(self.client, self.w.admin)
        self.assertContains(self.client.get(reverse('invoicing:rep_list')), reverse('invoicing:rep_dashboard'))


class RepDashboardAlertsTests(_VisitsBase):
    """Phase 2: each alert on and off (every threshold is a setting; time-based ones for today, working hours)."""

    def settings(self, **values):
        from apps.tenant.core.models import SystemSetting
        s = SystemSetting.get_settings()
        for k, v in values.items():
            setattr(s, k, v)
        s.save()

    def at(self, hour, minute=0):
        import datetime
        from django.utils import timezone
        return timezone.make_aware(datetime.datetime.combine(self.today, datetime.time(hour, minute)))

    def codes(self, now=None, date=None):
        reps = SalesRep.objects.filter(pk=self.rep.pk).select_related('treasury')
        card = rep_dashboard(reps, date or self.today, now=now or self.at(10))['cards'][0]
        return [a['code'] for a in card['alerts']]

    def test_cash_in_hand(self):
        self.sell(self.cs[0])                                          # 100 cash
        self.assertNotIn('cash', self.codes())                         # 0 = off
        self.settings(rep_cash_alert_amount=D('50'))
        self.assertIn('cash', self.codes())
        self.settings(rep_cash_alert_amount=D('500'))
        self.assertNotIn('cash', self.codes())
        assertInventoryMatchesLedger(self)

    def test_credit_almost_used(self):
        SalesRep.objects.filter(pk=self.rep.pk).update(credit_limit=D('110'))
        self.sell(self.cs[0], payment='CREDIT')                        # 100 of 110 = 91%
        self.assertIn('credit', self.codes())
        SalesRep.objects.filter(pk=self.rep.pk).update(credit_limit=D('200'))       # 50%
        self.assertNotIn('credit', self.codes())
        SalesRep.objects.filter(pk=self.rep.pk).update(credit_limit=None)           # no limit
        self.assertNotIn('credit', self.codes())
        SalesRep.objects.filter(pk=self.rep.pk).update(credit_limit=D('0'))         # credit forbidden
        self.assertNotIn('credit', self.codes())
        assertInventoryMatchesLedger(self)

    def test_a_late_customer(self):
        import datetime
        from apps.tenant.invoicing.models import Invoice
        inv = self.sell(self.cs[0], payment='CREDIT')
        Invoice.objects.filter(pk=inv.pk).update(due_date=self.today - datetime.timedelta(days=20))
        self.assertNotIn('late', self.codes())          # lateness shows in the reports, never as a block / alert
        assertInventoryMatchesLedger(self)

    def test_no_activity(self):
        from apps.tenant.invoicing.models import Invoice
        self.assertNotIn('idle', self.codes(now=self.at(11)))         # 0 = off
        self.settings(rep_idle_alert_minutes=60)
        self.assertIn('idle', self.codes(now=self.at(11)))            # nothing since 9:00
        self.assertNotIn('idle', self.codes(now=self.at(9, 30)))
        self.assertNotIn('idle', self.codes(now=self.at(18)))         # after working hours
        self.assertNotIn('idle', self.codes(now=self.at(8)))          # before
        inv = self.sell(self.cs[0])
        Invoice.objects.filter(pk=inv.pk).update(created_at=self.at(10, 30))
        self.assertNotIn('idle', self.codes(now=self.at(11)))         # active 30 minutes ago
        self.assertIn('idle', self.codes(now=self.at(12)))
        assertInventoryMatchesLedger(self)

    def test_visits_behind(self):
        self.sell(self.cs[0])                                          # 1 of 5 visited
        self.assertNotIn('visits', self.codes(now=self.at(12)))       # before half of 9-17 (13:00)
        self.assertIn('visits', self.codes(now=self.at(14)))
        self.sell(self.cs[1])
        self.sell(self.cs[2])                                          # 3 of 5
        self.assertNotIn('visits', self.codes(now=self.at(14)))
        assertInventoryMatchesLedger(self)

    def test_time_alerts_only_for_today_and_the_filter(self):
        import datetime
        self.settings(rep_idle_alert_minutes=60, rep_cash_alert_amount=D('50'))
        yesterday = self.today - datetime.timedelta(days=1)
        self.assertNotIn('idle', self.codes(now=self.at(14), date=yesterday))
        self.assertNotIn('visits', self.codes(now=self.at(14), date=yesterday))
        self.settings(rep_idle_alert_minutes=0)
        self.sell(self.cs[0])                                          # cash 100 > 50: an alert
        quiet = extra_rep(self.w, 'dash_quiet_rep')
        reps = SalesRep.objects.filter(pk__in=[self.rep.pk, quiet.pk]).select_related('treasury')
        all_cards = rep_dashboard(reps, self.today, now=self.at(10))
        only = rep_dashboard(reps, self.today, now=self.at(10), alerts_only=True)
        self.assertEqual(len(all_cards['cards']), 2)
        self.assertEqual([c['rep'].pk for c in only['cards']], [self.rep.pk])
        self.assertEqual(only['totals'], all_cards['totals'])          # the totals stay for every rep
        login(self.client, self.w.admin)
        self.assertContains(self.client.get(reverse('invoicing:rep_dashboard')), 'اللي عليهم تنبيهات بس')
        assertInventoryMatchesLedger(self)


class RepDashboardRefreshAndDayTests(_VisitsBase):
    """Phase 3: the JSON of the auto-refresh = the page; a past day = the visits report of that day."""

    def test_the_json_equals_the_page(self):
        self.sell(self.cs[0])
        self.sell(self.cs[1], payment='CREDIT')
        self.collect(self.cs[1], '30')
        login(self.client, self.w.admin)
        page = self.client.get(reverse('invoicing:rep_dashboard')).context
        data = self.client.get(reverse('invoicing:rep_dashboard_data')).json()
        by_rep = {c['rep_id']: c for c in data['cards']}
        for card in page['cards']:
            j = by_rep[card['rep'].pk]
            for k in ('planned', 'visited', 'sales_n', 'pending_loading', 'pending_unloading'):
                self.assertEqual(j[k], card[k], k)
            for k in ('sales_cash', 'sales_credit', 'collected', 'cash', 'credit_used', 'overdue'):
                self.assertEqual(D(j[k]), card[k], k)
        self.assertEqual(D(data['totals']['cash']), page['totals']['cash'])
        self.assertIn('rep-card', data['html'])
        self.assertContains(self.client.get(reverse('invoicing:rep_dashboard')), 'visibilitychange')
        assertInventoryMatchesLedger(self)

    def test_a_past_day_equals_the_visits_report_and_its_cash_is_that_days(self):
        import datetime
        from apps.tenant.core.tests.factories import make_invoice
        yesterday = self.today - datetime.timedelta(days=1)
        for c in self.cs[:3]:
            svc.add_stop(self.rep, c, svc.route_weekday(yesterday))
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 5, 1)], payment_type='CREDIT')
        make_invoice(self.w, lines=[(self.w.product, 1, 100)], payment_type='CASH', partner=self.cs[0],
                     sales_rep=self.rep, date=yesterday, treasury=self.rep.treasury)
        self.sell(self.cs[3])                                            # today: cash 100 more
        reps = SalesRep.objects.filter(pk=self.rep.pk).select_related('treasury')
        card = rep_dashboard(reps, yesterday)['cards'][0]
        report = svc.rep_visits_report([self.rep], yesterday, yesterday)[0]
        self.assertEqual((card['planned'], card['visited']), (report['planned'], report['visited']))
        self.assertEqual((card['planned'], card['visited']), (3, 1))
        self.assertEqual(card['cash'], van.cash_balance(self.rep) - D('100'))   # the end of yesterday
        login(self.client, self.w.admin)
        r = self.client.get(reverse('invoicing:rep_dashboard'), {'date': yesterday.isoformat()})
        self.assertContains(r, 'يوم فات')
        self.assertNotContains(r, 'visibilitychange')                    # no refresh for a past day
        assertInventoryMatchesLedger(self)

    def test_the_future_is_today_and_the_json_needs_the_permission(self):
        import datetime
        login(self.client, self.w.admin)
        tomorrow = self.today + datetime.timedelta(days=1)
        r = self.client.get(reverse('invoicing:rep_dashboard_data'), {'date': tomorrow.isoformat()})
        self.assertEqual(r.json()['date'], self.today.isoformat())
        login(self.client, make_user('dash_json_nobody', branch=self.w.branch, perms=('invoicing.view_salesrep',)))
        self.assertEqual(self.client.get(reverse('invoicing:rep_dashboard_data')).status_code, 302)


class RepDashboardPastDayCreditTests(_VisitsBase):
    """A past day: the credit, its overdue part and the oldest delay as they stood at the end of that day."""

    def test_a_credit_invoice_paid_today_still_shows_on_yesterdays_card(self):
        import datetime
        from apps.tenant.core.tests.factories import make_invoice
        yesterday = self.today - datetime.timedelta(days=1)
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 5, 1)], payment_type='CREDIT')
        sale = make_invoice(self.w, lines=[(self.w.product, 1, 100)], payment_type='CREDIT', partner=self.cs[0],
                            sales_rep=self.rep, date=yesterday, due_date=yesterday - datetime.timedelta(days=3))
        from apps.tenant.accounting.allocation_services import allocate
        allocate(self.collect(self.cs[0], '100'), {sale.pk: D('100')}, self.w.admin)        # paid and settled today
        reps = SalesRep.objects.filter(pk=self.rep.pk).select_related('treasury')
        past = rep_dashboard(reps, yesterday)['cards'][0]
        now = rep_dashboard(reps, self.today)['cards'][0]
        self.assertEqual((past['credit_used'], past['overdue'], past['oldest_late']), (D('100'), D('100'), 3))
        self.assertEqual((now['credit_used'], now['overdue'], now['oldest_late']), (D('0'), D('0'), 0))
        self.assertEqual((past['unsettled'], now['unsettled']), (D('0'), D('0')))
        assertInventoryMatchesLedger(self)

    def test_pending_orders_say_now_on_a_past_day_only(self):
        import datetime
        login(self.client, self.w.admin)
        yesterday = (self.today - datetime.timedelta(days=1)).isoformat()
        self.assertContains(self.client.get(reverse('invoicing:rep_dashboard'), {'date': yesterday}), '(دلوقتي)')
        self.assertNotContains(self.client.get(reverse('invoicing:rep_dashboard')), '(دلوقتي)')
        self.assertNotIn('(دلوقتي)', self.client.get(reverse('invoicing:rep_dashboard_data')).json()['html'])


class OpenInvoicesAsOfTests(_VisitsBase):
    """open_invoices(as_of=…) is a real cut at the end of that day: later invoices, returns and receipts left out."""

    def test_later_invoices_and_payments_are_left_out(self):
        import datetime
        from apps.tenant.accounting.allocation_services import open_invoices
        from apps.tenant.core.tests.factories import make_invoice
        two_days_ago = self.today - datetime.timedelta(days=2)
        yesterday = self.today - datetime.timedelta(days=1)
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 5, 1)], payment_type='CREDIT')
        old = make_invoice(self.w, lines=[(self.w.product, 1, 100)], payment_type='CREDIT', partner=self.cs[1],
                           date=two_days_ago)
        make_invoice(self.w, lines=[(self.w.product, 1, 50)], payment_type='CREDIT', partner=self.cs[1])   # today
        self.collect(self.cs[1], '30')                                   # today, not allocated to «old»
        then = open_invoices([self.cs[1]], 'SALE', as_of=yesterday)[self.cs[1].pk]
        self.assertEqual([(r['invoice'].pk, r['outstanding']) for r in then['rows']], [(old.pk, D('100'))])
        self.assertEqual(then['balance'], D('100'))
        now = open_invoices([self.cs[1]], 'SALE')[self.cs[1].pk]
        self.assertEqual(now['open_total'], D('150'))                    # the 30 stays «تحت الحساب»
        self.assertEqual((now['on_account'], now['balance']), (D('30'), D('120')))
        assertInventoryMatchesLedger(self)
