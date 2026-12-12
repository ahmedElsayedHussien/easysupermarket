"""حد الآجل للمندوب: what the rep's credit sales still owe (rep_credit_exposure), checked against SalesRep.credit_limit."""
from decimal import Decimal as D

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_partner, make_user)
from apps.tenant.invoicing.models import SalesRep
from apps.tenant.invoicing.rep_services import rep_credit_exposure


def make_rep(w, name, limit=None):
    user = make_user(name, role='SALES_REP', branch=w.branch)
    return SalesRep.objects.create(employee=user.employee_profile, source_warehouse=w.warehouse, credit_limit=limit)


def receipt(w, partner, amount):
    """A receipt at the shop, allocated to no invoice."""
    from apps.tenant.accounting.models import Voucher
    import datetime
    v = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D(str(amount)), partner=partner,
                               account=partner.receivable_account, payment_method=Voucher.CASH, treasury=w.treasury,
                               branch=w.branch, date=datetime.date.today(), description='تحصيل في المحل')
    v.confirm_voucher()
    return v


class CreditExposureTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        make_invoice(cls.w, invoice_type='PURCHASE', lines=[(cls.w.product, 10000, 1)], payment_type='CREDIT')

    def setUp(self):
        self.rep = make_rep(self.w, 'rep_credit_a', limit=D('100000'))
        self.c1 = make_partner('عميل آجل 1')
        self.c2 = make_partner('عميل آجل 2')

    def sell(self, partner, amount, rep='default', payment_type='CREDIT', **kw):
        rep = self.rep if rep == 'default' else rep
        return make_invoice(self.w, lines=[(self.w.product, amount / 100, 100)], payment_type=payment_type,
                            partner=partner, sales_rep=rep, **kw)

    def used(self, rep=None):
        rep = rep or self.rep
        return rep_credit_exposure([rep])[rep.pk]

    def test_credit_sales_to_two_customers(self):
        self.sell(self.c1, 50000)
        self.sell(self.c2, 30000)
        self.sell(self.c1, 7000, payment_type='CASH')                    # cash never counts
        self.sell(self.c2, 4000, rep=None)                               # a shop credit sale is not the rep's
        e = self.used()
        self.assertEqual((e['limit'], e['used'], e['available']), (D('100000'), D('80000'), D('20000')))
        assertInventoryMatchesLedger(self)

    def test_a_credit_return_off_his_invoice(self):
        sale = self.sell(self.c1, 50000)
        self.sell(self.c2, 30000)
        make_invoice(self.w, invoice_type='RETURN_SALE', lines=[(self.w.product, 50, 100)], payment_type='CREDIT',
                     partner=self.c1, sales_rep=self.rep, parent_invoice=sale)
        self.assertEqual(self.used()['used'], D('75000'))
        assertInventoryMatchesLedger(self)

    def test_an_unallocated_payment_at_the_shop(self):
        sale = self.sell(self.c1, 50000)
        self.sell(self.c2, 30000)
        make_invoice(self.w, invoice_type='RETURN_SALE', lines=[(self.w.product, 50, 100)], payment_type='CREDIT',
                     partner=self.c1, sales_rep=self.rep, parent_invoice=sale)
        receipt(self.w, self.c1, 10000)
        self.assertEqual(self.used()['used'], D('75000'))     # «تحت الحساب» until someone settles it
        from apps.tenant.accounting.allocation_services import allocate
        from apps.tenant.accounting.models import Voucher
        allocate(Voucher.objects.filter(partner=self.c1).latest('id'), {sale.pk: D('10000')}, self.w.admin)
        self.assertEqual(self.used()['used'], D('65000'))

    def test_no_limit_means_no_available_figure(self):
        free = make_rep(self.w, 'rep_credit_free')
        self.sell(self.c1, 1000, rep=free)
        e = self.used(free)
        self.assertEqual((e['limit'], e['used'], e['available']), (None, D('1000'), None))

    def test_used_over_the_limit_leaves_zero_available(self):
        self.sell(self.c1, 1000)
        SalesRep.objects.filter(pk=self.rep.pk).update(credit_limit=D('500'))   # lowered under what is used
        self.rep.refresh_from_db()
        self.assertEqual(self.used()['available'], D('0'))

    def test_the_same_number_of_queries_for_one_rep_and_for_ten(self):
        reps = [self.rep] + [make_rep(self.w, f'rep_credit_{i}', limit=D('1000')) for i in range(9)]
        for i, rep in enumerate(reps):
            self.sell(make_partner(f'عميل المندوب {i}'), 1000, rep=rep)
        with CaptureQueriesContext(connection) as one:
            rep_credit_exposure(reps[:1])
        with self.assertNumQueries(len(one)):
            result = rep_credit_exposure(reps)
        self.assertEqual({r.pk: result[r.pk]['used'] for r in reps}, {r.pk: D('1000') for r in reps})


