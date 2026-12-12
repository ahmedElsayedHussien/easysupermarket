"""A stopped system account the system posts to comes back on — with a line in the audit log saying why, and a
notice on the accounting dashboard until someone marks it seen (setup_chart_of_accounts.ensure_system_account)."""
import datetime
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.accounting.models import Account, AccountReactivation, Cheque, ChequeStatus, ChequeType, JournalItem
from apps.tenant.core.models import AuditLog
from apps.tenant.core.tests.factories import assertInventoryMatchesLedger, build_world, login, make_bank_account

TODAY = timezone.localdate()
DAY = datetime.timedelta(days=1)


class BankFeeOnAStoppedAccountTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.bank = make_bank_account()

    def collect_with_a_fee(self):
        c = Cheque.objects.create(cheque_type=ChequeType.RECEIVABLE, cheque_number='7001', amount=D('500'),
                                  received_date=TODAY - 10 * DAY, due_date=TODAY - DAY, partner=self.w.customer,
                                  drawer_bank_name='بنك مصر')
        c.action_receive(user=self.w.admin)
        c = Cheque.objects.get(pk=c.pk)
        c.action_confirm_collection(destination=self.bank, clearance_date=TODAY, bank_fee=D('5'), user=self.w.admin)
        return Cheque.objects.get(pk=c.pk)

    def test_5300_stopped_is_turned_on_with_its_line_in_the_log(self):
        Account.objects.filter(code='5300').update(is_active=False)
        c = self.collect_with_a_fee()
        self.assertEqual(c.status, ChequeStatus.COLLECTED)
        group = Account.objects.get(code='5300')
        self.assertTrue(group.is_active)
        fee = JournalItem.objects.get(entry=c.entry_clearance, debit=D('5'))
        self.assertEqual(fee.account.code, '5305')
        line = AuditLog.objects.get(object_id=str(group.pk), content_type__model='account', changes__has_key='السبب')
        self.assertEqual(line.action, AuditLog.UPDATE)
        self.assertEqual(line.changes['السبب'][1],
                         'اتفعّل تلقائيًا لأن النظام بيرحّل عليه: عمولة بنك / ماكينة دفع')
        # one line, not the generic «is_active» one besides it
        lines = AuditLog.objects.filter(object_id=str(group.pk), content_type__model='account', action=AuditLog.UPDATE)
        self.assertEqual(list(lines.values_list('changes', flat=True)), [line.changes])
        notice = AccountReactivation.objects.get()
        self.assertEqual((notice.account, notice.operation), (group, 'عمولة بنك / ماكينة دفع'))
        assertInventoryMatchesLedger(self)

    def test_the_dashboard_shows_it_until_someone_saw_it(self):
        Account.objects.filter(code='5305').update(is_active=False)
        self.collect_with_a_fee()
        login(self.client, self.w.admin)
        r = self.client.get(reverse('accounting:accounting_dashboard'))
        self.assertContains(r, 'اتفعّلت تلقائيًا')
        self.assertContains(r, 'عمولة بنك / ماكينة دفع')
        self.client.post(reverse('accounting:account_reactivations_seen'))
        notice = AccountReactivation.objects.get()
        self.assertEqual(notice.seen_by, self.w.admin)
        self.assertNotContains(self.client.get(reverse('accounting:accounting_dashboard')), 'اتفعّلت تلقائيًا')
        assertInventoryMatchesLedger(self)

    def test_an_active_account_writes_nothing(self):
        self.collect_with_a_fee()
        self.assertFalse(AccountReactivation.objects.exists())
        self.assertFalse(AuditLog.objects.filter(changes__has_key='السبب').exists())
        assertInventoryMatchesLedger(self)
