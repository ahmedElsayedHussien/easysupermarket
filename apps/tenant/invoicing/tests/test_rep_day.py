"""قفل يوم المندوب: the day opens with the rep's first operation, he ends it, a supervisor counts the van and closes it.
Every test that moves stock ends with assertInventoryMatchesLedger."""
import datetime
from decimal import Decimal as D
from unittest import mock

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from apps.tenant.accounting.models import JournalEntry
from apps.tenant.core import reasons
from apps.tenant.core.tests.factories import (account_net, assertInventoryMatchesLedger, ledger_totals, login, make_branch,
                                              make_user, test_reason)
from apps.tenant.inventory.models import StockAdjustment, StockMovement
from apps.tenant.invoicing import rep_day as svc, van_services as van
from apps.tenant.invoicing.models import Invoice, RepDay, RepDayEvent
from apps.tenant.invoicing.tests.test_rep_shortage import ledger
from apps.tenant.invoicing.tests.test_van_fixes import VanBase
from apps.tenant.services.invoice_service import cancel_invoice


def on_day(days_ago):
    moment = timezone.now() - datetime.timedelta(days=days_ago)
    return mock.patch('django.utils.timezone.now', return_value=moment)


class RepDayBase(VanBase):
    def sell(self, qty=1, **kw):
        return van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': qty}], **kw)

    def day(self):
        return RepDay.objects.get(rep=self.rep, date=timezone.localdate())

    def surplus_reason(self):
        return reasons.system('ADJ_VAN_SURPLUS')

    def close(self, day=None, actual=None, reason='', source='VAN', seen=None):
        """Ended and confirmed; ``actual``: what was counted of the product (None = as in the books)."""
        day = svc.end_day(self.rep, (day or self.day()).date, self.rep_user)
        counts = {} if actual is None else {(source, self.w.product.id): {'actual': str(actual), 'reason': str(reason)}}
        return svc.close_rep_day(day, counts, seen or svc.version(self.rep), self.w.admin)

    def balanced(self):
        debit, credit = ledger_totals()
        self.assertEqual(debit, credit)
        assertInventoryMatchesLedger(self)


class TheDayTests(RepDayBase):
    def test_the_first_sale_opens_the_day(self):
        self.load(10)
        self.assertFalse(RepDay.objects.exists())                       # loading is no operation of his day
        self.sell()
        self.sell()
        self.assertEqual(self.day().status, RepDay.OPEN)
        self.assertEqual(RepDay.objects.count(), 1)
        self.balanced()

    def test_a_refused_sale_opens_nothing(self):
        self.load(1)
        with self.assertRaises(ValidationError):
            self.sell(5)
        self.assertFalse(RepDay.objects.exists())
        assertInventoryMatchesLedger(self)

    def test_ended_then_returned_open(self):
        from apps.tenant.core.tests.factories import system_settings
        system_settings(rep_allow_cancel_invoice=True, rep_allow_return_without_invoice=True)
        self.load(10)
        sale = self.sell(3, partner=self.w.customer, payment='CREDIT')
        day = svc.end_day(self.rep, user=self.rep_user)
        self.assertEqual(day.status, RepDay.CLOSING)
        rows = [{'product_id': self.w.product.id, 'qty': 1}]
        for action in (lambda: self.sell(),
                       lambda: van.rep_return(self.rep, self.rep_user, [{'line_id': sale.lines.get().pk, 'qty': 1}],
                                              self.w.customer, invoice=sale, reason=test_reason('RETURN')),
                       lambda: van.rep_collect(self.rep, self.rep_user, self.w.customer, 5),
                       lambda: van.rep_cancel(self.rep, self.rep_user, sale, test_reason('CANCEL')),
                       lambda: van.mark_damaged(self.rep, rows[0]['product_id'], 1, 'اتكسر', self.rep_user)):
            with self.assertRaisesMessage(ValidationError, 'اليوم في القفل — كلّم المشرف'):
                action()
        sale.refresh_from_db()
        self.assertEqual(sale.status, 'POSTED')
        svc.return_to_open(day, self.w.admin)
        self.sell()                                                     # works again
        self.assertEqual(Invoice.objects.filter(sales_rep=self.rep, status='POSTED').count(), 2)
        self.balanced()

    def test_a_replayed_sale_still_answers_while_closing(self):
        import uuid
        self.load(5)
        key = str(uuid.uuid4())
        first = self.sell(idempotency_key=key)
        svc.end_day(self.rep)
        self.assertEqual(self.sell(idempotency_key=key).pk, first.pk)
        assertInventoryMatchesLedger(self)

    def test_yesterday_left_open_is_an_alert_and_today_works(self):
        with on_day(1):
            self.load(10)
            self.sell()
        self.sell()                                                     # today: no block
        self.assertEqual(RepDay.objects.filter(rep=self.rep, status=RepDay.OPEN).count(), 2)
        late = svc.unclosed_days().get()
        self.assertEqual(late.date, timezone.localdate() - datetime.timedelta(days=1))
        login(self.client, self.w.admin)
        self.assertIn('مندوب فات تاريخه', self.client.get(reverse('core:alerts_api')).content.decode('unicode_escape'))
        board = self.client.get(reverse('invoicing:rep_dashboard'))
        self.assertEqual(board.context['late_days'], [late])
        self.assertContains(board, 'أيام ماتقفلتش')
        self.assertContains(self.client.get(reverse('invoicing:rep_days') + '?status=LATE'), 'ماتقفلش')
        login(self.client, self.rep_user)
        home = self.client.get(reverse('invoicing:rep_app_home'))
        self.assertContains(home, f'يوم {late.date.day}/{late.date.month} لسه مااتقفلش')
        self.balanced()

    def test_home_alert(self):
        from django.test import RequestFactory
        from apps.tenant.core.home_dashboard import alerts
        with on_day(1):
            self.load(2)
            self.sell()
        login(self.client, self.w.admin)
        request = RequestFactory().get('/')
        request.user, request.session = self.w.admin, self.client.session
        found = [a for a in alerts(request, timezone.localdate(), 0) if 'مندوب فات تاريخه' in a['text']]
        self.assertEqual([a['count'] for a in found], [1])
        assertInventoryMatchesLedger(self)


