"""«التسويات»: nothing closes an invoice by itself — only a linked return or a settlement (allocate); a settlement is
undone by a negative movement with its reason (unallocate); a document with a live settlement is not cancelled.
Always: open on invoices − on account + not on invoices = the partner's statement balance."""
import datetime
from decimal import Decimal as D

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.tenant.accounting.allocation_services import (STATUS_FULL, STATUS_OPEN, STATUS_PARTIAL, allocate,
                                                       annotate_settlement, assert_voucher_edit, invoice_state,
                                                       open_invoices, set_allocation, unallocate,
                                                       unallocated_sources)
from apps.tenant.accounting.models import DocumentAllocation, Voucher
from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, cancel_invoice, login,
                                              make_invoice, make_partner, make_user)
from apps.tenant.partners.services import get_partner_full_statement

TODAY = datetime.date.today()


class Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        make_invoice(cls.w, invoice_type='PURCHASE', lines=[(cls.w.product, 1000, 1)], payment_type='CREDIT')

    def setUp(self):
        self.c = make_partner('عميل التسويات')

    def sell(self, amount, date=None, payment_type='CREDIT', partner=None):
        return make_invoice(self.w, lines=[(self.w.product, 1, D(str(amount)))], payment_type=payment_type,
                            partner=partner or self.c, date=date or TODAY)

    def receipt(self, amount, partner=None):
        p = partner or self.c
        v = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D(str(amount)), partner=p,
                                   account=p.receivable_account, payment_method=Voucher.CASH, treasury=self.w.treasury,
                                   branch=self.w.branch, date=TODAY, description='تحصيل', created_by=self.w.admin)
        v.confirm_voucher()
        return Voucher.objects.get(pk=v.pk)

    def free_return(self, amount):
        """a credit return without an invoice (it lowers the balance; settles nothing until linked)."""
        return make_invoice(self.w, invoice_type='RETURN_SALE', lines=[(self.w.product, 1, D(str(amount)))],
                            payment_type='CREDIT', partner=self.c)

    def data(self):
        return open_invoices([self.c], 'SALE')[self.c.pk]

    def open_map(self):
        return {r['invoice'].pk: r['outstanding'] for r in self.data()['rows']}

    def assertBalanced(self):
        d = self.data()
        stmt = get_partner_full_statement(self.c)['final_balance']
        self.assertEqual(d['open_total'] - d['on_account'] + d['not_on_invoices'], d['balance'])
        self.assertEqual(d['balance'], stmt)


