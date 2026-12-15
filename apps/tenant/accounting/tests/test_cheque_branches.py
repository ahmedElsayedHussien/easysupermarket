"""الشيكات على الفرع (allocation_services.scope_cheques): the one rule on every screen — a received cheque by its
treasury's branch, an issued one by its bank's, a bank without a branch = the all-branches users only. And the
liquidity dashboard: banks and e-wallets by branch, one without a branch shows to everyone."""
import datetime
import os
import tempfile
from decimal import Decimal as D

from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.tenant.accounting.allocation_services import scope_cheques
from apps.tenant.accounting.forms import ChequeCollectForm
from apps.tenant.accounting.models import BankAccount, Cheque, ChequeBook, EWallet
from apps.tenant.core.tests.factories import (
    assertInventoryMatchesLedger, build_world, close_file, login, make_branch, make_treasury, make_user,
)

TODAY = datetime.date.today()


class ChequeBranchCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = w = build_world()
        cls.other = make_branch('فرع تاني')
        cls.box_b = make_treasury(cls.other, 'خزنة الفرع التاني')
        cls.bank_a = BankAccount.objects.create(name='بنك فرعي', branch=w.branch)
        cls.bank_b = BankAccount.objects.create(name='بنك الفرع التاني', branch=cls.other)
        cls.bank_all = BankAccount.objects.create(name='بنك الشركة')
        cls.user = make_user('branch_manager', role='MANAGER', branch=w.branch)
        cls.user.user_permissions.set(Permission.objects.filter(content_type__app_label='accounting'))
        cls.mine_in = cls.received('A-IN', w.treasury)
        cls.mine_out = cls.issued('A-OUT', cls.bank_a)
        cls.theirs_in = cls.received('B-IN', cls.box_b)
        cls.theirs_out = cls.issued('B-OUT', cls.bank_b)
        cls.company_out = cls.issued('ALL-OUT', cls.bank_all)
        cls.mine = {cls.mine_in, cls.mine_out}
        cls.everything = cls.mine | {cls.theirs_in, cls.theirs_out, cls.company_out}

    @classmethod
    def received(cls, number, treasury):
        c = Cheque.objects.create(cheque_type='RECEIVABLE', cheque_number=number, amount=D('100'), received_date=TODAY,
                                  due_date=TODAY, partner=cls.w.customer, treasury=treasury, drawer_bank_name='بنك')
        c.action_receive()
        return c

    @classmethod
    def issued(cls, number, bank):
        c = Cheque.objects.create(cheque_type='PAYABLE', cheque_number=number, amount=D('100'), received_date=TODAY,
                                  due_date=TODAY, partner=cls.w.supplier, bank_account=bank)
        c.action_issue()
        return c

    def tearDown(self):
        assertInventoryMatchesLedger(self)


class ScopeTests(ChequeBranchCase):

    def test_who_sees_which_cheques(self):
        self.assertEqual(set(scope_cheques(Cheque.objects.all(), self.user)), self.mine)
        self.assertEqual(set(scope_cheques(Cheque.objects.all(), self.w.admin)), self.everything)
        self.assertEqual(set(scope_cheques(Cheque.objects.all(), make_user('no_branch', role='ACCOUNTANT'))), set())

    def test_the_list_and_its_totals(self):
        login(self.client, self.user)
        r = self.client.get(reverse('accounting:cheque_list'))
        self.assertEqual(set(r.context['cheques']), self.mine)
        self.assertEqual((r.context['stats']['under_collection_amount'], r.context['stats']['payable_issued_amount']),
                         (D('100'), D('100')))
        login(self.client, self.w.admin)
        self.assertEqual(set(self.client.get(reverse('accounting:cheque_list')).context['cheques']), self.everything)

    def test_the_detail_and_every_action_outside_his_branch_are_404(self):
        login(self.client, self.user)
        actions = ['cheque_collect', 'cheque_bounce', 'cheque_clear_payable', 'cheque_cancel_payable', 'cheque_revert',
                   'cheque_cancel_receivable', 'cheque_represent']
        for c in (self.theirs_in, self.theirs_out, self.company_out):
            self.assertEqual(self.client.get(reverse('accounting:cheque_detail', args=[c.pk])).status_code, 404)
            for name in actions:
                with self.subTest(action=name, cheque=c.cheque_number):
                    r = self.client.post(reverse(f'accounting:{name}', args=[c.pk]), {'reason': 'سبب كافي للتراجع'})
                    self.assertEqual(r.status_code, 404)
            before = c.status
            c.refresh_from_db()
            self.assertEqual(c.status, before)
        for c in self.mine:
            self.assertEqual(self.client.get(reverse('accounting:cheque_detail', args=[c.pk])).status_code, 200)

    def test_the_alerts_and_the_report_follow_the_same_rule(self):
        login(self.client, self.user)
        r = self.client.get(reverse('accounting:accounting_dashboard'))
        self.assertEqual(set(r.context['upcoming_cheques']), self.mine)
        from django.test import RequestFactory
        from apps.tenant.advanced_reports.sources.cheques import Cheques
        request = RequestFactory().get('/')
        request.user = self.user
        self.assertEqual(set(Cheques().base_queryset(request)), self.mine)
        request.user = self.w.admin
        rows = {c.cheque_number: c.owner_branch_id for c in Cheques().base_queryset(request)}
        self.assertEqual(rows, {'A-IN': self.w.branch.pk, 'A-OUT': self.w.branch.pk, 'B-IN': self.other.pk,
                                'B-OUT': self.other.pk, 'ALL-OUT': None})

    def test_the_picture_of_another_branchs_cheque_is_closed(self):
        from django.db import connection
        with tempfile.TemporaryDirectory() as root, override_settings(MEDIA_ROOT=root):
            folder = f'{connection.schema_name}/cheques'
            os.makedirs(os.path.join(root, folder))
            for c in (self.mine_in, self.theirs_in):
                name = f'{folder}/{c.cheque_number}.png'
                with open(os.path.join(root, name), 'wb') as fh:
                    fh.write(b'png')
                Cheque.objects.filter(pk=c.pk).update(attachment=name)
            login(self.client, self.user)
            mine = self.client.get(f'/media/{folder}/A-IN.png')
            self.assertEqual(mine.status_code, 200)
            close_file(mine)
            self.assertEqual(self.client.get(f'/media/{folder}/B-IN.png').status_code, 403)


