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
        SalesRep.objects.filter(pk=self.rep.pk).update(credit_limit=D('500'))
        self.rep.refresh_from_db()
        self.sell(self.c1, 1000)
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
