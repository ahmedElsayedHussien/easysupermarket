"""accounting.money_access: a branch user's money boxes (his branch's treasuries, his branch's and the company's banks /
e-wallets), and the direction: into the company's bank by anyone, out of it by the admin only — on the forms, and in
JournalEntry.post() whatever the screen."""
from decimal import Decimal as D

from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.accounting.forms import (
    ChequeCollectForm, ExpenseForm, FixedAssetDisposalForm, FixedAssetForm, InternalTransferForm, LoanForm,
    LoanInstallmentPayForm, PayableChequeForm, VoucherForm)
from apps.tenant.accounting.models import (
    BankAccount, Cheque, EWallet, Expense, FixedAsset, InternalTransfer, JournalEntry, Loan, LoanInstallment, Voucher)
from apps.tenant.accounting.money_access import (
    PAY_FROM_BANK_MESSAGE, PAY_FROM_WALLET_MESSAGE, assert_can_pay_from, assert_can_use_box)
from apps.tenant.accounting.posting import post_entry
from apps.tenant.core.tests.factories import (
    account, assertInventoryMatchesLedger, build_world, login, make_branch, make_treasury, make_user)

TODAY = timezone.localdate()


class MoneyAccessCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = w = build_world()
        cls.other = make_branch('فرع تاني')
        cls.box = make_treasury(w.branch, 'خزنة فرعي', opening_balance=D('5000'))
        cls.box_b = make_treasury(cls.other, 'خزنة الفرع التاني', opening_balance=D('5000'))
        bank = lambda name, branch: BankAccount.objects.create(name=name, branch=branch, opening_balance=D('5000'))
        cls.own, cls.foreign, cls.company = bank('بنك فرعي', w.branch), bank('بنك الفرع التاني', cls.other), \
            bank('بنك الشركة', None)
        cls.wallet = EWallet.objects.create(name='محفظة الشركة', opening_balance=D('5000'))
        cls.user = make_user('money_branch', role='MANAGER', branch=w.branch)
        cls.user.user_permissions.set(Permission.objects.all())
        cls.admin = w.admin
        cls.loan = Loan.objects.create(
            code='LN-M', name='قرض', lender_name='بنك', branch=w.branch, principal_amount=D('200'),
            total_amount=D('200'), start_date=TODAY, first_due_date=TODAY, loan_account=account('2210'),
            interest_expense_account=account('5241'))
        cls.insts = [LoanInstallment.objects.create(loan=cls.loan, installment_number=n, due_date=TODAY,
                                                    principal_amount=D('100'), total_amount=D('100')) for n in (1, 2)]

    def tearDown(self):
        assertInventoryMatchesLedger(self)

    def post(self, name, data, *args):
        before = JournalEntry.objects.count()
        r = self.client.post(reverse(f'accounting:{name}', args=args), data, follow=True)
        self.said = ' '.join(str(m) for m in (r.context or {}).get('messages', []) or [])
        self.errors = str(r.context['form'].errors) if r.context and 'form' in r.context else ''
        return JournalEntry.objects.count() - before

    def transfer(self, source, dest):
        kinds = {'Treasury': ('TREASURY', 'treasury'), 'BankAccount': ('BANK', 'bank_account'),
                 'EWallet': ('EWALLET', 'ewallet')}
        (fk, ff), (tk, tf) = kinds[type(source).__name__], kinds[type(dest).__name__]
        n = InternalTransfer.objects.count()
        self.post('transfer_create', {'date': TODAY.isoformat(), 'amount': '50', 'from_account_type': fk,
                                      f'from_{ff}': source.pk, 'to_account_type': tk, f'to_{tf}': dest.pk})
        if InternalTransfer.objects.count() == n:
            return 'refused'
        t = InternalTransfer.objects.order_by('-pk').first()
        self.post('transfer_confirm', {}, t.pk)
        t.refresh_from_db()
        return t.status

    def pay(self, inst, box):
        kind = 'BANK' if isinstance(box, BankAccount) else 'TREASURY'
        field = 'bank_account' if kind == 'BANK' else 'treasury'
        self.post('loan_installment_pay', {'payment_date': TODAY.isoformat(), 'payment_destination': kind,
                                           field: box.pk}, inst.pk)
        inst.refresh_from_db()
        return inst.is_paid