class SettlementTests(Base):
    def test_an_unlinked_voucher_stays_on_account(self):
        nov, dec = self.sell(6000, TODAY - datetime.timedelta(days=30)), self.sell(4000)
        v = self.receipt(5000)
        self.assertEqual(self.open_map(), {nov.pk: D('6000'), dec.pk: D('4000')})
        self.assertEqual(self.data()['on_account'], D('5000'))
        self.assertBalanced()
        allocate(v, {nov: D('5000')}, self.w.admin)
        self.assertEqual(self.open_map(), {nov.pk: D('1000'), dec.pk: D('4000')})
        self.assertEqual(self.data()['on_account'], D('0'))
        self.assertBalanced()
        assertInventoryMatchesLedger(self)

    def test_a_return_without_invoice_settles_the_chosen_invoice(self):
        first, second = self.sell(1000, TODAY - datetime.timedelta(days=10)), self.sell(800)
        r = self.free_return(300)
        self.assertEqual(self.data()['on_account'], D('300'))
        self.assertIn(r.pk, [d['source'].pk for d in unallocated_sources('SALE') if d['type'] == 'return'])
        self.assertBalanced()
        allocate(r, {second.pk: D('300')}, self.w.admin)
        self.assertEqual(self.open_map(), {first.pk: D('1000'), second.pk: D('500')})    # the oldest untouched
        self.assertNotIn(r.pk, [d['source'].pk for d in unallocated_sources('SALE') if d['type'] == 'return'])
        self.assertBalanced()
        assertInventoryMatchesLedger(self)

    def test_status_partial_then_full_everywhere(self):
        from apps.tenant.invoicing.models import Invoice
        inv = self.sell(1000)
        v = self.receipt(1000)
        self.assertEqual(invoice_state(inv)['status'], STATUS_OPEN)
        allocate(v, {inv.pk: D('400')}, self.w.admin)
        state = invoice_state(inv)
        self.assertEqual((state['status'], state['outstanding'], state['paid']), (STATUS_PARTIAL, D('600'), D('400')))
        row = annotate_settlement(Invoice.objects.filter(pk=inv.pk)).get()
        self.assertEqual((row.s_status, row.s_remaining, row.s_paid), (STATUS_PARTIAL, D('600'), D('400')))
        login(self.client, self.w.admin)
        page = self.client.get(reverse('invoicing:invoice_detail', args=[inv.pk]))
        self.assertEqual(page.context['credit_status']['outstanding'], D('600'))
        self.assertContains(page, 'متسوّاة جزئيًا')
        listing = self.client.get(reverse('invoicing:sales_invoice_list'), {'settle_status': STATUS_PARTIAL})
        self.assertEqual([i.pk for i in listing.context['invoices']], [inv.pk])
        stmt = self.client.get(reverse('partners:partner_invoices_statement', args=[self.c.pk]))
        self.assertEqual([(r['invoice'].pk, r['outstanding']) for r in stmt.context['rows']], [(inv.pk, D('600'))])
        allocate(v, {inv.pk: D('600')}, self.w.admin)
        self.assertEqual(invoice_state(inv)['status'], STATUS_FULL)
        assertInventoryMatchesLedger(self)

    def test_undo_moves_back_on_account_and_is_logged(self):
        from apps.tenant.core.models import AuditLog
        a, b = self.sell(3000, TODAY - datetime.timedelta(days=5)), self.sell(2000)
        v = self.receipt(5000)
        allocate(v, {a.pk: D('3000'), b.pk: D('2000')}, self.w.admin)
        balance = self.data()['balance']
        unallocate(v, b, user=self.w.admin, reason='اتربط غلط')
        self.assertEqual(self.open_map(), {b.pk: D('2000')})
        self.assertEqual(self.data()['on_account'], D('2000'))
        self.assertEqual(self.data()['balance'], balance)                  # the statement does not move
        moves = list(DocumentAllocation.objects.filter(voucher=v, invoice=b).values_list('amount', 'reason',
                                                                                        'created_by'))
        self.assertEqual(moves, [(D('2000'), '', self.w.admin.pk), (D('-2000'), 'اتربط غلط', self.w.admin.pk)])
        self.assertTrue(AuditLog.objects.filter(changes__has_key='فك تسوية').exists())
        self.assertBalanced()
        assertInventoryMatchesLedger(self)

    def test_changing_a_link_from_3000_to_1000(self):
        a = self.sell(3000)
        v = self.receipt(3000)
        allocate(v, {a.pk: D('3000')}, self.w.admin)
        set_allocation(v, a, D('1000'), self.w.admin, reason='جزء بس')
        self.assertEqual(self.open_map(), {a.pk: D('2000')})
        self.assertEqual(self.data()['on_account'], D('2000'))
        self.assertBalanced()
        assertInventoryMatchesLedger(self)

    def test_undo_needs_a_reason_and_the_permission(self):
        a = self.sell(1000)
        v = self.receipt(1000)
        allocate(v, {a.pk: D('1000')}, self.w.admin)
        with self.assertRaises(ValidationError):
            unallocate(v, a, user=self.w.admin, reason='  ')
        clerk = make_user('clerk_no_voucher_perm')
        with self.assertRaises(PermissionDenied):
            unallocate(v, a, user=clerk, reason='سبب')
        self.assertEqual(self.open_map(), {})
        assertInventoryMatchesLedger(self)

    def test_no_more_than_open_or_left(self):
        a = self.sell(1000)
        v = self.receipt(500)
        with self.assertRaises(ValidationError):
            allocate(v, {a.pk: D('600')}, self.w.admin)               # more than the voucher
        b = self.sell(200)
        v2 = self.receipt(5000)
        with self.assertRaises(ValidationError):
            allocate(v2, {b.pk: D('300')}, self.w.admin)              # more than the invoice
        assertInventoryMatchesLedger(self)

    def test_a_return_linked_from_the_start_is_not_a_settlement(self):
        a = self.sell(1000)
        r = make_invoice(self.w, invoice_type='RETURN_SALE', lines=[(self.w.product, 1, D('100'))],
                         payment_type='CREDIT', partner=self.c, parent_invoice=a)
        with self.assertRaises(ValidationError):
            allocate(r, {a.pk: D('50')}, self.w.admin)
        self.assertEqual(self.open_map(), {a.pk: D('900')})
        self.assertBalanced()
        assertInventoryMatchesLedger(self)

    def test_the_settlement_screens(self):
        a = self.sell(1000)
        v = self.receipt(1000)
        login(self.client, self.w.admin)
        self.client.post(reverse('accounting:settle', args=['voucher', v.pk]), {f'alloc_{a.pk}': '700'})
        self.assertEqual(self.open_map(), {a.pk: D('300')})
        page = self.client.get(reverse('accounting:voucher_detail', args=[v.pk]))
        self.assertContains(page, 'التسويات على الفواتير')
        self.client.post(reverse('accounting:change_settlement', args=['voucher', v.pk, a.pk]),
                         {'amount': '500', 'reason': 'تصحيح'})
        self.assertEqual(self.open_map(), {a.pk: D('500')})
        self.client.post(reverse('accounting:unsettle', args=['voucher', v.pk, a.pk]), {'reason': 'فك'})
        self.assertEqual(self.open_map(), {a.pk: D('1000')})
        stmt = self.client.get(reverse('partners:partner_invoices_statement', args=[self.c.pk]))
        self.assertEqual(stmt.context['data']['balance'], get_partner_full_statement(self.c)['final_balance'])
        xl = self.client.get(reverse('partners:partner_invoices_statement', args=[self.c.pk]), {'export': 'excel'})
        self.assertEqual(xl.status_code, 200)
        assertInventoryMatchesLedger(self)


