"""مراجعة المحاسبة 2/5 — السندات والخزن والتحويلات: اختيار الخزنة من غير «أول واحدة»، رصيد الخزنة في الصرف والإلغاء
والتعديل، إلغاء التحويل، رصيد أول المدة، رقم السند، والفورم من غير لفة ensure_account."""
import datetime
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from apps.tenant.accounting.models import (Account, BankAccount, InternalTransfer, JournalEntry, Treasury, Voucher,
                                           adjust_opening_balance)
from apps.tenant.core.tests.factories import (account, build_world, make_bank_account, make_branch, make_treasury,
                                              make_user, system_settings)

TODAY = timezone.localdate()


def balance_of(box):
    return Account.objects.get(pk=box.ensure_account().pk).current_balance


def voucher(w, kind, amount, treasury='default', method=Voucher.CASH, **kw):
    v = Voucher.objects.create(voucher_type=kind, amount=D(str(amount)), account=account('3100'),
                               payment_method=method, branch=kw.pop('branch', w.branch),
                               treasury=w.treasury if treasury == 'default' else treasury, **kw)
    return v


def fund(w, box, amount):
    """Put ``amount`` into ``box`` with a posted receipt."""
    v = voucher(w, Voucher.RECEIPT, amount, treasury=box)
    v.confirm_voucher()
    return v