class DirectionTests(MoneyAccessCase):

    def cheque(self):
        c = Cheque.objects.create(cheque_type='RECEIVABLE', cheque_number=f'M-{Cheque.objects.count()}', amount=D('100'),
                                  received_date=TODAY, due_date=TODAY, partner=self.w.customer, treasury=self.box,
                                  drawer_bank_name='بنك')
        c.action_receive()
        return c

    def collect(self, c, bank):
        self.post('cheque_collect', {'destination_type': 'BANK', 'bank_account': bank.pk,
                                     'clearance_date': TODAY.isoformat()}, c.pk)
        c.refresh_from_db()
        return c.status

    def test_a_branch_user_collects_a_cheque_into_the_companys_bank(self):
        login(self.client, self.user)
        self.assertEqual(self.collect(self.cheque(), self.company), 'COLLECTED', self.said)
        self.assertNotEqual(self.collect(self.cheque(), self.foreign), 'COLLECTED')

    def test_he_transfers_into_the_companys_bank_and_not_out_of_it(self):
        login(self.client, self.user)
        self.assertEqual(self.transfer(self.box, self.company), 'POSTED')
        self.assertEqual(self.transfer(self.company, self.box), 'refused')
        self.assertIn(PAY_FROM_BANK_MESSAGE, self.errors)
        self.assertEqual(self.transfer(self.wallet, self.box), 'refused')
        self.assertIn(PAY_FROM_WALLET_MESSAGE, self.errors)
        self.assertEqual(self.transfer(self.own, self.box), 'POSTED')
        self.assertEqual(self.transfer(self.foreign, self.box), 'refused')
        self.assertEqual(self.transfer(self.box, self.foreign), 'refused')

    def test_an_installment_out_of_his_boxes_only(self):
        login(self.client, self.user)
        for box in (self.box_b, self.foreign, self.company):
            self.assertFalse(self.pay(self.insts[0], box), box)
        self.assertIn(PAY_FROM_BANK_MESSAGE, self.said)
        self.assertTrue(self.pay(self.insts[0], self.box), self.said)
        self.assertTrue(self.pay(self.insts[1], self.own), self.said)

    def test_the_admin_does_them_all(self):
        login(self.client, self.admin)
        self.assertEqual(self.transfer(self.company, self.box), 'POSTED', self.errors)
        self.assertTrue(self.pay(self.insts[0], self.box_b), self.said)
        self.assertTrue(self.pay(self.insts[1], self.company), self.said)

    def test_a_draft_transfer_out_of_it_waits_for_the_admin(self):
        t = InternalTransfer.objects.create(amount=D('50'), from_account_type='BANK', from_bank_account=self.company,
                                            to_account_type='TREASURY', to_treasury=self.box, created_by=self.user)
        login(self.client, self.user)
        self.assertEqual(self.post('transfer_confirm', {}, t.pk), 0)
        self.assertIn(PAY_FROM_BANK_MESSAGE, self.said)
        login(self.client, self.admin)
        self.assertEqual(self.post('transfer_confirm', {}, t.pk), 1, self.said)

    def test_a_payable_cheque_on_it_is_the_admins(self):
        data = {'partner': self.w.supplier.pk, 'bank_account': self.company.pk, 'cheque_number': 'P-1', 'amount': '100',
                'received_date': TODAY.isoformat(), 'due_date': TODAY.isoformat()}
        form = PayableChequeForm(data, user=self.user)
        self.assertFalse(form.is_valid())
        self.assertIn(PAY_FROM_BANK_MESSAGE, str(form.errors))
        self.assertTrue(PayableChequeForm(data, user=self.admin).is_valid())
        c = Cheque.objects.create(cheque_type='PAYABLE', cheque_number='P-2', amount=D('100'), received_date=TODAY,
                                  due_date=TODAY, partner=self.w.supplier, bank_account=self.company)
        with self.assertRaisesMessage(ValidationError, PAY_FROM_BANK_MESSAGE):
            c.action_issue(user=self.user)
        c.action_issue(user=self.admin)

    def test_an_expense_and_a_payment_voucher_out_of_it(self):
        e = Expense.objects.create(branch=self.w.branch, expense_account=account('5241'), amount=D('5'),
                                   payment_account=self.company.account, description='مصروف')
        with self.assertRaisesMessage(ValidationError, PAY_FROM_BANK_MESSAGE):
            e.confirm_expense(user=self.user)
        e.refresh_from_db()
        e.confirm_expense(user=self.admin)
        login(self.client, self.user)
        data = {'date': TODAY.isoformat(), 'partner': self.w.supplier.pk, 'amount': '10', 'payment_method': 'CARD',
                'bank_account': self.company.pk, 'description': 'دفع'}
        self.assertEqual(self.post('payment_create', data), 0)
        self.assertIn(PAY_FROM_BANK_MESSAGE, self.errors)
        self.assertFalse(Voucher.objects.exists())
        self.assertEqual(self.post('payment_create', {**data, 'bank_account': self.own.pk}), 1, self.errors)
        self.assertEqual(self.post('receipt_create', {**data, 'partner': self.w.customer.pk}), 1, self.errors)

    def asset(self, box):
        kind = 'BANK' if isinstance(box, BankAccount) else 'TREASURY'
        n = FixedAsset.objects.count()
        self.post('fixed_asset_create', {
            'name': 'تلاجة', 'category': 'EQUIPMENT', 'purchase_date': TODAY.isoformat(), 'purchase_cost': '100',
            'salvage_value': '0', 'opening_accumulated_depreciation': '0', 'useful_life_years': '5',
            'depreciation_rate': '20', 'asset_account': account('1215').pk,
            'accumulated_depreciation_account': account('1220').pk, 'depreciation_expense_account': account('5220').pk,
            'payment_method_type': kind, 'bank_account' if kind == 'BANK' else 'treasury': box.pk})
        return FixedAsset.objects.count() - n

    def test_an_asset_bought_out_of_his_boxes_only(self):
        login(self.client, self.user)
        self.assertEqual(self.asset(self.company), 0)
        self.assertIn(PAY_FROM_BANK_MESSAGE, self.errors)
        self.assertEqual(self.asset(self.box_b), 0)
        self.assertEqual(self.asset(self.box), 1, self.errors)
        self.assertEqual(self.asset(self.own), 1, self.errors)
        login(self.client, self.admin)
        self.assertEqual(self.asset(self.company), 1, self.errors)

    def test_a_manual_entry_out_of_it_is_refused_too(self):
        """Whatever the screen: the rule is in JournalEntry.post()."""
        def entry(user, dr, cr):
            return post_entry(reference='MA', description='قيد', kind='MANUAL', user=user,
                              lines=[(dr.account, 10, 0), (cr.account, 0, 10)])
        with self.assertRaisesMessage(ValidationError, PAY_FROM_BANK_MESSAGE):
            entry(self.user, self.box, self.company)
        with self.assertRaises(ValidationError):
            entry(self.user, self.box, self.box_b)
        with self.assertRaises(ValidationError):
            entry(self.user, self.box_b, self.box)
        entry(self.user, self.company, self.box)
        entry(self.admin, self.box, self.company)

    def test_undoing_his_own_deposit_still_works(self):
        login(self.client, self.user)
        self.assertEqual(self.transfer(self.box, self.company), 'POSTED')
        t = InternalTransfer.objects.get()
        self.post('transfer_cancel', {}, t.pk)
        t.refresh_from_db()
        self.assertEqual(t.status, 'CANCELLED', self.said)


