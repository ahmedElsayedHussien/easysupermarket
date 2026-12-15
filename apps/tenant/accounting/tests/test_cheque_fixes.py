"""مراجعة المحاسبة 3/5 — الشيكات: التصليح (تراجع، إلغاء شيك قبض)، التواريخ، الشيك المتكرر، إعادة التقديم، حساب الشريك."""
import datetime
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.accounting.models import Cheque, ChequeStatus, ChequeType, JournalItem
from apps.tenant.core.tests.factories import build_world, login, make_bank_account, make_partner, make_user

TODAY = timezone.localdate()
DAY = datetime.timedelta(days=1)


def bal(acc):
    """Debit − credit of ``acc`` over posted entries."""
    agg = JournalItem.objects.filter(account=acc, entry__status='POSTED').aggregate(d=Sum('debit'), c=Sum('credit'))
    return (agg['d'] or D('0')) - (agg['c'] or D('0'))


class ChequeBase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.bank = make_bank_account()
        cls.manager = cls.w.admin                                    # holds accounting.revert_cheque
        cls.clerk = make_user(role='ACCOUNTANT', branch=cls.w.branch, perms=('accounting.change_cheque',))

    def received(self, number='1001', amount='500', due=None, received=None, bank='بنك مصر', partner=None):
        c = Cheque.objects.create(cheque_type=ChequeType.RECEIVABLE, cheque_number=number, amount=D(amount),
                                  received_date=received or TODAY - 10 * DAY, due_date=due or TODAY - DAY,
                                  partner=partner or self.w.customer, drawer_bank_name=bank,
                                  treasury=self.w.treasury)          # the clerk's branch
        c.action_receive(user=self.manager)
        return Cheque.objects.get(pk=c.pk)

    def issued(self, number='9001', amount='300', received=None):
        c = Cheque.objects.create(cheque_type=ChequeType.PAYABLE, cheque_number=number, amount=D(amount),
                                  received_date=received or TODAY - 10 * DAY, due_date=TODAY - DAY,
                                  partner=self.w.supplier, bank_account=self.bank)
        c.action_issue(user=self.manager)
        return Cheque.objects.get(pk=c.pk)

    def fresh(self, c):
        return Cheque.objects.get(pk=c.pk)

    @property
    def customer_acc(self):
        return self.w.customer.__class__.objects.get(pk=self.w.customer.pk).receivable_account


class RevertTests(ChequeBase):
    """1) «تراجع عن آخر مرحلة» and «إلغاء شيك قبض»: the balances come back exactly, the status too."""

    def test_reverting_a_collection(self):
        c = self.received()
        notes, bank_acc = Cheque.get_notes_receivable_account(), self.bank.ensure_account()
        before = (bal(notes), bal(bank_acc))
        c.action_confirm_collection(destination=self.bank, clearance_date=TODAY, bank_fee=D('5'), user=self.manager)
        self.fresh(c).action_revert_last('بنك غلط', user=self.manager)
        c = self.fresh(c)
        self.assertEqual((bal(notes), bal(bank_acc)), before)
        self.assertEqual((c.status, c.entry_clearance_id, c.clearance_date, c.bank_fee),
                         (ChequeStatus.UNDER_COLLECTION, None, None, D('0')))
        c.action_confirm_collection(destination=self.bank, clearance_date=TODAY, user=self.manager)   # again
        self.assertEqual(self.fresh(c).status, ChequeStatus.COLLECTED)
        self.assertIn('بنك غلط', c.action_logs.filter(action__startswith='تراجع').get().notes)

    def test_reverting_a_bounce(self):
        c = self.received()
        before = bal(self.customer_acc)
        c.action_bounce('رصيد غير كافي', bounce_date=TODAY, user=self.manager)
        self.fresh(c).action_revert_last('اتسجّل بالغلط', user=self.manager)
        c = self.fresh(c)
        self.assertEqual(bal(self.customer_acc), before)
        self.assertEqual((c.status, c.entry_bounce_id, c.bounce_reason), (ChequeStatus.UNDER_COLLECTION, None, ''))

    def test_reverting_a_payable_clearance_the_bank_returned_it(self):
        c = self.issued()
        bank_acc = self.bank.ensure_account()
        before = bal(bank_acc)
        c.action_clear_payable(clearance_date=TODAY, user=self.manager)
        self.fresh(c).action_revert_last('البنك رجّع الشيك', user=self.manager)
        c = self.fresh(c)
        self.assertEqual(bal(bank_acc), before)
        self.assertEqual((c.status, c.entry_clearance_id), (ChequeStatus.ISSUED, None))

    def test_cancelling_a_received_cheque(self):
        before = bal(self.customer_acc)
        c = self.received(amount='700')
        self.assertEqual(bal(self.customer_acc), before - D('700'))
        c.action_cancel_receivable('مبلغ غلط', user=self.manager)
        self.assertEqual(bal(self.customer_acc), before)
        self.assertEqual(self.fresh(c).status, ChequeStatus.CANCELLED)
        collected = self.received(number='1002')
        collected.action_confirm_collection(destination=self.bank, clearance_date=TODAY, user=self.manager)
        with self.assertRaisesMessage(ValidationError, 'تحت التحصيل بس'):
            self.fresh(collected).action_cancel_receivable('x y z', user=self.manager)

    def test_the_permission_and_the_reason_are_required(self):
        c = self.received()
        c.action_bounce('x', bounce_date=TODAY, user=self.manager)
        with self.assertRaisesMessage(ValidationError, 'تصليح الشيك'):
            self.fresh(c).action_revert_last('سبب كافي', user=self.clerk)
        with self.assertRaisesMessage(ValidationError, 'اكتب سبب'):
            self.fresh(c).action_revert_last(' ', user=self.manager)
        login(self.client, self.clerk)
        self.client.post(reverse('accounting:cheque_revert', args=[c.pk]), {'reason': 'سبب كافي'})
        self.assertEqual(self.fresh(c).status, ChequeStatus.BOUNCED)
        login(self.client, self.manager)
        self.client.post(reverse('accounting:cheque_revert', args=[c.pk]), {'reason': 'سبب كافي'})
        self.assertEqual(self.fresh(c).status, ChequeStatus.UNDER_COLLECTION)