class MoneyBoxChoiceTests(TestCase):
    """1) the voucher's box, else its shift's, else its branch's default — never «the first one»."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_no_treasury_and_no_branch_default_is_refused_and_never_another_branch_s(self):
        far = make_treasury(make_branch(), 'خزنة فرع تاني')
        system_settings(default_pos_treasury=far)                     # a global default of ANOTHER branch
        v = voucher(self.w, Voucher.RECEIPT, 50, treasury=None)
        self.assertIsNone(v.payment_account)                           # read only: nothing looked up
        with self.assertRaisesMessage(ValidationError, 'حدد الخزنة'):
            v.confirm_voucher()
        v.refresh_from_db()
        self.assertEqual((v.status, v.treasury_id), (Voucher.DRAFT, None))
        self.assertEqual(balance_of(far), D('0'))

    def test_the_branch_default_is_used_and_saved_once(self):
        from apps.tenant.core.models import Branch
        Branch.objects.filter(pk=self.w.branch.pk).update(default_pos_treasury=self.w.treasury)
        v = voucher(self.w, Voucher.RECEIPT, 50, treasury=None)
        Voucher.objects.get(pk=v.pk).confirm_voucher()                 # its branch as stored (with the default)
        v.refresh_from_db()
        self.assertEqual((v.status, v.treasury_id), (Voucher.POSTED, self.w.treasury.pk))

    def test_a_bank_voucher_without_a_bank_is_refused(self):
        make_bank_account()                                            # exists, but nobody chose it
        v = voucher(self.w, Voucher.RECEIPT, 50, treasury=None, method=Voucher.CARD)
        with self.assertRaisesMessage(ValidationError, 'حدد البنك'):
            v.confirm_voucher()


class TreasuryBalanceTests(TestCase):
    """2) a payment never takes a treasury below zero; 3) cancelling / editing a receipt, cancelling a transfer."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_a_cash_payment_beyond_the_balance_is_refused(self):
        fund(self.w, self.w.treasury, 100)
        with self.assertRaisesMessage(ValidationError, 'مش مكفي'):
            voucher(self.w, Voucher.PAYMENT, 150).confirm_voucher()
        voucher(self.w, Voucher.PAYMENT, 100).confirm_voucher()
        self.assertEqual(balance_of(self.w.treasury), D('0'))

    def test_the_cash_part_of_a_split_payment_too(self):
        bank = make_bank_account(opening_balance=D('1000'))
        fund(self.w, self.w.treasury, 30)
        v = voucher(self.w, Voucher.PAYMENT, 100, method=Voucher.SPLIT, bank_account=bank,
                    paid_cash=D('60'), paid_card=D('40'))
        with self.assertRaisesMessage(ValidationError, 'مش مكفي'):
            v.confirm_voucher()

    def test_a_bank_never_goes_below_zero_either(self):
        bank = make_bank_account(opening_balance=D('20'))
        with self.assertRaisesMessage(ValidationError, 'مش مكفي'):
            voucher(self.w, Voucher.PAYMENT, 50, treasury=None, method=Voucher.CARD, bank_account=bank).confirm_voucher()

    def test_cancelling_a_receipt_whose_cash_left_the_treasury(self):
        receipt = fund(self.w, self.w.treasury, 100)
        voucher(self.w, Voucher.PAYMENT, 80).confirm_voucher()          # 20 left
        with self.assertRaisesMessage(ValidationError, 'مش مكفي'):
            Voucher.objects.get(pk=receipt.pk).cancel_voucher(user=self.w.admin)
        self.assertEqual(Voucher.objects.get(pk=receipt.pk).status, Voucher.POSTED)

    def test_editing_a_receipt_to_less_needs_the_difference_in_the_treasury(self):
        from django.test import Client
        from django.urls import reverse
        from apps.tenant.core.tests.factories import login
        receipt = fund(self.w, self.w.treasury, 100)
        voucher(self.w, Voucher.PAYMENT, 80).confirm_voucher()          # 20 left
        client = login(Client(), self.w.admin)
        data = {'date': TODAY.isoformat(), 'amount': '10', 'payment_method': Voucher.CASH,
                'treasury': self.w.treasury.pk, 'partner': self.w.customer.pk, 'description': 'edit'}
        client.post(reverse('accounting:voucher_update', args=[receipt.pk]), data)        # needs 90 out: refused
        self.assertEqual(Voucher.objects.get(pk=receipt.pk).amount, D('100'))
        client.post(reverse('accounting:voucher_update', args=[receipt.pk]), {**data, 'amount': '90'})   # 10 out
        self.assertEqual(Voucher.objects.get(pk=receipt.pk).amount, D('90'))
        self.assertEqual(balance_of(self.w.treasury), D('10'))

    def test_a_rep_s_box_after_he_handed_cash_over(self):
        from apps.tenant.invoicing.models import RepCashHandover, SalesRep
        box = make_treasury(self.w.branch, 'خزنة المندوب')
        rep = SalesRep.objects.create(employee=make_user(role='SALES_REP', branch=self.w.branch).employee_profile,
                                      treasury=box)
        receipt = fund(self.w, box, 100)
        RepCashHandover.objects.create(rep=rep, amount=D('100'), treasury=self.w.treasury)
        with self.assertRaisesMessage(ValidationError, 'ورّد نقدية'):
            Voucher.objects.get(pk=receipt.pk).cancel_voucher(user=self.w.admin)

    def test_cancelling_a_received_transfer_needs_the_money_in_the_receiving_box(self):
        other = make_treasury(self.w.branch, 'خزنة تانية')
        fund(self.w, self.w.treasury, 100)
        t = InternalTransfer.objects.create(amount=D('100'), from_account_type=InternalTransfer.TREASURY,
                                            from_treasury=self.w.treasury, to_account_type=InternalTransfer.TREASURY,
                                            to_treasury=other, date=TODAY)
        t.confirm_transfer()
        voucher(self.w, Voucher.PAYMENT, 80, treasury=other).confirm_voucher()
        with self.assertRaisesMessage(ValidationError, 'مش مكفي'):
            InternalTransfer.objects.get(pk=t.pk).cancel_transfer(user=self.w.admin)

    def test_an_inter_branch_transfer_received_is_cancelled_by_the_receiver_or_the_admin(self):
        far_branch = make_branch()
        far = make_treasury(far_branch, 'خزنة الفرع التاني')
        fund(self.w, self.w.treasury, 100)
        t = InternalTransfer.objects.create(amount=D('100'), from_account_type=InternalTransfer.TREASURY,
                                            from_treasury=self.w.treasury, to_account_type=InternalTransfer.TREASURY,
                                            to_treasury=far, date=TODAY)
        t.confirm_transfer()
        InternalTransfer.objects.get(pk=t.pk).receive_transfer(user=self.w.admin)
        sender = make_user(role='ACCOUNTANT', branch=self.w.branch)
        with self.assertRaisesMessage(ValidationError, 'الفرع اللي استلمه'):
            InternalTransfer.objects.get(pk=t.pk).cancel_transfer(user=sender)
        InternalTransfer.objects.get(pk=t.pk).cancel_transfer(user=self.w.admin)
        self.assertEqual(InternalTransfer.objects.get(pk=t.pk).status, InternalTransfer.CANCELLED)


