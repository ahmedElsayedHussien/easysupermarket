"""مراجعة المبيعات 3: الإقفال والبيع ما يحصلوش في نفس اللحظة، المرتجع من غير فاتورة، والإقفال مع فواتير مسودة."""
import json
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import build_world, login, make_invoice, stock_in
from apps.tenant.invoicing.models import Invoice, POSSession
from apps.tenant.invoicing.tests.test_shift_drawer import put_cash


class Base(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        put_cash(cls.w.treasury, D('1000'))

    def setUp(self):
        stock_in(self.w.product, self.w.warehouse, 50, '4')

    def open_shift(self):
        c = login(self.client, self.w.cashier)
        c.post(reverse('invoicing:pos_open_shift'), {'treasury_id': self.w.treasury.pk})
        return POSSession.objects.get(user=self.w.cashier, status='OPEN')

    def close(self, s, actual, shown=None, **extra):
        data = {'session_id': s.pk, 'actual_balance': str(actual), **extra}
        if shown is not None:
            data['expected_shown'] = str(shown)
        return self.client.post(reverse('invoicing:pos_close_shift'), data, follow=True)


class CloseRaceTests(Base):
    """1) the close recomputes under the lock; a movement after the screen was shown refuses it."""

    def test_a_sale_after_the_screen_refuses_the_close_then_it_closes_clean(self):
        s = self.open_shift()
        shown = self.client.get(f"{reverse('invoicing:pos_close_shift')}?session_id={s.pk}").context['expected_balance']
        self.assertEqual(shown, D('1000'))
        make_invoice(self.w, lines=[(self.w.product, 2, 10)], payment_type='CASH', pos_session=s,
                     treasury=self.w.treasury)                             # lands while he counts
        r = self.close(s, shown, shown=shown)
        self.assertContains(r, 'حصلت حركة على الدرج وأنت بتقفل')
        s.refresh_from_db()
        self.assertEqual(s.status, POSSession.OPEN)
        shown = self.client.get(f"{reverse('invoicing:pos_close_shift')}?session_id={s.pk}").context['expected_balance']
        self.assertEqual(shown, D('1020'))
        self.close(s, shown, shown=shown)
        s.refresh_from_db()
        self.assertEqual((s.status, s.difference, s.closing_balance_expected), (POSSession.CLOSED, D('0'), D('1020')))

    def test_a_document_on_a_closed_shift_is_refused(self):
        from apps.tenant.accounting.models import Voucher
        s = self.open_shift()
        self.close(s, D('1000'), shown=D('1000'))
        v = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D('5'), partner=self.w.customer,
                                   account=self.w.customer.receivable_account, payment_method=Voucher.CASH,
                                   treasury=self.w.treasury, pos_session=s)
        with self.assertRaisesMessage(ValidationError, 'اتقفلت'):
            v.confirm_voucher()

    def test_the_screen_sends_what_it_showed(self):
        s = self.open_shift()
        r = self.client.get(f"{reverse('invoicing:pos_close_shift')}?session_id={s.pk}")
        self.assertContains(r, 'name="expected_shown" value="1000')


class DraftsOnCloseTests(Base):
    """3) a shift with draft invoices: the close is refused with their numbers, or they are cancelled first."""

    def test_drafts_refuse_the_close_or_are_cancelled_on_request(self):
        s = self.open_shift()
        draft = make_invoice(self.w, lines=[(self.w.product, 1, 10)], payment_type='CASH', pos_session=s,
                             confirm=False)
        r = self.close(s, D('1000'), shown=D('1000'))
        self.assertContains(r, draft.invoice_number)
        s.refresh_from_db()
        self.assertEqual(s.status, POSSession.OPEN)
        self.close(s, D('1000'), shown=D('1000'), cancel_drafts='1')
        s.refresh_from_db()
        self.assertEqual(s.status, POSSession.CLOSED)
        self.assertEqual(Invoice.objects.get(pk=draft.pk).status, Invoice.CANCELLED)