class CloseTests(RepDayBase):
    def test_no_difference_no_documents(self):
        self.load(10)
        self.sell(4)
        day = self.close()
        self.assertEqual(day.status, RepDay.CLOSED)
        self.assertFalse(StockAdjustment.objects.exists())
        self.assertFalse(Invoice.objects.filter(partner__is_rep_shortage=True).exists())
        sale = Invoice.objects.get(sales_rep=self.rep)
        self.assertEqual((D(day.summary['sales']), day.summary['sales_n'], day.summary['shortage'], day.summary['surplus']),
                         (sale.total_amount, 1, '0', '0'))
        self.assertEqual(D(day.summary['closing']), van.cash_balance(self.rep))        # shown only: still in his box
        self.assertEqual(self.in_van(), D('6'))                                        # the goods stay in the van
        self.assertEqual(day.summary['count'][0]['actual'], '6')
        self.balanced()

    def test_missing_goods_become_a_shortage_invoice(self):
        self.load(10)
        self.sell(1)
        cash = van.cash_balance(self.rep)
        day = self.close(actual=7)
        inv = day.events.get(kind=RepDayEvent.SHORTAGE_INVOICE).invoice
        line = inv.lines.get()
        self.assertEqual((line.quantity, line.unit_price, inv.partner.is_rep_shortage), (D('2'), D('10'), True))
        self.assertEqual(self.in_van(), D('7'))
        self.assertEqual(van.cash_balance(self.rep), cash + D('20'))
        self.assertEqual((D(day.summary['shortage']), D(day.summary['shortage_invoices'])), (D('20'), D('20')))
        self.assertEqual(day.summary['sales_n'], 1)                                    # a shortage is no sale
        self.balanced()

    def test_a_surplus_needs_a_reason(self):
        self.load(10)
        self.sell(1)
        for bad in ('', reasons.system('ADJ_DAMAGED').pk):                              # none, or a loss's
            with self.assertRaisesMessage(ValidationError, 'مفيش زيادة من غير سبب'):
                self.close(actual=10, reason=bad)
        self.assertEqual(self.day().status, RepDay.CLOSING)
        day = self.close(actual=10, reason=self.surplus_reason().pk)
        adj = day.events.get(kind=RepDayEvent.SURPLUS_ADJUSTMENT).adjustment
        line = adj.lines.get()
        self.assertEqual((adj.status, adj.adjustment_type, adj.warehouse, line.quantity, line.unit_cost, line.reason_code),
                         ('POSTED', 'IN', self.rep.van_warehouse, D('1'), D('4'), self.surplus_reason()))
        move = StockMovement.objects.get(reference=f'تسوية {adj.pk}')
        self.assertEqual((move.movement_type, move.reason), ('ADJUSTMENT_IN', self.surplus_reason()))
        self.assertEqual((self.in_van(), D(day.summary['surplus'])), (D('10'), D('4')))
        entry = JournalEntry.objects.get(reference=f'ADJ-{adj.pk}')
        self.assertEqual((account_net(entry, '1140'), account_net(entry, '4999')), (D('4'), D('-4')))
        self.balanced()

    def test_damaged_goods_are_counted_apart(self):
        self.load(10)
        self.to_damaged(3)
        svc.get_or_open_day(self.rep)
        day = self.close(actual=2, source='DAMAGED')
        inv = day.events.get(kind=RepDayEvent.SHORTAGE_INVOICE).invoice
        self.assertEqual((inv.warehouse, inv.lines.get().quantity), (self.rep.van_damaged_warehouse, D('1')))
        self.assertEqual((self.in_van(), self.in_wh(self.rep.van_damaged_warehouse)), (D('7'), D('2')))
        self.balanced()

    def test_a_product_the_books_do_not_have_there(self):
        from apps.tenant.core.tests.factories import make_invoice
        self.load(5)
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product2, 5, 30)], payment_type='CREDIT')
        day = svc.end_day(self.rep)
        day = svc.close_rep_day(day, {('VAN', self.w.product2.id): {'actual': '1', 'reason': self.surplus_reason().pk}},
                                svc.version(self.rep), self.w.admin)
        self.assertEqual(self.in_van(self.w.product2), D('1'))
        self.assertEqual(D(day.summary['surplus']), D('30'))                            # the company's average cost
        self.balanced()

    def test_a_blank_count_is_refused(self):
        self.load(5)
        self.sell()
        with self.assertRaisesMessage(ValidationError, 'اكتب الكمية الفعلية'):
            self.close(actual='')
        assertInventoryMatchesLedger(self)

    def test_a_movement_after_the_sheet_was_shown(self):
        self.load(10)
        self.sell()
        seen = svc.version(self.rep)
        self.sell()                                                                  # between the sheet and the confirm
        with self.assertRaisesMessage(ValidationError, 'في حركة جديدة بعد ما فتحت الجرد — حدّث الصفحة'):
            self.close(actual=9, seen=seen)
        self.assertFalse(RepDay.objects.filter(status=RepDay.CLOSED).exists())
        seen = svc.version(self.rep)
        van.post_handover(self.rep, '5', user=self.w.admin, treasury=self.w.treasury)
        self.assertEqual(svc.version(self.rep), seen)                                  # a hand-over is no such movement
        self.balanced()

    def test_the_unloading_shortage_is_settled_by_the_count(self):
        from apps.tenant.invoicing.rep_shortage import open_shortages
        self.load(10)
        order = van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'sound': 5}], self.rep_user)
        van.receive_unloading(order, {order.lines.get().id: ('3', '0')}, self.w.admin)
        self.assertEqual(open_shortages(self.rep).count(), 1)
        svc.get_or_open_day(self.rep)
        self.close(actual=5)                                                          # the books say 7
        self.assertEqual(open_shortages(self.rep).count(), 0)
        self.balanced()

    def test_an_open_day_is_not_closed(self):
        self.load(2)
        self.sell()
        with self.assertRaisesMessage(ValidationError, 'ابدأ القفل'):
            svc.close_rep_day(self.day(), {}, svc.version(self.rep), self.w.admin)
        assertInventoryMatchesLedger(self)


