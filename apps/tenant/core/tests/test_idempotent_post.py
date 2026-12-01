"""@idempotent_post: the same form POST (same hidden idempotency_key) runs once — a double click, a refresh or a
resend lands on the first result. Each guarded screen: two identical POSTs -> one operation, one entry."""
import uuid
from decimal import Decimal as D

from django.contrib.messages.storage.fallback import FallbackStorage
from django.http import HttpResponse
from django.shortcuts import redirect
from django.test import RequestFactory, TestCase
from django.urls import reverse

from apps.tenant.core.idempotency import idempotent_post
from apps.tenant.core.models import IdempotencyRecord
from apps.tenant.core.tests.factories import build_world, login, make_treasury


class DecoratorTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def call(self, view, key, user=None):
        req = RequestFactory().post('/x/', {'idempotency_key': str(key)} if key else {})
        req.user = user or self.w.admin
        req.session = {}
        req._messages = FallbackStorage(req)
        return view(req)

    def test_runs_once_per_key_and_returns_to_the_first_result(self):
        calls = []

        @idempotent_post
        def view(request):
            calls.append(1)
            return redirect(f'/done/{len(calls)}/')

        key = uuid.uuid4()
        self.assertEqual(self.call(view, key)['Location'], '/done/1/')
        self.assertEqual(self.call(view, key)['Location'], '/done/1/')               # not run again
        self.assertEqual(len(calls), 1)
        self.assertEqual(IdempotencyRecord.objects.get(key=key).response_url, '/done/1/')
        self.call(view, uuid.uuid4())                                                   # a new key runs
        self.assertEqual(len(calls), 2)

    def test_a_form_shown_again_or_an_error_leaves_the_key_usable(self):
        outcomes = iter([HttpResponse('form errors'), RuntimeError('boom'), redirect('/ok/')])

        @idempotent_post
        def view(request):
            out = next(outcomes)
            if isinstance(out, Exception):
                raise out
            return out

        key = uuid.uuid4()
        self.assertEqual(self.call(view, key).status_code, 200)                        # errors shown: nothing kept
        with self.assertRaises(RuntimeError):
            self.call(view, key)                                                        # rolled back, record too
        self.assertEqual(self.call(view, key)['Location'], '/ok/')                     # the same key finally runs

    def test_no_key_runs_as_before_and_a_key_is_never_another_users(self):
        from apps.tenant.core.tests.factories import make_user
        calls = []

        @idempotent_post
        def view(request):
            calls.append(1)
            return redirect('/r/')

        self.call(view, None)
        self.call(view, None)
        self.assertEqual(len(calls), 2)                                                 # old forms: unchanged
        key = uuid.uuid4()
        self.call(view, key)
        self.call(view, key, user=make_user('someone_else'))
        self.assertEqual(len(calls), 3)                                                 # not run for the other one