class ListTests(MoneyAccessCase):

    def offered(self, form, name):
        return {getattr(v, 'value', v) for v, _ in form.fields[name].widget.choices if v}

    def test_the_lists_of_a_branch_user(self):
        voucher = VoucherForm(user=self.user)
        banks, transfer = {self.own.pk, self.company.pk}, InternalTransferForm(user=self.user)
        for form, name, expected in (
                (FixedAssetForm(user=self.user), 'bank_account', {self.own.pk}),
                (LoanForm(user=self.user), 'bank_account', banks),
                (LoanInstallmentPayForm(user=self.user), 'bank_account', {self.own.pk}),
                (FixedAssetDisposalForm(user=self.user), 'bank_account', banks),
                (ChequeCollectForm(user=self.user), 'bank_account', banks),
                (PayableChequeForm(user=self.user), 'bank_account', {self.own.pk}),
                (voucher, 'bank_account', banks), (voucher, 'transfer_bank_account', banks),
                (voucher, 'ewallet', {self.wallet.pk}),
                (transfer, 'from_bank_account', {self.own.pk}), (transfer, 'from_ewallet', set()),
                (transfer, 'to_bank_account', banks), (transfer, 'to_ewallet', {self.wallet.pk})):
            self.assertEqual(self.offered(form, name), expected, f'{type(form).__name__}.{name}')
            if 'treasury' in form.fields:
                self.assertNotIn(self.box_b.pk, self.offered(form, 'treasury'), type(form).__name__)
        paid_from = set(ExpenseForm(user=self.user).fields['payment_account'].queryset)
        self.assertIn(self.own.account, paid_from)
        self.assertFalse(paid_from & {self.company.account, self.foreign.account, self.box_b.account, self.wallet.account})

    def test_the_admin_sees_every_one(self):
        for form in (FixedAssetForm(user=self.admin), LoanForm(user=self.admin), LoanInstallmentPayForm(user=self.admin)):
            self.assertLessEqual({self.own.pk, self.foreign.pk, self.company.pk}, self.offered(form, 'bank_account'))
            self.assertIn(self.box_b.pk, self.offered(form, 'treasury'))

    def test_the_rule_itself(self):
        for box in (self.box, self.own):
            assert_can_pay_from(self.user, box)
            assert_can_pay_from(self.user, box.account)
        for box in (self.company, self.company.account, self.wallet, self.box_b, self.foreign):
            with self.assertRaises(ValidationError):
                assert_can_pay_from(self.user, box)
            assert_can_pay_from(self.admin, box)
            assert_can_pay_from(None, box)                       # a job, no user
        for box in (self.box, self.own, self.company, self.wallet):
            assert_can_use_box(self.user, box)
        with self.assertRaises(ValidationError):
            assert_can_use_box(make_user('nowhere', role='MANAGER'), self.company)