class AfterTheCloseTests(RepDayBase):
    def test_closed_for_the_app_and_open_tomorrow(self):
        self.load(10)
        self.sell()
        self.close()
        with self.assertRaisesMessage(ValidationError, 'اتقفل'):
            self.sell()
        with on_day(-1):
            self.sell()
        self.assertEqual(RepDay.objects.filter(rep=self.rep, status=RepDay.OPEN).count(), 1)
        self.balanced()

    def test_an_office_cancel_is_recorded_on_the_sheet(self):
        self.load(10)
        sale = self.sell(2)
        day = self.close()
        kept = dict(day.summary)
        cancel_invoice(sale.pk, user=self.w.admin, reason=test_reason('CANCEL'))
        event = day.events.get(kind=RepDayEvent.AFTER_CLOSE)
        self.assertEqual((event.invoice, event.created_by), (sale, self.w.admin))
        day.refresh_from_db()
        self.assertEqual(day.summary, kept)                                           # the figures stay as closed
        login(self.client, self.w.admin)
        page = self.client.get(reverse('invoicing:rep_day_print', args=[day.pk]))
        self.assertContains(page, 'تعديلات بعد القفل')
        self.assertContains(page, sale.invoice_number)
        self.balanced()

    def test_a_cancelled_receipt_is_recorded(self):
        self.load(1)
        self.sell(partner=self.w.customer, payment='CREDIT')
        voucher = van.rep_collect(self.rep, self.rep_user, self.w.customer, 5)
        day = self.close()
        voucher.cancel_voucher(user=self.w.admin)
        self.assertIn(voucher.voucher_number, day.events.get(kind=RepDayEvent.AFTER_CLOSE).note)
        self.balanced()

    def test_reopening_needs_its_documents_cancelled(self):
        self.load(10)
        self.sell(1)
        day = self.close(actual=7)
        inv = day.events.get(kind=RepDayEvent.SHORTAGE_INVOICE).invoice
        with self.assertRaisesMessage(ValidationError, inv.invoice_number):
            svc.reopen_day(day, 'الجرد غلط', self.w.admin)
        cancel_invoice(inv.pk, user=self.w.admin, reason=test_reason('CANCEL'))
        self.assertTrue(day.events.filter(kind=RepDayEvent.AFTER_CLOSE, invoice=inv).exists())
        with self.assertRaisesMessage(ValidationError, 'اكتب السبب'):
            svc.reopen_day(day, '', self.w.admin)
        day = svc.reopen_day(day, 'الجرد غلط', self.w.admin)
        self.assertEqual((day.status, day.close_reason), (RepDay.OPEN, 'الجرد غلط'))
        self.assertEqual(self.in_van(), D('9'))
        self.sell()                                                                  # his day works again
        self.assertEqual(self.close().status, RepDay.CLOSED)
        self.balanced()

    def test_reopening_after_a_surplus(self):
        self.load(10)
        self.sell(1)
        day = self.close(actual=10, reason=self.surplus_reason().pk)
        adj = day.events.get(kind=RepDayEvent.SURPLUS_ADJUSTMENT).adjustment
        with self.assertRaisesMessage(ValidationError, f'#{adj.pk}'):
            svc.reopen_day(day, 'الجرد غلط', self.w.admin)
        svc.cancel_surplus(day, adj.pk, 'اتعدّ مرتين', self.w.admin)
        adj.refresh_from_db()
        self.assertEqual((adj.status, self.in_van()), ('CANCELLED', D('9')))
        self.assertEqual(svc.reopen_day(day, 'الجرد غلط', self.w.admin).status, RepDay.OPEN)
        with self.assertRaisesMessage(ValidationError, 'مش تسوية زيادة مرحّلة'):
            svc.cancel_surplus(day, adj.pk, 'تاني', self.w.admin)
        self.balanced()

    def test_a_used_surplus_is_not_cancelled(self):
        self.load(1)
        self.sell(1)
        day = self.close(actual=1, reason=self.surplus_reason().pk)                  # the van is empty in the books
        adj = day.events.get(kind=RepDayEvent.SURPLUS_ADJUSTMENT).adjustment
        with on_day(-1):
            self.sell(1)
            with self.assertRaisesMessage(ValidationError, 'اتباع أو اتنقل'):
                svc.cancel_surplus(day, adj.pk, 'غلط', self.w.admin)
        self.balanced()


