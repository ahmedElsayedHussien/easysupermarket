"""«تسويات معلّقة»: every posted voucher / return without an invoice with money «تحت الحساب» — gone when fully
settled, kept with the rest when partly, back after an undo; the dashboard card counts them."""
import datetime
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from apps.tenant.accounting.allocation_services import allocate, unallocate
from apps.tenant.accounting.models import Voucher
from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_partner, make_user)


class PendingSettlementsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        make_invoice(cls.w, invoice_type='PURCHASE', lines=[(cls.w.product, 100, 1)], payment_type='CREDIT')

    def setUp(self):
        login(self.client, self.w.admin)
        self.c = make_partner('عميل معلّق')
        self.inv = make_invoice(self.w, lines=[(self.w.product, 1, D('1000'))], payment_type='CREDIT', partner=self.c)
        self.v = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D('1000'), partner=self.c,
                                        account=self.c.receivable_account, payment_method=Voucher.CASH,
                                        treasury=self.w.treasury, branch=self.w.branch, date=datetime.date.today(),
                                        description='تحصيل')
        self.v.confirm_voucher()

    def pending(self):
        r = self.client.get(reverse('accounting:pending_settlements'), {'partner': self.c.pk})
        self.assertEqual(r.status_code, 200)
        return [(d['number'], d['unallocated']) for d in r.context['rows']]

    def test_the_life_of_a_pending_voucher(self):
        number = self.v.voucher_number
        self.assertEqual(self.pending(), [(number, D('1000'))])
        allocate(self.v, {self.inv.pk: D('400')}, self.w.admin)
        self.assertEqual(self.pending(), [(number, D('600'))])               # the rest stays
        allocate(self.v, {self.inv.pk: D('600')}, self.w.admin)
        self.assertEqual(self.pending(), [])                                 # fully settled: gone
        unallocate(self.v, self.inv, D('250'), self.w.admin, reason='غلط')
        self.assertEqual(self.pending(), [(number, D('250'))])               # back after the undo
        assertInventoryMatchesLedger(self)

    def test_the_dashboard_card_and_the_permission(self):
        r = self.client.get(reverse('accounting:accounting_dashboard'))
        count, total = r.context['pending_settlements']
        self.assertGreaterEqual(count, 1)
        self.assertGreaterEqual(total, D('1000'))
        self.assertContains(r, 'تحت الحساب ما اتسوّاش')
        clerk = make_user('clerk_pending', perms=('accounting.view_voucher',))
        login(self.client, clerk)
        r = self.client.get(reverse('accounting:pending_settlements'))
        self.assertNotEqual(r.status_code, 200)
        assertInventoryMatchesLedger(self)

    def test_the_settle_button_opens_the_document(self):
        r = self.client.get(reverse('accounting:pending_settlements'), {'partner': self.c.pk})
        self.assertContains(r, reverse('accounting:voucher_detail', args=[self.v.pk]) + '#settleBox')
        assertInventoryMatchesLedger(self)