from django.core.exceptions import ValidationError                                       # noqa: E402
from django.test import TransactionTestCase                                              # noqa: E402

from apps.tenant.invoicing import van_services as van                                    # noqa: E402
from apps.tenant.invoicing.tests.test_van_fixes import VanBase                           # noqa: E402


class CreditLimitAtSaleTests(VanBase):
    """Phase 2: the limit checked when the rep sells (and any sale tagged with him), his collections paying his
    own invoices first."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from apps.tenant.inventory.models import Product
        Product.objects.filter(pk=cls.w.product.pk).update(sale_price=D('100'), is_taxable=False)
        cls.w.product.refresh_from_db()
        cls.load(cls, 2000, cost=1)
        SalesRep.objects.filter(pk=cls.rep.pk).update(credit_limit=D('100000'))
        cls.rep.refresh_from_db()
        cls.c1 = make_partner('عميل المندوب 1')
        cls.c2 = make_partner('عميل المندوب 2')

    def set_limit(self, limit):
        SalesRep.objects.filter(pk=self.rep.pk).update(credit_limit=limit)
        self.rep.refresh_from_db()

    def sell(self, amount, partner=None, payment='CREDIT', paid=None):
        return van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': amount / 100}],
                            partner=partner or self.c1, payment=payment, paid_amount=paid)

    def exposure(self):
        return rep_credit_exposure([self.rep])[self.rep.pk]

    def test_up_to_the_limit_and_not_a_pound_more(self):
        self.assertEqual(self.sell(80000).total_amount, D('80000'))
        with self.assertRaisesMessage(ValidationError, 'حد الآجل 100,000.00 — المستخدم 80,000.00 — المتاح 20,000.00'):
            self.sell(30000, partner=self.c2)
        self.sell(20000, partner=self.c2)
        self.assertEqual(self.exposure()['used'], D('100000'))
        assertInventoryMatchesLedger(self)

    def test_a_collection_frees_room_for_more_credit(self):
        self.sell(80000)
        self.sell(20000, partner=self.c2)
        van.rep_collect(self.rep, self.rep_user, self.c1, D('25000'))
        self.assertEqual(self.exposure()['available'], D('25000'))
        self.sell(25000, partner=self.c2)
        self.assertEqual(self.exposure()['available'], D('0'))
        assertInventoryMatchesLedger(self)

    def test_his_collection_pays_his_invoice_not_an_older_shop_invoice(self):
        import datetime
        from apps.tenant.accounting.allocation_services import open_invoices
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 100, 1)], payment_type='CREDIT')
        shop = make_invoice(self.w, lines=[(self.w.product, 100, 100)], payment_type='CREDIT', partner=self.c1,
                            date=datetime.date.today() - datetime.timedelta(days=30))
        mine = self.sell(10000)
        v = van.rep_collect(self.rep, self.rep_user, self.c1, D('10000'))
        self.assertEqual([(a.invoice_id, a.amount) for a in v.allocations.all()], [(mine.id, D('10000'))])
        self.assertEqual(self.exposure()['used'], D('0'))
        still_open = {r['invoice'].id: r['outstanding'] for r in open_invoices([self.c1], 'SALE')[self.c1.id]['rows']}
        self.assertEqual(still_open, {shop.id: D('10000')})
        assertInventoryMatchesLedger(self)

    def test_more_than_his_invoices_leaves_the_rest_unallocated(self):
        mine = self.sell(10000)
        v = van.rep_collect(self.rep, self.rep_user, self.c1, D('12000'))
        self.assertEqual([(a.invoice_id, a.amount) for a in v.allocations.all()], [(mine.id, D('10000'))])

    def test_split_counts_only_its_credit_part(self):
        self.sell(80000)
        with self.assertRaisesMessage(ValidationError, 'المتاح 20,000.00'):
            self.sell(50000, partner=self.c2, payment='PARTIAL', paid=D('20000'))      # 30,000 on credit
        self.sell(50000, partner=self.c2, payment='PARTIAL', paid=D('30000'))          # 20,000 on credit: fits
        self.assertEqual(self.exposure()['used'], D('100000'))
        assertInventoryMatchesLedger(self)

    def test_cash_is_never_stopped(self):
        self.sell(100000)
        self.assertEqual(self.exposure()['available'], D('0'))
        self.assertEqual(self.sell(5000, payment='CASH').payment_type, 'CASH')
        assertInventoryMatchesLedger(self)

    def test_no_limit_no_check(self):
        self.set_limit(None)
        self.sell(150000)
        self.assertEqual(self.exposure()['used'], D('150000'))
        assertInventoryMatchesLedger(self)

    def test_a_shop_invoice_tagged_with_the_rep_is_checked_too(self):
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 400, 1)], payment_type='CREDIT')
        self.sell(90000)
        with self.assertRaisesMessage(ValidationError, 'حد الآجل'):
            make_invoice(self.w, lines=[(self.w.product, 200, 100)], payment_type='CREDIT', partner=self.c2,
                         sales_rep=self.rep)
        make_invoice(self.w, lines=[(self.w.product, 200, 100)], payment_type='CASH', partner=self.c2,
                     sales_rep=self.rep)                                                 # cash goes through
        assertInventoryMatchesLedger(self)


class CreditLimitRaceTests(TransactionTestCase):
    """Two credit sales of one rep at the same moment, each inside the limit alone, too much together:
    only one goes through (the rep's row is locked by check_rep_credit)."""

    def test_only_one_of_two_simultaneous_credit_sales_passes(self):
        from concurrent.futures import ThreadPoolExecutor
        from django.db import connection
        from apps.tenant.core.tests.test_concurrency import _isolated_world
        from apps.tenant.invoicing.models import Invoice
        from apps.tenant.services.invoice_service import confirm_invoice
        if connection.vendor != 'postgresql':
            self.skipTest('needs PostgreSQL row locks')
        w = _isolated_world()
        make_invoice(w, invoice_type='PURCHASE', lines=[(w.product, 1000, 1)], payment_type='CREDIT')
        user = make_user(role='SALES_REP', branch=w.branch)
        rep = SalesRep.objects.create(employee=user.employee_profile, source_warehouse=w.warehouse,
                                      credit_limit=D('1000'))
        drafts = [make_invoice(w, lines=[(w.product, 6, 100)], payment_type='CREDIT', sales_rep=rep,
                               partner=make_partner(), confirm=False) for _ in range(2)]
        tenant = getattr(connection, 'tenant', None)

        def attempt(i):
            try:
                if tenant is not None and hasattr(connection, 'set_tenant'):
                    connection.set_tenant(tenant)
                confirm_invoice(drafts[i].id)
                return 'OK'
            except ValidationError:
                return 'REFUSED'
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, range(2)))
        self.assertEqual(sorted(outcomes), ['OK', 'REFUSED'])
        self.assertEqual(Invoice.objects.filter(sales_rep=rep, status=Invoice.POSTED).count(), 1)
        self.assertEqual(rep_credit_exposure([rep])[rep.pk]['used'], D('600'))