class DateTests(ChequeBase):
    """2) never before the cheque's own date; a received cheque is not collected before it is due."""

    def test_collection_and_bounce_never_before_receiving(self):
        c = self.received(received=TODAY - 5 * DAY, due=TODAY - 6 * DAY)
        with self.assertRaisesMessage(ValidationError, 'قبل تاريخ استلام'):
            c.action_confirm_collection(destination=self.bank, clearance_date=TODAY - 6 * DAY, user=self.manager)
        with self.assertRaisesMessage(ValidationError, 'قبل تاريخ استلام'):
            self.fresh(c).action_bounce('x', bounce_date=TODAY - 6 * DAY, user=self.manager)

    def test_before_due_is_refused_unless_the_permission_with_a_note(self):
        c = self.received(due=TODAY + 5 * DAY)
        with self.assertRaisesMessage(ValidationError, 'قبل استحقاقه'):
            c.action_confirm_collection(destination=self.bank, clearance_date=TODAY, user=self.clerk)
        self.fresh(c).action_confirm_collection(destination=self.bank, clearance_date=TODAY, user=self.manager)
        log = c.action_logs.get(to_status=ChequeStatus.COLLECTED)
        self.assertIn('تحصيل مبكر', log.notes)

    def test_a_payable_cheque_is_never_cleared_before_it_was_issued(self):
        c = self.issued(received=TODAY - 2 * DAY)
        with self.assertRaisesMessage(ValidationError, 'قبل تاريخ استلام / تحرير'):
            c.action_clear_payable(clearance_date=TODAY - 3 * DAY, user=self.manager)


class DuplicateTests(ChequeBase):
    """3) the same cheque (type, number, bank) twice is refused while the first is not cancelled."""

    def test_the_same_cheque_twice(self):
        first = self.received(number='5555', bank='بنك مصر')
        with self.assertRaisesMessage(ValidationError, 'متسجّل قبل كده'):
            self.received(number=' 5555 ', bank='بنك مصر')
        self.received(number='5555', bank='البنك الأهلي')                  # another bank: another cheque
        first.action_cancel_receivable('اتسجّل غلط', user=self.manager)
        self.received(number='5555', bank='بنك مصر')                       # the first is cancelled: fine
        self.issued(number='7777')
        with self.assertRaisesMessage(ValidationError, 'متسجّل قبل كده'):
            self.issued(number='7777')

    def test_the_screen_shows_it_and_keeps_nothing(self):
        self.received(number='6666', bank='بنك مصر')
        login(self.client, self.manager)
        r = self.client.post(reverse('accounting:cheque_receivable_create'), {
            'partner': self.w.customer.pk, 'cheque_number': '6666', 'amount': '100',
            'received_date': TODAY.isoformat(), 'due_date': TODAY.isoformat(), 'drawer_bank_name': 'بنك مصر'})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'متسجّل قبل كده')
        self.assertEqual(Cheque.objects.filter(cheque_number='6666').count(), 1)