class CreateTests(ChequeBranchCase):

    def receive(self, treasury):
        return self.client.post(reverse('accounting:cheque_receivable_create'), {
            'partner': self.w.customer.pk, 'cheque_number': 'NEW-IN', 'amount': '10', 'received_date': TODAY,
            'due_date': TODAY, 'drawer_bank_name': 'بنك', 'treasury': treasury})

    def issue(self, bank, book=''):
        return self.client.post(reverse('accounting:cheque_payable_create'), {
            'partner': self.w.supplier.pk, 'cheque_number': 'NEW-OUT', 'amount': '10', 'received_date': TODAY,
            'due_date': TODAY, 'bank_account': bank, 'cheque_book': book})

    def test_a_branch_user_creates_in_his_own_boxes_only(self):
        login(self.client, self.user)
        for value in (self.box_b.pk, ''):                     # another branch's treasury / none (he would lose sight of it)
            self.assertIn('treasury', self.receive(value).context['form'].errors)
        for value in (self.bank_b.pk, self.bank_all.pk, ''):
            self.assertIn('bank_account', self.issue(value).context['form'].errors)
        book = ChequeBook.objects.create(bank_account=self.bank_b, book_number='B1', start_number=1, end_number=9,
                                         current_number=1)
        self.assertIn('cheque_book', self.issue(self.bank_a.pk, book.pk).context['form'].errors)
        self.assertFalse(Cheque.objects.filter(cheque_number__startswith='NEW').exists())
        self.assertEqual(self.receive(self.w.treasury.pk).status_code, 302)
        self.assertEqual(self.issue(self.bank_a.pk).status_code, 302)
        for c in Cheque.objects.filter(cheque_number__startswith='NEW'):
            self.assertEqual(self.client.get(reverse('accounting:cheque_detail', args=[c.pk])).status_code, 200)

    def test_where_he_may_collect(self):
        form = ChequeCollectForm(user=self.user)
        self.assertEqual(set(form.fields['bank_account'].queryset), {self.bank_a, self.bank_all})
        self.assertEqual(set(form.fields['treasury'].queryset), {self.w.treasury})
        login(self.client, self.user)
        self.client.post(reverse('accounting:cheque_collect', args=[self.mine_in.pk]), {
            'destination_type': 'BANK', 'bank_account': self.bank_b.pk, 'clearance_date': TODAY, 'bank_fee': '0'})
        self.mine_in.refresh_from_db()
        self.assertNotEqual(self.mine_in.status, 'COLLECTED')
        self.client.post(reverse('accounting:cheque_collect', args=[self.mine_in.pk]), {
            'destination_type': 'BANK', 'bank_account': self.bank_a.pk, 'clearance_date': TODAY, 'bank_fee': '0'})
        self.mine_in.refresh_from_db()
        self.assertEqual(self.mine_in.status, 'COLLECTED')


class LiquidityTests(ChequeBranchCase):

    def test_banks_and_wallets_by_branch_and_the_shared_ones_for_all(self):
        wallets = {n: EWallet.objects.create(name=n, branch=b) for n, b in
                   (('mine', self.w.branch), ('theirs', self.other), ('shared', None))}

        def seen(user, **header):
            login(self.client, user)
            c = self.client.get(reverse('accounting:liquidity_dashboard'), header).context
            return {r['obj'] for r in c['bank_rows']}, {r['obj'] for r in c['ewallet_rows']}
        self.assertEqual(seen(self.user), ({self.bank_a, self.bank_all}, {wallets['mine'], wallets['shared']}))
        self.assertEqual(seen(self.w.admin, branch='all'),
                         ({self.bank_a, self.bank_b, self.bank_all}, set(wallets.values())))
