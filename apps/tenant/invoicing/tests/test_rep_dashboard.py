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
                         (D('100'), D('100'), D('40'), D('60'), D('6')))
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