class ReturnNoInvoiceTests(Base):
    """2) the return without an invoice: no van, checked boxes, the drawer of the shift, money never below zero."""

    def post(self, **data):
        payload = {'partner_id': self.w.customer.id, 'warehouse_id': self.w.warehouse.id, 'payment_type': 'CASH',
                   'product_ids[]': [self.w.product.id], 'quantities[]': ['1'], 'prices[]': ['10'],
                   'uom_ids[]': ['']}
        payload.update(data)
        return self.client.post(reverse('invoicing:sales_return_no_invoice'), payload, follow=True)

    def returns(self):
        return Invoice.objects.filter(invoice_type=Invoice.RETURN_SALE, status=Invoice.POSTED)

    def setUp(self):
        super().setUp()
        login(self.client, self.w.admin)

    def test_a_van_warehouse_is_refused(self):
        from apps.tenant.core.tests.factories import make_user
        from apps.tenant.inventory.models import Warehouse
        from apps.tenant.invoicing.models import SalesRep
        van = Warehouse.objects.create(name='عربية', branch=self.w.branch)
        SalesRep.objects.create(employee=make_user(role='SALES_REP', branch=self.w.branch).employee_profile,
                                van_warehouse=van)
        self.post(warehouse_id=van.id, treasury_id=self.w.treasury.id)
        self.assertFalse(self.returns().exists())

    def test_a_missing_wallet_is_a_message(self):
        r = self.post(payment_type='EWALLET', ewallet_id='98765')
        self.assertContains(r, 'مش موجود')
        self.assertFalse(self.returns().exists())

    def test_another_cashiers_open_drawer_is_refused(self):
        POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.cashier)
        r = self.post(treasury_id=self.w.treasury.id)
        self.assertContains(r, 'وردية مفتوحة')
        self.assertFalse(self.returns().exists())

    def test_with_his_own_shift_the_cash_comes_from_his_drawer(self):
        from apps.tenant.core.tests.factories import make_treasury
        drawer = make_treasury(self.w.branch, 'درج الأدمن')
        put_cash(drawer, D('100'))
        s = POSSession.objects.create(branch=self.w.branch, treasury=drawer, user=self.w.admin)
        self.post(treasury_id=self.w.treasury.id)
        ret = self.returns().get()
        self.assertEqual((ret.treasury_id, ret.pos_session_id), (drawer.id, s.id))

    def test_a_refund_bigger_than_the_box_is_refused(self):
        from apps.tenant.core.tests.factories import make_treasury
        empty = make_treasury(self.w.branch, 'فاضية')
        r = self.post(treasury_id=empty.id)
        self.assertContains(r, 'مش مكفي')
        self.assertFalse(self.returns().exists())


class UnlinkVoucherTests(Base):
    """A draft voucher left on a closed shift: «فك الربط بالوردية», then posted; the next shift on the same drawer
    shows it under «حركات تانية على الخزنة»."""

    def test_unlink_then_post_and_the_next_shift_lists_it(self):
        from apps.tenant.accounting.models import Voucher
        from apps.tenant.core.models import AuditLog
        from apps.tenant.invoicing.shift_services import shift_cash_summary
        s = self.open_shift()
        v = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D('40'), partner=self.w.customer,
                                   account=self.w.customer.receivable_account, payment_method=Voucher.CASH,
                                   treasury=self.w.treasury, pos_session=s)
        self.close(s, D('1000'), shown=D('1000'))
        with self.assertRaisesMessage(ValidationError, 'اتقفلت'):
            Voucher.objects.get(pk=v.pk).confirm_voucher()
        login(self.client, self.w.admin)
        r = self.client.get(reverse('accounting:voucher_detail', args=[v.pk]))
        self.assertContains(r, 'فك الربط بالوردية')
        self.client.post(reverse('accounting:voucher_unlink_shift', args=[v.pk]))
        self.assertIsNone(Voucher.objects.get(pk=v.pk).pos_session_id)
        self.assertTrue(AuditLog.objects.filter(object_id=str(v.pk), changes__has_key='فك الربط بالوردية').exists())
        Voucher.objects.filter(pk=v.pk).update(created_at=s.start_time)     # it was made yesterday
        nxt = self.open_shift()
        Voucher.objects.get(pk=v.pk).confirm_voucher()
        summary = shift_cash_summary(nxt)
        self.assertEqual(summary['expected_balance'], D('1040'))
        self.assertEqual(summary['total_other_movements'], D('40'))
        self.assertEqual([r['amount'] for r in summary['other_movements']], [D('40')])

    def test_only_a_draft_on_a_closed_shift(self):
        from apps.tenant.accounting.models import Voucher
        s = self.open_shift()
        v = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D('5'), partner=self.w.customer,
                                   account=self.w.customer.receivable_account, payment_method=Voucher.CASH,
                                   treasury=self.w.treasury, pos_session=s)
        login(self.client, self.w.admin)
        self.client.post(reverse('accounting:voucher_unlink_shift', args=[v.pk]))
        self.assertEqual(Voucher.objects.get(pk=v.pk).pos_session_id, s.pk)       # the shift is still open
