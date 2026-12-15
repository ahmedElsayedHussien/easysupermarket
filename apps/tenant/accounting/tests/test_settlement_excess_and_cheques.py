"""«التسويات»: a credit return bigger than what is left on its invoice keeps the excess on account (from the return
itself), and a cheque settles invoices like a voucher — no bounce / cancel / revert while it does."""
import datetime
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.urls import reverse

from apps.tenant.accounting.allocation_services import (allocate, annotate_settlement, invoice_state, unallocate,
                                                       unallocated_sources)
from apps.tenant.accounting.models import Cheque, ChequeStatus, ChequeType, DocumentAllocation
from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, cancel_invoice, login, make_bank_account,
                                              make_invoice)
from apps.tenant.services.invoice_service import update_invoice_payment_method

from .test_settlements import TODAY, Base

DAY = datetime.timedelta(days=1)


class LinkedReturnExcess(Base):
    def linked(self, inv, amount, payment_type='CREDIT'):
        return make_invoice(self.w, invoice_type='RETURN_SALE', lines=[(self.w.product, 1, D(str(amount)))],
                            payment_type=payment_type, partner=self.c, parent_invoice=inv)

    def test_a_return_on_a_settled_invoice_is_all_on_account_and_settles_another(self):
        first = self.sell(1000)
        allocate(self.receipt(1000), {first.pk: D('1000')}, self.w.admin)
        r = self.linked(first, 200)
        self.assertEqual(r.closed_on_parent, D('0'))
        self.assertEqual([(d['source'].pk, d['unallocated']) for d in unallocated_sources('SALE')], [(r.pk, D('200'))])
        self.assertEqual((self.data()['on_account'], self.data()['not_on_invoices']), (D('200'), D('0')))
        self.assertBalanced()
        second = self.sell(500)
        allocate(r, {second.pk: D('200')}, self.w.admin)
        self.assertEqual(self.open_map(), {second.pk: D('300')})
        self.assertEqual(self.data()['on_account'], D('0'))
        self.assertBalanced()
        with self.assertRaisesMessage(ValueError, 'المرتجع عليه تسويات'):
            cancel_invoice(r.pk, user=self.w.admin)
        unallocate(r, second, None, self.w.admin, reason='غلط')
        cancel_invoice(r.pk, user=self.w.admin)
        self.assertEqual((self.open_map(), self.data()['on_account']), ({second.pk: D('500')}, D('0')))
        self.assertBalanced()
        assertInventoryMatchesLedger(self)

    def test_it_closes_what_was_left_and_keeps_the_rest(self):
        from apps.tenant.invoicing.models import Invoice
        inv = self.sell(1000)
        v = self.receipt(700)
        allocate(v, {inv.pk: D('700')}, self.w.admin)
        r = self.linked(inv, 400)
        self.assertEqual(r.closed_on_parent, D('300'))
        self.assertEqual((self.open_map(), self.data()['on_account']), ({}, D('100')))
        row = annotate_settlement(Invoice.objects.filter(pk=inv.pk)).get()
        self.assertEqual((row.s_returned, row.s_remaining, row.s_status), (D('300'), D('0'), 'FULL'))
        # the split is fixed at posting: undoing the voucher opens the invoice again, the 100 stay on account
        unallocate(v, inv, D('100'), self.w.admin, reason='غلط')
        self.assertEqual((self.open_map(), self.data()['on_account']), ({inv.pk: D('100')}, D('200')))
        self.assertBalanced()
        allocate(r, {inv.pk: D('100')}, self.w.admin)             # its own invoice, open again: an ordinary settlement
        self.assertEqual(invoice_state(inv)['outstanding'], D('0'))
        self.assertBalanced()
        # the page of the linked return carries the settlement box
        login(self.client, self.w.admin)
        page = self.client.get(reverse('invoicing:invoice_detail', args=[r.pk]))
        self.assertEqual((page.context['settle']['total'], page.context['settle']['left']), (D('100'), D('0')))
        self.assertContains(page, 'id="settleBox"')
        # paid in cash now: what is settled from it must be undone first
        with self.assertRaisesMessage(ValueError, 'المرتجع عليه تسويات'):
            update_invoice_payment_method(r.pk, 'CASH', treasury_id=self.w.treasury.pk)
        assertInventoryMatchesLedger(self)

    def test_a_smaller_return_closes_on_its_invoice_only(self):
        inv = self.sell(1000)
        r = self.linked(inv, 200)
        self.assertEqual((self.open_map(), self.data()['on_account']), ({inv.pk: D('800')}, D('0')))
        with self.assertRaisesMessage(ValidationError, 'اتقفل كله على فاتورته'):
            allocate(r, {inv.pk: D('10')}, self.w.admin)
        self.assertBalanced()
        assertInventoryMatchesLedger(self)

    def test_a_credit_return_on_a_cash_invoice(self):
        inv = self.sell(1000, payment_type='CASH')
        r = self.linked(inv, 250)
        self.assertEqual((self.data()['on_account'], self.data()['not_on_invoices']), (D('250'), D('0')))
        self.assertEqual([d['source'].pk for d in unallocated_sources('SALE')], [r.pk])
        self.assertBalanced()
        assertInventoryMatchesLedger(self)