class RepresentTests(ChequeBase):
    """4) a bounced cheque re-presented: the same cheque under collection again, logged; it may bounce again."""

    def test_represent_then_collect_or_bounce_again(self):
        c = self.received(amount='400')
        notes = Cheque.get_notes_receivable_account()
        customer_before = bal(self.customer_acc)
        c.action_bounce('رصيد غير كافي', bounce_date=TODAY - 2 * DAY, user=self.manager)
        self.assertEqual(bal(self.customer_acc), customer_before + D('400'))
        with self.assertRaisesMessage(ValidationError, 'قبل تاريخ الارتداد'):
            self.fresh(c).action_represent(TODAY - 3 * DAY, user=self.manager)
        self.fresh(c).action_represent(TODAY - DAY, user=self.manager)
        c = self.fresh(c)
        self.assertEqual((c.status, Cheque.objects.filter(cheque_number=c.cheque_number).count()),
                         (ChequeStatus.UNDER_COLLECTION, 1))
        self.assertEqual(bal(self.customer_acc), customer_before)
        self.assertEqual(c.entry_represent.date, TODAY - DAY)
        self.assertTrue(c.action_logs.filter(action__startswith='إعادة تقديم').exists())
        c.action_bounce('تاني', bounce_date=TODAY, user=self.manager)          # bounces again: a new entry
        self.fresh(c).action_represent(TODAY, user=self.manager)
        self.fresh(c).action_confirm_collection(destination=self.bank, clearance_date=TODAY, user=self.manager)
        self.assertEqual(bal(notes), D('0'))
        self.assertEqual(self.fresh(c).status, ChequeStatus.COLLECTED)

    def test_cancelling_after_a_re_presentation_reverses_exactly_one_entry(self):
        notes = Cheque.get_notes_receivable_account()
        customer_before, notes_before = bal(self.customer_acc), bal(notes)
        c = self.received(amount='450')                                    # 1) receive
        c.action_bounce('رصيد غير كافي', bounce_date=TODAY - DAY, user=self.manager)   # 2) bounce
        self.fresh(c).action_represent(TODAY, user=self.manager)           # 3) re-present
        reversals_before = c.action_logs.count()
        self.fresh(c).action_cancel_receivable('العميل دفع كاش بدله', user=self.manager)  # 4) cancel
        c = self.fresh(c)
        self.assertEqual(c.status, ChequeStatus.CANCELLED)
        self.assertEqual((bal(self.customer_acc), bal(notes)), (customer_before, notes_before))
        # one reversal only: the re-presentation's (receive, bounce, re-present, its reversal = 4 entries)
        from apps.tenant.accounting.models import JournalEntry
        self.assertEqual(JournalEntry.objects.filter(reference__startswith=f'CHQ-{c.pk}-').count(), 3)
        self.assertEqual(JournalEntry.objects.filter(reversal_of__reference__startswith=f'CHQ-{c.pk}-').count(), 1)
        self.assertEqual(JournalEntry.objects.get(reversal_of__reference__startswith=f'CHQ-{c.pk}-').reversal_of_id,
                         c.entry_represent_id)
        self.assertEqual(c.action_logs.count(), reversals_before + 1)

    def test_the_screen_re_presents(self):
        c = self.received()
        c.action_bounce('x', bounce_date=TODAY, user=self.manager)
        login(self.client, self.clerk)                                     # change_cheque is enough
        self.client.post(reverse('accounting:cheque_represent', args=[c.pk]), {'represent_date': TODAY.isoformat()})
        self.assertEqual(self.fresh(c).status, ChequeStatus.UNDER_COLLECTION)


class PartnerAccountTests(ChequeBase):
    """5) a partner without an account of his own: a clear refusal, never the general 1130 / 2110."""

    def test_no_own_account_is_refused_clearly_and_the_screen_keeps_nothing(self):
        bare = make_partner('عميل من غير حساب', 'CUSTOMER')
        type(bare).objects.filter(pk=bare.pk).update(receivable_account=None, payable_account=None, account=None)
        with self.assertRaisesMessage(ValidationError, 'مالوش حساب خاص'):
            self.received(number='8888', partner=type(bare).objects.get(pk=bare.pk))
        login(self.client, self.manager)
        r = self.client.post(reverse('accounting:cheque_receivable_create'), {
            'partner': bare.pk, 'cheque_number': '8889', 'amount': '100',
            'received_date': TODAY.isoformat(), 'due_date': TODAY.isoformat(), 'drawer_bank_name': 'بنك مصر'})
        self.assertContains(r, 'مالوش حساب خاص')
        self.assertFalse(Cheque.objects.filter(cheque_number='8889').exists())

    def test_the_permission_is_the_manager_s_not_the_accountant_s(self):
        from apps.tenant.core.permission_catalog import ALL_PERMS, ROLE_DEFAULTS
        self.assertIn('accounting.revert_cheque', ALL_PERMS)
        self.assertIn('accounting.revert_cheque', ROLE_DEFAULTS['MANAGER'])
        self.assertNotIn('accounting.revert_cheque', ROLE_DEFAULTS['ACCOUNTANT'])