class CancelBlockTests(Base):
    """3د: no cancelling a document that still has a live settlement."""

    def test_an_invoice_settled_by_a_voucher(self):
        a = self.sell(5000)
        v = self.receipt(3000)
        allocate(v, {a.pk: D('3000')}, self.w.admin)
        with self.assertRaises(ValueError) as e:
            cancel_invoice(a.pk, self.w.admin)
        self.assertIn(v.voucher_number, str(e.exception))
        self.assertIn('3,000', str(e.exception))
        login(self.client, self.w.admin)
        page = self.client.get(reverse('invoicing:invoice_detail', args=[a.pk]))
        self.assertContains(page, 'فك التسويات الأول')
        unallocate(v, a, user=self.w.admin, reason='هنلغي الفاتورة')
        cancel_invoice(a.pk, self.w.admin)
        assertInventoryMatchesLedger(self)

    def test_a_voucher_on_two_invoices(self):
        a, b = self.sell(1000), self.sell(2000)
        v = self.receipt(3000)
        allocate(v, {a.pk: D('1000'), b.pk: D('2000')}, self.w.admin)
        with self.assertRaises(ValidationError):
            v.cancel_voucher(user=self.w.admin)
        unallocate(v, a, user=self.w.admin, reason='١')
        with self.assertRaises(ValidationError):
            v.cancel_voucher(user=self.w.admin)
        unallocate(v, b, user=self.w.admin, reason='٢')
        v.cancel_voucher(user=self.w.admin)
        self.assertEqual(Voucher.objects.get(pk=v.pk).status, Voucher.CANCELLED)
        assertInventoryMatchesLedger(self)

    def test_a_linked_return_without_invoice(self):
        a = self.sell(1000)
        r = self.free_return(300)
        allocate(r, {a.pk: D('300')}, self.w.admin)
        with self.assertRaises(ValueError):
            cancel_invoice(r.pk, self.w.admin)
        unallocate(r, a, user=self.w.admin, reason='غلط')
        cancel_invoice(r.pk, self.w.admin)
        self.assertBalanced()
        assertInventoryMatchesLedger(self)

    def test_editing_a_linked_voucher(self):
        a = self.sell(5000)
        v = self.receipt(3000)
        allocate(v, {a.pk: D('3000')}, self.w.admin)
        with self.assertRaises(ValidationError):
            assert_voucher_edit(v, D('2000'), v.partner_id)
        assert_voucher_edit(v, D('4000'), v.partner_id)                     # more is fine
        other = make_partner('عميل تاني')
        with self.assertRaises(ValidationError):
            assert_voucher_edit(v, D('3000'), other.pk)
        login(self.client, self.w.admin)
        self.client.post(reverse('accounting:voucher_update', args=[v.pk]), {
            'amount': '2000', 'partner': self.c.pk, 'payment_method': 'CASH', 'treasury': self.w.treasury.pk,
            'description': 'تحصيل', 'date': TODAY.isoformat()})
        self.assertEqual(Voucher.objects.get(pk=v.pk).amount, D('3000'))     # refused, unchanged
        assertInventoryMatchesLedger(self)

    def test_the_credit_of_a_settled_invoice_cannot_drop_below_it(self):
        from apps.tenant.services.invoice_service import update_invoice_payment_method
        a = self.sell(1000)
        v = self.receipt(600)
        allocate(v, {a.pk: D('600')}, self.w.admin)
        with self.assertRaises(ValueError):
            update_invoice_payment_method(a.pk, 'CASH', treasury_id=self.w.treasury.pk, user=self.w.admin)
        with self.assertRaises(ValueError):
            update_invoice_payment_method(a.pk, 'SPLIT', treasury_id=self.w.treasury.pk, paid_cash=D('600'),
                                          paid_credit=D('400'), user=self.w.admin)
        assertInventoryMatchesLedger(self)

    def test_an_invoice_with_a_posted_return(self):
        a = self.sell(1000)
        r = make_invoice(self.w, invoice_type='RETURN_SALE', lines=[(self.w.product, 1, D('100'))],
                         payment_type='CREDIT', partner=self.c, parent_invoice=a)
        with self.assertRaises(ValueError):
            cancel_invoice(a.pk, self.w.admin)
        cancel_invoice(r.pk, self.w.admin)
        assertInventoryMatchesLedger(self)