class GuardedScreensTests(TestCase):
    """Each screen guarded by @idempotent_post: the very same POST twice -> one operation, one entry."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        login(self.client, self.w.admin)

    def twice(self, url, data):
        data = dict(data, idempotency_key=str(uuid.uuid4()))
        first = self.client.post(url, data)
        second = self.client.post(url, data)
        self.assertIn(first.status_code, (302, 303), getattr(first, 'content', b'')[:300])
        self.assertEqual(second['Location'], first['Location'])
        return first

    def entries(self, **filters):
        from apps.tenant.accounting.models import JournalEntry
        return JournalEntry.objects.filter(status='POSTED', **filters).count()

    def test_custody(self):
        from apps.tenant.accounting.models import Custody
        box = make_treasury(self.w.branch, 'خزينة العهد', opening_balance=D('1000'))
        before = self.entries()
        self.twice(reverse('accounting:custody_list'), {'employee': self.w.cashier.employee_profile.id,
                                                        'amount': '200', 'treasury': box.id, 'purpose': 'مشتريات'})
        self.assertEqual(Custody.objects.count(), 1)
        self.assertEqual(self.entries() - before, 1)

    def test_expense(self):
        from apps.tenant.accounting.models import Expense
        from apps.tenant.core.tests.factories import account
        box = make_treasury(self.w.branch, 'خزينة المصروفات', opening_balance=D('1000'))
        import datetime
        from apps.tenant.accounting.forms import ExpenseItemFormSet
        pfx = ExpenseItemFormSet().prefix
        self.twice(reverse('accounting:expense_create'), {
            'date': datetime.date.today().isoformat(), 'branch': self.w.branch.id,
            'expense_account': account('5210').id, 'payment_account': box.account.id, 'amount': '50',
            'vat_percent': '0', 'withholding_tax_percent': '0', 'description': 'نظافة',
            f'{pfx}-TOTAL_FORMS': '1', f'{pfx}-INITIAL_FORMS': '0', f'{pfx}-MIN_NUM_FORMS': '0',
            f'{pfx}-MAX_NUM_FORMS': '1000', f'{pfx}-0-description': 'نظافة', f'{pfx}-0-amount': '50'})
        self.assertEqual(Expense.objects.count(), 1)

    def test_rep_handover(self):
        from apps.tenant.core.tests.factories import make_user
        from apps.tenant.invoicing import van_services as van
        from apps.tenant.invoicing.models import RepCashHandover, SalesRep
        rep_user = make_user('idem_rep', role='SALES_REP', branch=self.w.branch)
        rep = SalesRep.objects.create(employee=rep_user.employee_profile, source_warehouse=self.w.warehouse)
        van.ensure_rep_setup(rep, create_van=True, create_treasury=True)
        rep.refresh_from_db()
        from apps.tenant.accounting.posting import post_entry
        from apps.tenant.core.tests.factories import account
        post_entry(reference='FUND-REP', description='رصيد', lines=[(rep.treasury.ensure_account(), D('100'), D('0')),
                                                                     (account('3100'), D('0'), D('100'))])
        main = make_treasury(self.w.branch, 'الخزينة الرئيسية للتوريد')
        before = self.entries()
        self.twice(reverse('invoicing:handover_list'), {'rep': rep.id, 'destination': f't:{main.id}', 'amount': '60'})
        self.assertEqual(RepCashHandover.objects.count(), 1)
        self.assertEqual(self.entries() - before, 1)

    def test_eservice_center(self):
        from apps.tenant.accounting.models import EServiceTransaction, POSMachine
        machine = POSMachine.objects.create(name='فوري الاختبار', machine_type=POSMachine.FAWRY, branch=self.w.branch)
        box = make_treasury(self.w.branch, 'درج الخدمات', opening_balance=D('1000'))
        self.twice(reverse('accounting:eservice_center'), {
            'transaction_type': EServiceTransaction.CASH_OUT, 'source_type': 'MACHINE', 'pos_machine_id': machine.id,
            'treasury_id': box.id, 'principal_amount': '200', 'commission_revenue': '3'})
        self.assertEqual(EServiceTransaction.objects.count(), 1)

    def test_custody_settlement(self):
        from apps.tenant.accounting import custody_services as svc
        from apps.tenant.core.tests.factories import account
        box = make_treasury(self.w.branch, 'خزينة العهد 2', opening_balance=D('1000'))
        c = svc.create_custody(self.w.cashier.employee_profile, D('100'), box, 'مشتريات', user=self.w.admin)
        before = self.entries()
        expense_acc = list(svc.expense_accounts())[0]
        self.twice(reverse('accounting:custody_detail', args=[c.pk]), {
            'exp_account[]': [expense_acc.id], 'exp_amount[]': ['100'], 'exp_desc[]': ['نظافة'],
            'returned': '0'})
        self.assertEqual(self.entries() - before, 1)

    def test_every_guarded_form_carries_the_key(self):
        from apps.tenant.accounting import custody_services as svc
        box = make_treasury(self.w.branch, 'خزينة 3', opening_balance=D('500'))
        c = svc.create_custody(self.w.cashier.employee_profile, D('50'), box, 'مشتريات', user=self.w.admin)
        from apps.tenant.core.tests.factories import make_user
        from apps.tenant.invoicing import van_services as van
        from apps.tenant.invoicing.models import SalesRep
        rep_user = make_user('idem_rep2', role='SALES_REP', branch=self.w.branch)
        rep = SalesRep.objects.create(employee=rep_user.employee_profile, source_warehouse=self.w.warehouse)
        van.ensure_rep_setup(rep, create_van=True, create_treasury=True)       # the hand-over form needs a rep
        for url in (reverse('accounting:custody_list'), reverse('accounting:custody_detail', args=[c.pk]),
                    reverse('accounting:expense_create'), reverse('invoicing:handover_list'),
                    reverse('accounting:eservice_center')):
            self.assertContains(self.client.get(url), 'name="idempotency_key"', msg_prefix=url)


class PurgeIdempotencyRecordsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def make(self, days_old):
        import datetime
        from django.utils import timezone
        rec = IdempotencyRecord.objects.create(key=uuid.uuid4(), user=self.w.admin, path='/x/', response_url='/r/')
        IdempotencyRecord.objects.filter(pk=rec.pk).update(created_at=timezone.now() - datetime.timedelta(days=days_old))
        return rec

    def test_old_records_go_new_ones_stay(self):
        import io
        from django.core.management import call_command
        old, recent = self.make(45), self.make(2)
        out = io.StringIO()
        call_command('purge_idempotency_records', '--days', '30', stdout=out)
        self.assertIn('1 deleted', out.getvalue())
        self.assertEqual(list(IdempotencyRecord.objects.all()), [recent])

    def test_auto_backup_runs_it(self):
        import io
        from django.core.management import call_command
        from apps.tenant.core.tests.factories import system_settings
        self.make(60)
        system_settings(auto_backup_enabled=False)
        out = io.StringIO()
        call_command('auto_backup', stdout=out, stderr=io.StringIO())
        self.assertEqual(IdempotencyRecord.objects.count(), 0)                # purged even with backups off
        self.assertIn('idempotency records purged: 1', out.getvalue())


class FailedPostLeavesTheKeyUsableTests(TestCase):
    """A redirect is not success by itself: a view that reports an ERROR message and redirects (ValidationError
    -> messages.error -> redirect) leaves no record, so the corrected form with the SAME key runs."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        login(self.client, self.w.admin)

    def fail_then_succeed(self, url, bad, good):
        key = str(uuid.uuid4())
        r = self.client.post(url, dict(bad, idempotency_key=key), follow=True)
        msgs = [(m.level_tag, str(m)) for m in r.context["messages"]]
        self.assertTrue([m for m in msgs if m[0] == "error"], msgs)
        self.assertFalse(IdempotencyRecord.objects.filter(key=key).exists())
        r = self.client.post(url, dict(good, idempotency_key=key))
        self.assertIn(r.status_code, (302, 303))
        self.assertTrue(IdempotencyRecord.objects.filter(key=key).exists())
        again = self.client.post(url, dict(good, idempotency_key=key))      # and it still runs only once
        self.assertEqual(again['Location'], r['Location'])

    def test_decorator_redirect_with_an_error_message_drops_the_record(self):
        from django.contrib import messages
        from django.contrib.messages.storage.fallback import FallbackStorage
        key = uuid.uuid4()

        def view(request):
            messages.error(request, 'رصيد مش مكفي')
            return redirect('/back/')
        req = RequestFactory().post('/x/', {'idempotency_key': str(key)})
        req.user, req.session = self.w.admin, {}
        req._messages = FallbackStorage(req)
        idempotent_post(view)(req)
        self.assertFalse(IdempotencyRecord.objects.filter(key=key).exists())

    def test_rep_handover_over_the_balance_then_a_right_amount(self):
        from apps.tenant.accounting.posting import post_entry
        from apps.tenant.core.tests.factories import account, make_user
        from apps.tenant.invoicing import van_services as van
        from apps.tenant.invoicing.models import RepCashHandover, SalesRep
        rep_user = make_user('idem_rep2', role='SALES_REP', branch=self.w.branch)
        rep = SalesRep.objects.create(employee=rep_user.employee_profile, source_warehouse=self.w.warehouse)
        van.ensure_rep_setup(rep, create_van=True, create_treasury=True)
        rep.refresh_from_db()
        post_entry(reference='FUND-REP2', description='رصيد', lines=[(rep.treasury.ensure_account(), D('100'), D('0')),
                                                                      (account('3100'), D('0'), D('100'))])
        main = make_treasury(self.w.branch, 'الخزينة الرئيسية للتوريد 2')
        form = {'rep': rep.id, 'destination': f't:{main.id}'}
        self.fail_then_succeed(reverse('invoicing:handover_list'), dict(form, amount='500'), dict(form, amount='60'))
        self.assertEqual(list(RepCashHandover.objects.values_list('amount', flat=True)), [D('60')])

    def test_custody_over_the_treasury_balance_then_a_right_amount(self):
        from apps.tenant.accounting.models import Custody
        box = make_treasury(self.w.branch, 'خزينة العهد 3', opening_balance=D('1000'))
        form = {'employee': self.w.cashier.employee_profile.id, 'treasury': box.id, 'purpose': 'مشتريات'}
        self.fail_then_succeed(reverse('accounting:custody_list'), dict(form, amount='5000'), dict(form, amount='200'))
        self.assertEqual(list(Custody.objects.values_list('amount', flat=True)), [D('200')])

    def test_custody_settlement_left_unsettled_then_right(self):
        from apps.tenant.accounting import custody_services as svc
        box = make_treasury(self.w.branch, 'خزينة العهد 4', opening_balance=D('1000'))
        c = svc.create_custody(self.w.cashier.employee_profile, D('100'), box, 'مشتريات', user=self.w.admin)
        acc = list(svc.expense_accounts())[0]
        form = {'exp_account[]': [acc.id], 'exp_desc[]': ['نظافة'], 'returned': '0'}
        self.fail_then_succeed(reverse('accounting:custody_detail', args=[c.pk]),
                               dict(form, **{'exp_amount[]': ['60']}), dict(form, **{'exp_amount[]': ['100']}))
        c.refresh_from_db()
        self.assertNotEqual(c.status, 'OPEN')
