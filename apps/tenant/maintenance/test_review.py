"""مراجعة الصيانة: قطع تحت التنفيذ، الخزنة من غير بديل، إلغاء التسليم، والآجل (حد الائتمان والمتأخر والعميل النقدي)."""
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db.models import Sum
from django.test import TestCase

from apps.tenant.accounting.models import JournalItem
from apps.tenant.core.tests.factories import (account, assertInventoryMatchesLedger, build_world, make_invoice,
                                              make_partner, make_user)
from apps.tenant.maintenance.models import MaintenanceTicket, TicketPart


def bal(code):
    agg = JournalItem.objects.filter(account=account(code), entry__status='POSTED').aggregate(d=Sum('debit'), c=Sum('credit'))
    return (agg['d'] or D('0')) - (agg['c'] or D('0'))


class Base(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        make_invoice(cls.w, invoice_type='PURCHASE', lines=[(cls.w.product, 20, 4)], payment_type='CREDIT')

    def ticket(self, customer=None, labor='100'):
        return MaintenanceTicket.objects.create(branch=self.w.branch, customer=customer or self.w.customer,
                                                device_model='موبايل', issue_description='شاشة', labor_cost=D(labor))

    def part(self, t, qty='2', price='15'):
        p = TicketPart(ticket=t, product=self.w.product, warehouse=self.w.warehouse, quantity=D(qty),
                       selling_price=D(price))
        p.save()
        return p


class WipTests(Base):
    """1) a part on an open ticket: stock and ledger leave together (WIP); removed / cancelled / delivered."""

    def test_open_part_cancel_and_delivery(self):
        p = self.part(self.ticket())
        self.assertIsNotNone(p.wip_entry_id)
        self.assertEqual(bal('1146'), D('8'))                        # 2 × 4
        assertInventoryMatchesLedger(self)                            # the open ticket makes no gap
        t2 = self.ticket()
        self.part(t2)
        t2.cancel(self.w.admin, 'العميل خد الجهاز')
        self.assertEqual(bal('1146'), D('8'))                         # the cancelled ticket's part came back
        assertInventoryMatchesLedger(self)
        before_cogs = bal('5105')
        t = MaintenanceTicket.objects.get(pk=p.ticket_id)
        t.deliver(self.w.admin, treasury=self.w.treasury)
        self.assertEqual(bal('1146'), D('0'))
        self.assertEqual(bal('5105') - before_cogs, D('8'))
        assertInventoryMatchesLedger(self)

    def test_removing_a_part_reverses_its_wip(self):
        p = self.part(self.ticket())
        p.delete()
        self.assertEqual(bal('1146'), D('0'))
        assertInventoryMatchesLedger(self)

    def test_the_command_books_older_open_parts(self):
        p = self.part(self.ticket())
        from apps.tenant.services.journal_service import reverse_journal_entry
        reverse_journal_entry(p.wip_entry, reason='تجهيز اختبار')    # as if added before WIP existed
        TicketPart.objects.filter(pk=p.pk).update(wip_entry=None)
        call_command('book_maintenance_wip')                          # dry run
        self.assertIsNone(TicketPart.objects.get(pk=p.pk).wip_entry_id)
        call_command('book_maintenance_wip', '--apply')
        self.assertIsNotNone(TicketPart.objects.get(pk=p.pk).wip_entry_id)
        from apps.tenant.maintenance.services import wip_report
        self.assertEqual(wip_report()['diff'], D('0'))


class MoneyBoxAndCreditTests(Base):
    """2) no fallback to the customer's account; 4) credit / split checks."""

    def test_cash_without_a_treasury_is_refused(self):
        t = self.ticket()
        with self.assertRaisesMessage(ValidationError, 'حدد الخزنة'):
            t.deliver(self.w.admin, payment_method=MaintenanceTicket.PAYMENT_CASH, treasury=None)
        self.assertEqual(MaintenanceTicket.objects.get(pk=t.pk).status, MaintenanceTicket.STATUS_PENDING)

    def test_split_without_a_box_for_the_paid_part_is_refused(self):
        t = self.ticket()
        with self.assertRaisesMessage(ValidationError, 'للدفعة الفورية'):
            t.deliver(self.w.admin, payment_method=MaintenanceTicket.PAYMENT_SPLIT, paid_amount='40')

    def test_credit_to_the_cash_customer_and_over_the_limit(self):
        from apps.tenant.invoicing.van_services import _cash_customer
        with self.assertRaisesMessage(ValidationError, 'عميل مسجّل'):
            self.ticket(customer=_cash_customer()).deliver(self.w.admin, payment_method=MaintenanceTicket.PAYMENT_CREDIT)
        self.w.customer.__class__.objects.filter(pk=self.w.customer.pk).update(credit_limit=D('50'))
        clerk = make_user(role='CASHIER', branch=self.w.branch)                # no override permission
        with self.assertRaisesMessage(ValidationError, 'حد الائتمان'):
            self.ticket().deliver(clerk, payment_method=MaintenanceTicket.PAYMENT_CREDIT)
        manager = make_user(role='MANAGER', branch=self.w.branch, perms=('invoicing.override_overdue_block',))
        t = self.ticket()
        t.deliver(manager, payment_method=MaintenanceTicket.PAYMENT_CREDIT)
        self.assertEqual(MaintenanceTicket.objects.get(pk=t.pk).status, MaintenanceTicket.STATUS_DELIVERED)


class RevertDeliveryTests(Base):
    """3) «إلغاء التسليم»: the balances back to before the delivery, the ticket ready again with its parts."""

    def test_revert_brings_everything_back(self):
        t = self.ticket()
        self.part(t)
        before = {c: bal(c) for c in ('1146', '5105', '4300')}
        box_before = self.w.treasury.ensure_account().current_balance
        MaintenanceTicket.objects.get(pk=t.pk).deliver(self.w.admin, treasury=self.w.treasury)
        clerk = make_user(role='CASHIER', branch=self.w.branch)
        with self.assertRaisesMessage(ValidationError, 'صلاحية'):
            MaintenanceTicket.objects.get(pk=t.pk).revert_delivery(clerk, 'غلط')
        MaintenanceTicket.objects.get(pk=t.pk).revert_delivery(self.w.admin, 'اتسلّمت بالغلط')
        t = MaintenanceTicket.objects.get(pk=t.pk)
        self.assertEqual((t.status, t.journal_entry_id), (MaintenanceTicket.STATUS_DONE, None))
        self.assertEqual(t.parts.count(), 1)
        self.assertEqual({c: bal(c) for c in ('1146', '5105', '4300')}, before)
        from apps.tenant.accounting.models import Account
        self.assertEqual(Account.objects.get(pk=self.w.treasury.account_id).current_balance, box_before)
        assertInventoryMatchesLedger(self)
        t.deliver(self.w.admin, treasury=self.w.treasury)            # delivered again: fine
        self.assertEqual(MaintenanceTicket.objects.get(pk=t.pk).status, MaintenanceTicket.STATUS_DELIVERED)