from django.urls import reverse                                                          # noqa: E402


class CreditLimitScreenTests(VanBase):
    """Phase 3: «حدود آجل المناديب» — one table, one save, audited, refused without the permission."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from apps.tenant.inventory.models import Product
        from apps.tenant.core.tests.factories import login
        Product.objects.filter(pk=cls.w.product.pk).update(sale_price=D('100'), is_taxable=False)
        cls.w.product.refresh_from_db()
        cls.load(cls, 2000, cost=1)
        cls.c1 = make_partner('عميل الشاشة')

    def setUp(self):
        from apps.tenant.core.tests.factories import login
        self.url = reverse('core:rep_credit_limits')
        login(self.client, self.w.admin)

    def save(self, value, follow=True):
        import uuid
        return self.client.post(self.url, {f'limit_{self.rep.pk}': value, 'idempotency_key': str(uuid.uuid4())},
                                follow=follow)

    def sell(self, amount):
        return van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': amount / 100}],
                            partner=self.c1, payment='CREDIT')

    def msgs(self, r, level):
        return [str(m) for m in r.context['messages'] if m.level_tag == level]

    def test_the_admin_sets_a_limit_and_the_rep_is_checked_by_it_at_once(self):
        r = self.save('100000')
        self.assertTrue(self.msgs(r, 'success'))
        self.rep.refresh_from_db()
        self.assertEqual(self.rep.credit_limit, D('100000'))
        self.sell(100000)
        with self.assertRaisesMessage(ValidationError, 'حد الآجل'):
            self.sell(100)
        assertInventoryMatchesLedger(self)

    def test_the_table_shows_the_figures_of_rep_credit_exposure(self):
        self.save('100000')
        self.rep.refresh_from_db()
        self.sell(85000)
        r = self.client.get(self.url)
        row = next(x for x in r.context['rows'] if x['rep'].pk == self.rep.pk)
        e = rep_credit_exposure([self.rep])[self.rep.pk]
        self.assertEqual((row['limit'], row['used'], row['available']), (e['limit'], e['used'], e['available']))
        self.assertEqual((row['pct'], row['level']), (D('85'), 'yellow'))
        self.assertContains(r, 'lvl yellow')
        assertInventoryMatchesLedger(self)

    def test_the_change_is_in_the_audit_log(self):
        from django.contrib.contenttypes.models import ContentType
        from apps.tenant.core.models import AuditLog
        self.save('100000')
        self.save('50000')
        logs = AuditLog.objects.filter(content_type=ContentType.objects.get_for_model(SalesRep),
                                       object_id=str(self.rep.pk), action='UPDATE',
                                       changes__has_key='حد الآجل').order_by('id')   # the rep's other fields log too
        self.assertEqual(logs.count(), 2)
        last = logs.last()
        self.assertEqual(last.user, self.w.admin)
        old, new = last.changes['حد الآجل']
        self.assertEqual((D(str(old).replace(',', '')), D(str(new).replace(',', ''))), (D('100000'), D('50000')))

    def test_a_limit_under_what_is_used_is_saved_with_a_warning_and_credit_stops(self):
        self.sell(30000)                                     # no limit yet
        r = self.save('20000')
        self.assertTrue([m for m in self.msgs(r, 'warning') if 'البيع الآجل للمندوب هيقف' in m])
        self.rep.refresh_from_db()
        self.assertEqual(self.rep.credit_limit, D('20000'))
        with self.assertRaisesMessage(ValidationError, 'المتاح 0.00'):
            self.sell(100)
        assertInventoryMatchesLedger(self)

    def test_a_negative_limit_is_refused(self):
        r = self.save('-5')
        self.assertTrue([m for m in self.msgs(r, 'error') if 'صفر أو أكتر' in m])
        self.rep.refresh_from_db()
        self.assertIsNone(self.rep.credit_limit)

    def test_a_blank_box_means_no_limit(self):
        self.save('100000')
        self.save('')
        self.rep.refresh_from_db()
        self.assertIsNone(self.rep.credit_limit)

    def test_without_the_permission_no_screen_and_no_save(self):
        from apps.tenant.core.tests.factories import login
        clerk = make_user('credit_clerk', role='ACCOUNTANT', branch=self.w.branch, perms=('invoicing.view_salesrep',))
        login(self.client, clerk)
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.save('100000', follow=False)
        self.rep.refresh_from_db()
        self.assertIsNone(self.rep.credit_limit)

    def test_the_permission_is_in_the_catalog_for_the_manager_only_by_default(self):
        from apps.tenant.core.permission_catalog import ALL_PERMS, ROLE_DEFAULTS
        self.assertIn('invoicing.set_rep_credit_limit', ALL_PERMS)
        self.assertEqual([role for role, codes in ROLE_DEFAULTS.items() if 'invoicing.set_rep_credit_limit' in codes],
                         ['MANAGER'])

    def test_the_screen_explains_blank_and_zero(self):
        self.assertContains(self.client.get(self.url), 'فاضي = مفيش حد، صفر = ممنوع الآجل')

    def test_the_admin_dashboard_links_to_it(self):
        self.assertContains(self.client.get(reverse('core:admin_dashboard')), self.url)


def fmt(value):
    """A money figure as the screens show it (floatformat:"2g" in the active locale)."""
    from django.template import Context, Template
    return Template('{{ x|floatformat:"2g" }}').render(Context({'x': value}))


class CreditLimitShownTests(VanBase):
    """Phase 4: the rep's app and the supervisor's screens show the figures of rep_credit_exposure."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from apps.tenant.inventory.models import Product
        Product.objects.filter(pk=cls.w.product.pk).update(sale_price=D('100'), is_taxable=False)
        cls.w.product.refresh_from_db()
        cls.load(cls, 2000, cost=1)
        SalesRep.objects.filter(pk=cls.rep.pk).update(credit_limit=D('100000'))
        cls.rep.refresh_from_db()
        van.rep_sale(cls.rep, cls.rep_user, [{'product_id': cls.w.product.id, 'qty': 600}],
                     partner=make_partner('عميل العرض'), payment='CREDIT')            # 60,000 used
        cls.expected = rep_credit_exposure([cls.rep])[cls.rep.pk]

    def as_rep(self):
        from apps.tenant.core.tests.factories import login
        login(self.client, self.rep_user)

    def as_admin(self):
        from apps.tenant.core.tests.factories import login
        login(self.client, self.w.admin)

    def test_the_rep_app_home_sell_and_day_show_his_figures(self):
        self.as_rep()
        self.assertEqual(self.expected['available'], D('40000'))
        for name in ('invoicing:rep_app_home', 'invoicing:rep_app_sell', 'invoicing:rep_app_day'):
            with self.subTest(name):
                r = self.client.get(reverse(name))
                self.assertEqual(r.context['credit'], self.expected)
                self.assertContains(r, fmt(D('40000')))
        assertInventoryMatchesLedger(self)

    def test_the_sell_screen_closes_credit_at_the_limit(self):
        van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 400}],
                     partner=make_partner('عميل الحد'), payment='CREDIT')              # up to the limit
        self.as_rep()
        r = self.client.get(reverse('invoicing:rep_app_sell'))
        self.assertContains(r, 'وصلت لحد الآجل')
        self.assertContains(r, 'data-p="CREDIT" disabled')
        self.assertContains(r, 'data-p="PARTIAL" disabled')
        assertInventoryMatchesLedger(self)

    def test_the_supervisor_list_and_rep_screen(self):
        self.as_admin()
        r = self.client.get(reverse('invoicing:rep_list'))
        row = next(x for x in r.context['rows'] if x['rep'].pk == self.rep.pk)
        self.assertEqual(row['credit'], self.expected)
        self.assertContains(r, f"{fmt(D('60000'))} / {fmt(D('100000'))}")
        r = self.client.get(reverse('invoicing:rep_detail', args=[self.rep.pk]))
        self.assertEqual(r.context['credit'], self.expected)
        self.assertContains(r, f"المتاح {fmt(D('40000'))}")

    def test_no_limit_says_so(self):
        SalesRep.objects.filter(pk=self.rep.pk).update(credit_limit=None)
        self.as_rep()
        self.assertContains(self.client.get(reverse('invoicing:rep_app_home')), 'مفيش حد')
        self.assertContains(self.client.get(reverse('invoicing:rep_app_sell')), 'الآجل: مفيش حد')
        self.as_admin()
        self.assertContains(self.client.get(reverse('invoicing:rep_detail', args=[self.rep.pk])), 'مفيش حد')