class ChequeSettlement(Base):
    def cheque(self, amount=500, number='7001', partner=None):
        c = Cheque.objects.create(cheque_type=ChequeType.RECEIVABLE, cheque_number=number, amount=D(str(amount)),
                                  received_date=TODAY, due_date=TODAY, partner=partner or self.c,
                                  drawer_bank_name='بنك مصر', treasury=self.w.treasury)
        c.action_receive(user=self.w.admin)
        return Cheque.objects.get(pk=c.pk)

    def test_a_cheque_settles_and_does_not_bounce_while_it_does(self):
        inv = self.sell(800)
        c = self.cheque()
        self.assertEqual([(d['type'], d['source'].pk, d['unallocated']) for d in unallocated_sources('SALE')],
                         [('cheque', c.pk, D('500'))])
        self.assertEqual((self.data()['on_account'], self.data()['not_on_invoices']), (D('500'), D('0')))
        self.assertBalanced()
        allocate(c, {inv.pk: D('500')}, self.w.admin)
        self.assertEqual((self.open_map(), self.data()['on_account']), ({inv.pk: D('300')}, D('0')))
        self.assertBalanced()
        for act in (lambda: c.action_bounce('مفيش رصيد', user=self.w.admin),
                    lambda: c.action_cancel_receivable('مبلغ غلط', user=self.w.admin)):
            with self.assertRaisesMessage(ValidationError, f'الشيك عليه تسويات: فاتورة {inv.invoice_number} بـ 500'):
                act()
        with self.assertRaisesMessage(ValueError, 'شيك 7001'):
            cancel_invoice(inv.pk, user=self.w.admin)
        c.action_confirm_collection(destination=self.w.treasury, user=self.w.admin)     # collecting it is fine
        with self.assertRaisesMessage(ValidationError, 'الشيك عليه تسويات'):
            c.action_revert_last('غلط في التحصيل', user=self.w.admin)
        unallocate(c, inv, None, self.w.admin, reason='الشيك راجع')
        c.action_revert_last('غلط في التحصيل', user=self.w.admin)
        c.action_bounce('مفيش رصيد', user=self.w.admin)
        self.assertEqual(Cheque.objects.get(pk=c.pk).status, ChequeStatus.BOUNCED)
        self.assertEqual((self.open_map(), self.data()['on_account']), ({inv.pk: D('800')}, D('0')))
        self.assertBalanced()
        with self.assertRaisesMessage(ValidationError, 'مش محسوب على حساب الشريك'):
            allocate(c, {inv.pk: D('100')}, self.w.admin)
        c.action_represent(user=self.w.admin)                                           # again on the account
        self.assertEqual(self.data()['on_account'], D('500'))
        assertInventoryMatchesLedger(self)

    def test_a_supplier_cheque(self):
        s = self.w.supplier
        inv = make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 10, 30)], payment_type='CREDIT')
        c = Cheque.objects.create(cheque_type=ChequeType.PAYABLE, cheque_number='9100', amount=D('300'), partner=s,
                                  received_date=TODAY, due_date=TODAY, bank_account=make_bank_account())
        c.action_issue(user=self.w.admin)
        allocate(Cheque.objects.get(pk=c.pk), {inv.pk: D('300')}, self.w.admin)
        self.assertEqual(invoice_state(inv)['outstanding'], D('0'))
        with self.assertRaisesMessage(ValidationError, 'الشيك عليه تسويات'):
            c.action_cancel_payable('اتلغى', user=self.w.admin)
        unallocate(c, inv, None, self.w.admin, reason='غلط')
        c.action_cancel_payable('اتلغى', user=self.w.admin)
        assertInventoryMatchesLedger(self)

    def test_the_screens(self):
        inv = self.sell(800)
        c = self.cheque()
        login(self.client, self.w.admin)
        pending = self.client.get(reverse('accounting:pending_settlements'), {'partner': self.c.pk})
        self.assertContains(pending, 'شيك 7001')
        self.assertContains(pending, reverse('accounting:cheque_detail', args=[c.pk]))
        self.client.post(reverse('accounting:settle', args=['cheque', c.pk]), {f'alloc_{inv.pk}': '500'})
        self.assertEqual(DocumentAllocation.objects.get().cheque_id, c.pk)
        page = self.client.get(reverse('accounting:cheque_detail', args=[c.pk]))
        self.assertEqual(page.context['settle']['allocated'], D('500'))
        self.assertContains(page, 'الارتداد والإلغاء والتراجع مقفولين')
        page = self.client.get(reverse('invoicing:invoice_detail', args=[inv.pk]))
        self.assertContains(page, reverse('accounting:unsettle', args=['cheque', c.pk, inv.pk]))
        self.assertContains(self.client.get(reverse('partners:partner_invoices_statement', args=[self.c.pk])),
                            inv.invoice_number)
        self.client.post(reverse('accounting:unsettle', args=['cheque', c.pk, inv.pk]), {'reason': 'غلط'})
        self.assertEqual(self.open_map(), {inv.pk: D('800')})
        self.assertContains(self.client.get(reverse('partners:partner_invoices_statement', args=[self.c.pk])),
                            'شيك 7001')

    def test_the_reports_know_the_cheque(self):
        from django.test import RequestFactory
        from apps.tenant.advanced_reports.engine.definition import Selection
        from apps.tenant.advanced_reports.engine.query import run
        inv = self.sell(800)
        c = self.cheque()
        allocate(c, {inv.pk: D('200')}, self.w.admin)
        request = RequestFactory().get('/')
        request.user, request.session = self.w.admin, {}
        rows = run(Selection('settlements', d1='source', measures=['amount'], period='today'), request).rows
        self.assertEqual([(r['keys'][0][2], r['values']['amount']) for r in rows], [('شيك 7001', D('200'))])
        rows = run(Selection('settlements', d1='source_type', measures=['amount'], period='today'), request).rows
        self.assertEqual([r['keys'][0][2] for r in rows], ['شيك قبض'])
        rows = run(Selection('open_invoices', d1='partner', measures=['outstanding', 'on_account'], period='today',
                               filters={'partner': [str(self.c.pk)]}), request).rows
        self.assertEqual([(r['values']['outstanding'], r['values']['on_account']) for r in rows],
                         [(D('600'), D('-300'))])
