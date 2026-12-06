"""مراجعة المبيعات 1 — بند 2: مفيش صرف ولا تحصيل في درج وردية مفتوحة لكاشير تاني (المصروف، شراء أصل نقدي،
قسط قرض، تحصيل شيك في خزنة). صاحب الوردية نفسه: مسموح."""
import datetime
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.accounting.models import (Cheque, ChequeStatus, ChequeType, Expense, FixedAsset, Loan,
                                           LoanInstallment)
from apps.tenant.core.tests.factories import account, build_world, login
from apps.tenant.invoicing.models import POSSession
from apps.tenant.invoicing.tests.test_shift_drawer import put_cash

TODAY = timezone.localdate()
BUSY = 'وردية مفتوحة'


class DrawerGuardTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        put_cash(cls.w.treasury, D('50000'))

    def setUp(self):
        self.session = POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.cashier,
                                                 opening_balance=D('50000'))

    def expense(self, user):
        return Expense.objects.create(branch=self.w.branch, expense_account=account('5310'), amount=D('100'),
                                      payment_account=self.w.treasury.ensure_account(), description='x',
                                      created_by=user)

    def test_an_expense_from_another_cashiers_drawer_is_refused(self):
        e = self.expense(self.w.admin)
        with self.assertRaisesMessage(ValidationError, BUSY):
            e.confirm_expense(user=self.w.admin)
        self.assertEqual(Expense.objects.get(pk=e.pk).status, Expense.DRAFT)
        login(self.client, self.w.admin)
        r = self.client.post(reverse('accounting:expense_confirm', args=[e.pk]), follow=True)
        self.assertContains(r, BUSY)
        e = self.expense(self.w.cashier)
        e.confirm_expense(user=self.w.cashier)                            # the shift's own cashier: fine
        self.assertEqual(Expense.objects.get(pk=e.pk).status, Expense.POSTED)

    def test_a_cash_asset_from_another_cashiers_drawer_is_refused(self):
        from apps.tenant.accounting.asset_services import book_asset_acquisition
        a = FixedAsset.objects.create(name='ثلاجة', purchase_date=TODAY, purchase_cost=D('1000'),
                                      useful_life_years=D('5'), asset_account=account('1210'),
                                      accumulated_depreciation_account=account('1220'),
                                      depreciation_expense_account=account('5220'))
        with self.assertRaisesMessage(ValidationError, BUSY):
            book_asset_acquisition(a, 'TREASURY', treasury=self.w.treasury, user=self.w.admin)
        self.assertIsNotNone(book_asset_acquisition(a, 'TREASURY', treasury=self.w.treasury, user=self.w.cashier))

    def test_a_loan_instalment_from_another_cashiers_drawer_is_refused(self):
        loan = Loan.objects.create(name='قرض', lender_name='بنك', principal_amount=D('1000'), start_date=TODAY,
                                   installments_count=2, first_due_date=TODAY, loan_account=account('2210'),
                                   interest_expense_account=account('5220'))
        loan.generate_installments_schedule()
        inst = loan.installments.order_by('installment_number').first()
        login(self.client, self.w.admin)
        r = self.client.post(reverse('accounting:loan_installment_pay', args=[inst.pk]), {
            'payment_date': TODAY.isoformat(), 'payment_destination': 'TREASURY', 'treasury': self.w.treasury.pk},
            follow=True)
        self.assertContains(r, BUSY)
        self.assertFalse(LoanInstallment.objects.get(pk=inst.pk).is_paid)

    def test_a_cheque_collected_into_another_cashiers_drawer_is_refused(self):
        c = Cheque.objects.create(cheque_type=ChequeType.RECEIVABLE, cheque_number='7001', amount=D('300'),
                                  received_date=TODAY - datetime.timedelta(days=10),
                                  due_date=TODAY - datetime.timedelta(days=1), partner=self.w.customer,
                                  drawer_bank_name='بنك')
        c.action_receive(user=self.w.admin)
        c = Cheque.objects.get(pk=c.pk)
        with self.assertRaisesMessage(ValidationError, BUSY):
            c.action_confirm_collection(destination=self.w.treasury, clearance_date=TODAY, user=self.w.admin)
        c = Cheque.objects.get(pk=c.pk)
        self.assertNotEqual(c.status, ChequeStatus.COLLECTED)
        c.action_confirm_collection(destination=self.w.treasury, clearance_date=TODAY, user=self.w.cashier)
        self.assertEqual(Cheque.objects.get(pk=c.pk).status, ChequeStatus.COLLECTED)


class ExpensePaymentAccountTests(TestCase):
    """3) the expense is paid from a treasury, a bank or an e-wallet — never from stock (1140) or a customer."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_the_model_refuses_another_account(self):
        for code in ('1140', self.w.customer.receivable_account.code):
            e = Expense(branch=self.w.branch, expense_account=account('5310'), amount=D('100'),
                        payment_account=account(code), description='x', created_by=self.w.admin)
            with self.assertRaisesMessage(ValidationError, 'خزنة أو بنك أو محفظة'):
                e.full_clean()
            e.save()
            with self.assertRaisesMessage(ValidationError, 'خزنة أو بنك أو محفظة'):
                e.confirm_expense(user=self.w.admin)
            self.assertEqual(Expense.objects.get(pk=e.pk).status, Expense.DRAFT)
        e = Expense(branch=self.w.branch, expense_account=account('5310'), amount=D('100'),
                    payment_account=self.w.treasury.ensure_account(), description='x', created_by=self.w.admin)
        e.full_clean()                                                     # a treasury: fine

    def test_the_form_offers_only_money_boxes(self):
        from apps.tenant.accounting.forms import ExpenseForm
        from apps.tenant.accounting.models import money_box_account_ids
        form = ExpenseForm(user=self.w.admin)
        ids = set(form.fields['payment_account'].queryset.values_list('pk', flat=True))
        self.assertTrue(ids)
        self.assertTrue(ids <= money_box_account_ids())
        self.assertNotIn(account('1140').pk, ids)