class ShortageCorrectionTests(RepDayBase):
    """«تصحيح فاتورة عجز»: part of a shortage taken back — the goods to the van, the rep's debt down, the day closed."""

    def short(self, missing=5):
        """(the closed day, its shortage invoice): 10 in the van, 1 sold for cash, ``missing`` not found."""
        self.load(10)
        self.sell(1)
        day = self.close(actual=9 - missing)
        return day, day.events.get(kind=RepDayEvent.SHORTAGE_INVOICE).invoice

    def fix(self, inv, qty, reason=None):
        from apps.tenant.invoicing.rep_shortage import correct_shortage_invoice
        return correct_shortage_invoice(inv, {inv.lines.get().pk: str(qty)},
                                        reason or reasons.system('RET_VAN_COUNT'), self.w.admin)

    def hand_over(self, amount, charge=False):
        return van.post_handover(self.rep, amount, self.w.admin, treasury=self.w.treasury, charge_shortage=charge)

    def debt(self):
        """What the rep owes: what is in his box and what was charged to him, less his credit «تحت الحساب»."""
        from apps.tenant.invoicing import rep_credit
        return van.cash_balance(self.rep) + ledger('1135') - rep_credit.balance(self.rep)

    def test_after_the_hand_over_charged_it(self):
        day, inv = self.short(5)
        price = inv.lines.get().unit_price
        self.hand_over(10, charge=True)                                 # his sale's cash; the 5 missing are charged
        self.assertEqual((van.cash_balance(self.rep), self.debt()), (D('0'), 5 * price))
        in_van, cogs = self.in_van(), ledger('5100')
        back, lowered = self.fix(inv, 2)
        self.assertEqual((self.debt(), van.cash_balance(self.rep)), (3 * price, D('0')))
        self.assertEqual(lowered, {'loan': 2 * price, 'credit': D('0')})
        from apps.tenant.hr.models import EmployeeLoan
        loan = EmployeeLoan.objects.get(employee=self.rep.employee)
        self.assertEqual((loan.amount, loan.monthly_installment, loan.status), (3 * price, 3 * price, 'ACTIVE'))
        self.assertEqual(self.in_van(), in_van + 2)
        cost = inv.lines.get().cogs_amount / 5
        self.assertEqual(ledger('5100'), cogs - 2 * cost)
        self.assertEqual((back.invoice_type, back.parent_invoice, back.source, back.warehouse),
                         ('RETURN_SALE', inv, 'REP_SHORTAGE', self.rep.van_warehouse))
        day.refresh_from_db()
        event = day.events.get(kind=RepDayEvent.AFTER_CLOSE)
        self.assertEqual((day.status, event.invoice), (RepDay.CLOSED, back))            # never opened
        login(self.client, self.w.admin)
        page = self.client.get(reverse('invoicing:rep_day_print', args=[day.pk]))
        self.assertContains(page, 'تعديلات بعد القفل')
        self.assertContains(page, back.invoice_number)
        # corrected whole: the loan is settled, and the first correction alone would not do
        self.fix(inv, 3)
        loan.refresh_from_db()
        self.assertEqual((self.debt(), loan.remaining, loan.status), (D('0'), D('0'), 'SETTLED'))
        self.balanced()

    def test_before_the_hand_over_it_leaves_his_box(self):
        day, inv = self.short(5)
        box, price = van.cash_balance(self.rep), inv.lines.get().unit_price
        _, lowered = self.fix(inv, 2)
        self.assertEqual((van.cash_balance(self.rep), ledger('1135')), (box - 2 * price, D('0')))
        self.assertEqual(lowered, {'loan': D('0'), 'credit': D('0')})
        s = svc.day_summary(self.rep, day.date)
        self.assertEqual((s['shortage_invoices'], s['shortage_cash'], s['ret']), (3 * price, 3 * price, D('0')))
        from apps.tenant.invoicing.rep_shortage import report
        row = report(day.date, day.date)[0]
        self.assertEqual((row['n'], row['total'], row['van_total']), (1, 3 * price, 3 * price))
        self.balanced()

    def test_a_shortage_he_paid_becomes_his_credit(self):
        """عجز 5 مدفوع كاش → تصحيح 2: رصيده تحت الحساب 2 × السعر، ومفيش سند صرف اتعمل لوحده."""
        from apps.tenant.accounting.models import Voucher
        from apps.tenant.invoicing import rep_credit
        _, inv = self.short(5)
        price = inv.lines.get().unit_price
        self.hand_over(van.cash_balance(self.rep))                                      # paid with the rest
        vouchers = Voucher.objects.count()
        _, lowered = self.fix(inv, 2)
        self.assertEqual(lowered, {'loan': D('0'), 'credit': 2 * price})
        self.assertEqual((rep_credit.balance(self.rep), van.cash_balance(self.rep), ledger('1135')),
                         (2 * price, D('0'), D('0')))
        self.assertEqual(Voucher.objects.count(), vouchers)
        self.balanced()

    def credit_of_two(self):
        _, inv = self.short(5)
        self.hand_over(van.cash_balance(self.rep))
        self.fix(inv, 2)
        return inv.lines.get().unit_price

    def test_his_credit_comes_off_the_next_hand_over(self):
        from apps.tenant.accounting.posting import post_entry
        from apps.tenant.core.tests.factories import account
        from apps.tenant.invoicing import rep_credit
        price = self.credit_of_two()
        post_entry(date=timezone.localdate(), reference='T-CASH', description='نقدية', kind='MANUAL',
                   branch=self.w.branch.pk, lines=[(self.rep.treasury.ensure_account(), 5 * price, 0),
                                                    (account('4100'), 0, 5 * price)])
        with self.assertRaises(ValidationError):                    # 5 in the box, 2 his: 3 to hand over at most
            self.hand_over(4 * price)
        h = self.hand_over(3 * price)
        self.assertEqual((h.credit_used, h.expected, h.amount), (2 * price, 3 * price, 3 * price))
        self.assertEqual((rep_credit.balance(self.rep), van.cash_balance(self.rep)), (D('0'), D('0')))
        self.balanced()

    def test_paid_out_by_hand_up_to_his_balance(self):
        from apps.tenant.accounting.models import Voucher
        from apps.tenant.invoicing import rep_credit
        price = self.credit_of_two()
        url = reverse('invoicing:rep_credit_pay', args=[self.rep.pk])
        login(self.client, self.w.admin)
        page = self.client.get(url)
        self.assertEqual(page.context['balance'], 2 * price)
        vouchers = Voucher.objects.count()
        self.client.post(url, {'treasury': self.w.treasury.pk, 'amount': str(3 * price), 'form_key': 'k1'})
        self.assertEqual((Voucher.objects.count(), rep_credit.balance(self.rep)), (vouchers, 2 * price))
        self.client.post(url, {'treasury': self.w.treasury.pk, 'amount': str(price), 'form_key': 'k2'})
        v = Voucher.objects.order_by('-pk').first()
        self.assertEqual((v.voucher_type, v.status, v.amount, v.treasury), ('PAYMENT', 'POSTED', price, self.w.treasury))
        self.assertEqual(rep_credit.balance(self.rep), price)
        login(self.client, self.rep_user)                                  # close_rep_day only
        self.client.post(url, {'treasury': self.w.treasury.pk, 'amount': str(price), 'form_key': 'k3'})
        self.assertEqual(rep_credit.balance(self.rep), price)
        self.balanced()

    def test_a_draft_payrolls_instalment_is_not_taken_twice(self):
        from apps.tenant.hr.models import EmployeeLoan, Payroll, PayrollLoanDeduction
        _, inv = self.short(5)
        price = inv.lines.get().unit_price
        self.hand_over(10, charge=True)
        loan = EmployeeLoan.objects.get(employee=self.rep.employee)
        today = timezone.localdate()
        payroll = Payroll.objects.create(employee=self.rep.employee, year=today.year, month=today.month)
        PayrollLoanDeduction.objects.create(payroll=payroll, loan=loan, amount=4 * price)
        _, lowered = self.fix(inv, 2)
        self.assertEqual(lowered, {'loan': price, 'credit': price})
        self.assertEqual(self.debt(), 3 * price)
        self.balanced()

    def test_what_is_refused(self):
        _, inv = self.short(5)
        self.fix(inv, 3)
        for qty, said in ((3, 'تتجاوز'), (-1, 'رقم موجب'), (0, 'اكتب كمية')):
            with self.assertRaisesMessage(ValidationError, said):
                self.fix(inv, qty)
        from apps.tenant.invoicing.rep_shortage import correct_shortage_invoice
        with self.assertRaisesMessage(ValidationError, 'سبب المرتجع'):
            correct_shortage_invoice(inv, {inv.lines.get().pk: '1'}, None, self.w.admin)
        sale = Invoice.objects.filter(sales_rep=self.rep, source='REP_APP').first()
        with self.assertRaisesMessage(ValidationError, 'لفاتورة عجز'):
            self.fix(sale, 1)
        login(self.client, self.w.admin)                                                # the ordinary return: not here
        r = self.client.post(reverse('invoicing:process_invoice_return', args=[inv.pk]), content_type='application/json',
                             data={'items': [{'line_id': inv.lines.get().pk, 'quantity': 1}], 'payment_type': 'CASH',
                                   'reason_id': test_reason('RETURN').pk})
        self.assertIn('تصحيح فاتورة عجز', r.json()['message'])
        self.assertEqual(inv.return_invoices.count(), 1)
        self.balanced()

    def test_the_cost_it_left_at(self):
        _, inv = self.short(5)
        cost = inv.lines.get().cogs_amount / 5
        self.load(10, cost=cost * 3)                                                    # the van's average moved
        before = ledger('1140')
        self.fix(inv, 2)
        self.assertEqual(ledger('1140') - before, 2 * cost)
        self.balanced()

    def test_corrected_whole_the_day_can_be_opened_and_a_cancelled_correction_owes_again(self):
        day, inv = self.short(5)
        price = inv.lines.get().unit_price
        back, _ = self.fix(inv, 5)
        self.assertEqual(svc.live_documents(day), [])
        self.assertEqual(self.in_van(), D('9'))
        cancel_invoice(back.pk, user=self.w.admin, reason=test_reason('CANCEL'))
        self.assertEqual((self.in_van(), van.cash_balance(self.rep)), (D('4'), 10 + 5 * price))
        self.assertEqual(day.events.filter(kind=RepDayEvent.AFTER_CLOSE).count(), 2)
        self.fix(inv, 5)
        self.assertEqual(svc.reopen_day(day, 'الجرد غلط', self.w.admin).status, RepDay.OPEN)
        self.balanced()

    def test_the_screen_and_its_permission(self):
        day, inv = self.short(5)
        url = reverse('invoicing:rep_shortage_correct', args=[inv.pk])
        login(self.client, make_user('no_close', role='CASHIER', branch=self.w.branch, perms=('invoicing.add_sales_return',)))
        self.assertEqual(self.client.post(url, {f'qty_{inv.lines.get().pk}': '2'}).status_code, 302)
        self.assertFalse(inv.return_invoices.exists())
        login(self.client, make_user('closer', role='CASHIER', branch=self.w.branch, perms=('invoicing.close_rep_day',)))
        page = self.client.get(url)
        self.assertContains(page, 'غلط في جرد العربية')
        self.assertNotContains(page, 'تغيير رأي العميل')
        self.assertContains(self.client.get(reverse('invoicing:rep_day_detail', args=[day.pk])), url)
        line = inv.lines.get()
        r = self.client.post(url, {f'qty_{line.pk}': '2'})                               # no reason
        self.assertEqual((r.status_code, inv.return_invoices.count()), (200, 0))
        body = {f'qty_{line.pk}': '2', 'reason': reasons.system('RET_VAN_COUNT').pk,
                'idempotency_key': page.context['form_key']}
        self.assertRedirects(self.client.post(url, body), reverse('invoicing:rep_day_detail', args=[day.pk]))
        self.client.post(url, body)                                                      # pressed twice
        self.assertEqual(inv.return_invoices.count(), 1)
        self.balanced()