class OpeningBalanceTests(TestCase):
    """4) the opening balance / date locked after creation, «تعديل الرصيد الافتتاحي»; type / branch locked."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_the_ordinary_edit_is_refused_the_adjustment_reverses_and_rebooks(self):
        box = make_treasury(self.w.branch, 'خزنة بافتتاحي', opening_balance=D('500'))
        self.assertEqual(balance_of(box), D('500'))
        box.opening_balance = D('800')
        with self.assertRaisesMessage(ValidationError, 'مقفولين بعد الإنشاء'):
            box.save()
        before = JournalEntry.objects.count()
        adjust_opening_balance(Treasury.objects.get(pk=box.pk), D('800'), user=self.w.admin)
        self.assertEqual(JournalEntry.objects.count(), before + 2)               # a reversal + a new entry
        self.assertEqual(balance_of(box), D('800'))
        self.assertEqual(Treasury.objects.get(pk=box.pk).opening_balance, D('800'))

    def test_the_screen_s_button_is_the_admin_s(self):
        from django.test import Client
        from django.urls import reverse
        from apps.tenant.core.tests.factories import login
        bank = make_bank_account(opening_balance=D('300'))
        url = reverse('accounting:money_box_adjust_opening', args=['bank', bank.pk])
        clerk = make_user(role='ACCOUNTANT', branch=self.w.branch, perms=('accounting.change_bankaccount',))
        login(Client(), clerk).post(url, {'opening_balance': '50'})
        self.assertEqual(BankAccount.objects.get(pk=bank.pk).opening_balance, D('300'))
        login(Client(), self.w.admin).post(url, {'opening_balance': '50'})
        self.assertEqual(balance_of(BankAccount.objects.get(pk=bank.pk)), D('50'))

    def test_the_branch_moves_with_only_an_opening_balance_not_after_a_voucher(self):
        box = make_treasury(self.w.branch, 'خزنة فرعها غلط', opening_balance=D('200'))
        right = make_branch()
        fixed = Treasury.objects.get(pk=box.pk)
        fixed.branch = right
        fixed.save()                                                              # only the opening entry: fine
        self.assertEqual(Treasury.objects.get(pk=box.pk).branch_id, right.pk)
        typed = Treasury.objects.get(pk=box.pk)
        typed.treasury_type = Treasury.BANK
        with self.assertRaisesMessage(ValidationError, 'نوع الخزنة مقفول'):    # the type: any movement
            typed.save()
        voucher(self.w, Voucher.RECEIPT, 10, treasury=box, branch=right).confirm_voucher()
        moved = Treasury.objects.get(pk=box.pk)
        moved.branch = self.w.branch
        with self.assertRaisesMessage(ValidationError, 'غير الرصيد الافتتاحي'):
            moved.save()

    def test_type_and_branch_locked_once_the_account_moved(self):
        box = make_treasury(self.w.branch, 'خزنة عليها حركة')
        fresh = Treasury.objects.get(pk=box.pk)
        fresh.treasury_type = Treasury.BANK                                       # no movement yet: fine
        fresh.save()
        fund(self.w, box, 10)
        moved = Treasury.objects.get(pk=box.pk)
        moved.branch = make_branch()
        with self.assertRaisesMessage(ValidationError, 'مقفول'):
            moved.save()


class NumberAndFormTests(TestCase):
    """5) the voucher number's year is its date's; 6) the form no longer heals every money box."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_the_number_year_is_the_voucher_date_s(self):
        v = voucher(self.w, Voucher.RECEIPT, 10, date=datetime.date(TODAY.year - 1, 6, 1))
        self.assertTrue(v.voucher_number.startswith(f'REC-{TODAY.year - 1}-'))

    def test_opening_the_form_heals_nothing(self):
        from apps.tenant.accounting.forms import VoucherForm
        bare = make_treasury(self.w.branch, 'خزنة من غير حساب')
        Treasury.objects.filter(pk=bare.pk).update(account=None)
        VoucherForm(user=self.w.admin)
        self.assertIsNone(Treasury.objects.get(pk=bare.pk).account_id)


def _isolated_world():
    from types import SimpleNamespace
    from apps.tenant.core.tests.factories import _uid, make_partner, seed_chart_of_accounts
    seed_chart_of_accounts()
    system_settings()
    branch = make_branch()
    return SimpleNamespace(branch=branch, treasury=make_treasury(branch, _uid('خزنة ')),
                           customer=make_partner(partner_type='CUSTOMER'))


class ConcurrentPaymentsTests(TransactionTestCase):
    """2) two payments from the same treasury at the same moment: never both past its balance."""

    def test_two_payments_at_once_do_not_both_pass(self):
        if connection.vendor != 'postgresql':
            self.skipTest('needs PostgreSQL row locks')
        w = _isolated_world()
        fund(w, w.treasury, 100)
        drafts = [voucher(w, Voucher.PAYMENT, 70).pk for _ in range(2)]
        tenant = getattr(connection, 'tenant', None)

        def attempt(pk):
            try:
                if tenant is not None and hasattr(connection, 'set_tenant'):
                    connection.set_tenant(tenant)
                Voucher.objects.get(pk=pk).confirm_voucher()
                return 'OK'
            except ValidationError:
                return 'REFUSED'
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, drafts))
        self.assertEqual(sorted(outcomes), ['OK', 'REFUSED'])
        self.assertEqual(balance_of(w.treasury), D('30'))
