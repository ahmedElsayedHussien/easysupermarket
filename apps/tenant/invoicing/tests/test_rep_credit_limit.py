"""حد الآجل للمندوب: what the rep's credit sales still owe (rep_credit_exposure), checked against SalesRep.credit_limit."""
from decimal import Decimal as D

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, make_invoice, make_partner,
                                              make_user)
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

    def setUp(self):
        from apps.tenant.inventory.models import Product
        Product.objects.filter(pk=self.w.product.pk).update(sale_price=D('100'), tax_rate=D('0'))
        self.w.product.refresh_from_db()
        self.load(2000, cost=1)
        self.set_limit(D('100000'))
        self.c1 = make_partner('عميل المندوب 1')
        self.c2 = make_partner('عميل المندوب 2')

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