class ScreensTests(RepDayBase):
    def url(self, name='rep_day_detail', day=None):
        return reverse(f'invoicing:{name}', args=[(day or self.day()).pk])

    def test_from_the_phone_to_the_signed_sheet(self):
        self.load(10)
        self.sell(1)
        login(self.client, self.rep_user)
        self.assertContains(self.client.get(reverse('invoicing:rep_app_day')), 'إنهاء اليوم')
        self.client.post(reverse('invoicing:rep_app_end_day'))
        self.assertEqual(self.day().status, RepDay.CLOSING)
        self.assertContains(self.client.get(reverse('invoicing:rep_app_home')), 'اليوم في القفل')
        self.assertNotEqual(self.client.get(self.url()).status_code, 200)              # not the rep's screen
        login(self.client, self.w.admin)
        page = self.client.get(self.url())
        self.assertContains(page, f'name="actual_VAN_{self.w.product.id}" value="9"')
        self.assertContains(page, reverse('invoicing:handover_list') + f'?rep={self.rep.pk}')
        post = {'action': 'close', 'version': page.context['sheet']['version'], 'idempotency_key': page.context['form_key'],
                f'actual_VAN_{self.w.product.id}': '10'}
        again = self.client.post(self.url(), post)                                    # a surplus without a reason
        self.assertContains(again, 'مفيش زيادة من غير سبب')
        self.assertContains(again, f'name="actual_VAN_{self.w.product.id}" value="10"')    # what was typed stays
        post[f'reason_VAN_{self.w.product.id}'] = self.surplus_reason().pk
        self.assertRedirects(self.client.post(self.url(), post), self.url())
        self.assertEqual(self.day().status, RepDay.CLOSED)
        self.assertContains(self.client.get(self.url()), 'زيادة جرد عربية')
        sheet = self.client.get(self.url('rep_day_print'))
        for text in ('ورقة يوم المندوب', 'المشرف', 'زيادة جرد عربية', self.w.product.name):
            self.assertContains(sheet, text)
        self.balanced()

    def test_a_stale_sheet_is_shown_fresh(self):
        self.load(10)
        self.sell(1)
        svc.end_day(self.rep)
        login(self.client, self.w.admin)
        r = self.client.post(self.url(), {'action': 'close', 'version': '1-1-0-0-0'}, follow=True)
        self.assertContains(r, 'حدّث الصفحة')
        self.assertEqual(self.day().status, RepDay.CLOSING)
        assertInventoryMatchesLedger(self)

    def test_the_list_and_its_excel(self):
        self.load(10)
        self.sell(1)
        self.close(actual=7)
        login(self.client, self.w.admin)
        url = reverse('invoicing:rep_days')
        row = self.client.get(url).context['rows'][0]
        self.assertEqual((row['shortage'], row['surplus'], row['day'].rep), (D('20'), D('0'), self.rep))
        self.assertEqual(row['closing'], van.cash_balance(self.rep))
        self.assertEqual(self.client.get(url + '?status=OPEN').context['rows'], [])
        r = self.client.get(url + '?export=excel')
        self.assertEqual(r.status_code, 200)
        self.assertIn('spreadsheet', r['Content-Type'])
        self.balanced()

    def test_an_open_day_in_the_list_is_the_same_as_its_page(self):
        self.load(10)
        self.sell(2)
        self.sell(1, partner=self.w.customer, payment='CREDIT')
        van.rep_collect(self.rep, self.rep_user, self.w.customer, 3)
        row = svc.list_rows([self.day()])[0]
        s = svc.day_summary(self.rep, timezone.localdate())
        for key in ('sales', 'sales_cash', 'sales_credit', 'ret', 'collected', 'closing'):
            self.assertEqual(row[key], s[key], key)
        self.assertEqual((s['collected'], s['closing']), (D('3'), s['sales_cash'] + D('3')))
        self.assertEqual((s['loads'][0]['items'], s['loads'][0]['qty'], s['van_qty']), (1, D('10'), D('7')))
        assertInventoryMatchesLedger(self)

    def test_only_the_reps_of_his_branch(self):
        self.load(5)
        self.sell(1)
        other = make_user('other_boss', role='MANAGER', branch=make_branch('فرع تاني'), perms=('invoicing.close_rep_day',))
        mine = make_user('my_boss', role='MANAGER', branch=self.w.branch, perms=('invoicing.close_rep_day',))
        login(self.client, other)
        self.assertEqual(self.client.get(reverse('invoicing:rep_days')).context['rows'], [])
        self.assertEqual(self.client.get(self.url()).status_code, 404)
        self.assertEqual(self.client.post(self.url(), {'action': 'end'}).status_code, 404)
        self.assertEqual(self.day().status, RepDay.OPEN)
        login(self.client, mine)
        self.assertEqual(len(self.client.get(reverse('invoicing:rep_days')).context['rows']), 1)
        self.client.post(self.url(), {'action': 'end'})
        self.assertEqual(self.day().status, RepDay.CLOSING)
        assertInventoryMatchesLedger(self)

    def test_the_product_search_of_the_sheet(self):
        svc.end_day(self.rep)
        login(self.client, self.w.admin)
        found = self.client.get(self.url() + '?product_q=زيت').json()['items']
        self.assertEqual([p['id'] for p in found], [self.w.product2.id])