class CreditLimitOnPaymentChangeTests(VanBase):
    """Changing a posted rep sale's payment method: more credit is checked against the limit (the increase only),
    less credit never is."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from apps.tenant.inventory.models import Product
        Product.objects.filter(pk=cls.w.product.pk).update(sale_price=D('100'), is_taxable=False)
        cls.w.product.refresh_from_db()
        cls.load(cls, 2000, cost=1)
        SalesRep.objects.filter(pk=cls.rep.pk).update(credit_limit=D('100000'))
        cls.rep.refresh_from_db()
        cls.c1, cls.c2 = make_partner('عميل التغيير 1'), make_partner('عميل التغيير 2')

    def sell(self, amount, partner, payment):
        return van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': amount / 100}],
                            partner=partner, payment=payment)

    def test_cash_to_credit_over_the_limit_is_refused(self):
        from apps.tenant.services.invoice_service import update_invoice_payment_method
        self.sell(100000, self.c1, 'CREDIT')                                   # used = the whole limit
        cash = self.sell(30000, self.c2, 'CASH')
        with self.assertRaisesMessage(ValidationError, 'حد الآجل'):
            update_invoice_payment_method(cash.id, 'CREDIT', user=self.w.admin)
        cash.refresh_from_db()
        self.assertEqual((cash.payment_type, cash.paid_credit), ('CASH', D('0')))
        self.assertEqual(rep_credit_exposure([self.rep])[self.rep.pk]['used'], D('100000'))
        assertInventoryMatchesLedger(self)

    def test_only_the_increase_is_checked(self):
        from apps.tenant.services.invoice_service import update_invoice_payment_method
        self.sell(70000, self.c1, 'CREDIT')
        split = self.sell(40000, self.c2, 'CASH')
        update_invoice_payment_method(split.id, 'SPLIT', paid_cash=D('10000'), paid_credit=D('30000'),
                                      treasury_id=self.rep.treasury_id, user=self.w.admin)   # +30,000: fits
        self.assertEqual(rep_credit_exposure([self.rep])[self.rep.pk]['used'], D('100000'))
        assertInventoryMatchesLedger(self)

    def test_credit_to_cash_goes_through_even_over_the_limit(self):
        from apps.tenant.services.invoice_service import update_invoice_payment_method
        on_credit = self.sell(60000, self.c1, 'CREDIT')
        SalesRep.objects.filter(pk=self.rep.pk).update(credit_limit=D('10000'))   # now over his limit
        update_invoice_payment_method(on_credit.id, 'CASH', treasury_id=self.rep.treasury_id, user=self.w.admin)
        on_credit.refresh_from_db()
        self.assertEqual(on_credit.payment_type, 'CASH')
        self.assertEqual(rep_credit_exposure([self.rep])[self.rep.pk]['used'], D('0'))
        assertInventoryMatchesLedger(self)
