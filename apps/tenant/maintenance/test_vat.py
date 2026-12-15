"""ضريبة القيمة المضافة على الخدمات (الصيانة والإيجار): الأسعار من غير ضريبة، الضريبة فوقها على 2130."""
import re
from decimal import Decimal as D

from django.db.models import Sum
from django.test import TestCase

from apps.tenant.accounting.models import TaxType

from apps.tenant.accounting.models import JournalItem, Voucher
from apps.tenant.core.tests.factories import (account, assertInventoryMatchesLedger, build_world, make_invoice,
                                              make_user)
from apps.tenant.maintenance.models import MaintenanceTicket, TicketPart
from apps.tenant.rentals.models import Equipment, Rental


def bal(code):
    agg = JournalItem.objects.filter(account=account(code), entry__status='POSTED').aggregate(d=Sum('debit'), c=Sum('credit'))
    return (agg['d'] or D('0')) - (agg['c'] or D('0'))


class Base(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        make_invoice(cls.w, invoice_type='PURCHASE', lines=[(cls.w.product, 20, 4)], payment_type='CREDIT')

    def fund(self, amount):
        Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D(amount),
                               account=self.w.customer.receivable_account, treasury=self.w.treasury).confirm_voucher()


class MaintenanceVatTests(Base):

    def ticket(self):
        t = MaintenanceTicket.objects.create(branch=self.w.branch, customer=self.w.customer, device_model='موبايل',
                                             issue_description='شاشة', labor_cost=D('100'))
        TicketPart(ticket=t, product=self.w.product, warehouse=self.w.warehouse, quantity=D('2'),
                   selling_price=D('50')).save()
        return MaintenanceTicket.objects.get(pk=t.pk)

    def test_before_delivery_the_ticket_shows_the_vat_on_top(self):
        t = self.ticket()
        self.assertEqual((t.total_revenue, t.vat_due, t.grand_total), (D('200'), D('28.00'), D('228.00')))

    def test_cash_delivery_books_the_vat_to_output_vat(self):
        t = self.ticket()
        box = self.w.treasury.ensure_account()
        before_box, before_vat = box.current_balance, bal('2130')
        t.deliver(self.w.admin, treasury=self.w.treasury)
        t = MaintenanceTicket.objects.get(pk=t.pk)
        self.assertEqual((t.vat_amount, t.paid_amount), (D('28'), D('228')))
        self.assertEqual(t.vat_amount, t.service_invoice.tax_amount)          # the summary of its SRV document
        box.refresh_from_db()
        self.assertEqual(box.current_balance - before_box, D('228'))
        self.assertEqual(bal('2130') - before_vat, D('-28'))                  # a credit on the liability
        self.assertEqual(t.journal_entry.get_totals()[0], t.journal_entry.get_totals()[1])
        # the rate is fixed at delivery: a later change of the tax type does not move it
        TaxType.objects.filter(code='VAT').update(rate=D('5'))
        t = MaintenanceTicket.objects.get(pk=t.pk)
        self.assertEqual((t.vat_due, t.grand_total), (D('28'), D('228')))
        assertInventoryMatchesLedger(self)

    def test_credit_and_split_carry_the_vat_on_the_customer(self):
        t = self.ticket()
        before = bal(self.w.customer.receivable_account.code)
        t.deliver(self.w.admin, payment_method=MaintenanceTicket.PAYMENT_SPLIT, paid_amount='100',
                  treasury=self.w.treasury)
        t = MaintenanceTicket.objects.get(pk=t.pk)
        self.assertEqual((t.paid_amount, t.remaining_amount), (D('100'), D('128')))
        self.assertEqual(bal(self.w.customer.receivable_account.code) - before, D('128'))
        assertInventoryMatchesLedger(self)

    def test_the_credit_limit_counts_the_vat(self):
        from django.core.exceptions import ValidationError
        self.w.customer.__class__.objects.filter(pk=self.w.customer.pk).update(credit_limit=D('210'))
        clerk = make_user(role='CASHIER', branch=self.w.branch)
        with self.assertRaisesMessage(ValidationError, 'حد الائتمان'):          # 200 net fits, 228 does not
            self.ticket().deliver(clerk, payment_method=MaintenanceTicket.PAYMENT_CREDIT)

    def test_revert_takes_the_vat_back(self):
        t = self.ticket()
        before = bal('2130')
        t.deliver(self.w.admin, treasury=self.w.treasury)
        MaintenanceTicket.objects.get(pk=t.pk).revert_delivery(self.w.admin, 'غلط')
        t = MaintenanceTicket.objects.get(pk=t.pk)
        self.assertEqual((t.vat_amount, t.service_invoice_id), (D('0'), None))
        self.assertEqual(bal('2130'), before)
        assertInventoryMatchesLedger(self)

    def test_a_customer_not_taxable_books_no_vat_line(self):
        type(self.w.customer).objects.filter(pk=self.w.customer.pk).update(is_taxable=False)
        self.w.customer.is_taxable = False
        t = self.ticket()
        t.deliver(self.w.admin, treasury=self.w.treasury)
        t = MaintenanceTicket.objects.get(pk=t.pk)
        self.assertEqual(t.vat_amount, D('0'))
        self.assertFalse(t.journal_entry.items.filter(account=account('2130')).exists())
        assertInventoryMatchesLedger(self)


class RentalVatTests(Base):

    def setUp(self):
        self.eq = Equipment.objects.create(name='خلاطة', code=f'EQV-{Equipment.objects.count() + 1}',
                                           daily_rate=D('100'))

    def rent(self, method=Rental.PAYMENT_CASH):
        r = Rental.objects.create(equipment=self.eq, customer=self.w.customer, days_rented=2, payment_method=method,
                                  treasury=self.w.treasury if method == Rental.PAYMENT_CASH else None,
                                  created_by=self.w.admin)
        r.post_rental(user=self.w.admin)
        return Rental.objects.get(pk=r.pk)

    def test_cash_rental_collects_the_rent_and_its_vat(self):
        before = bal('2130')
        r = self.rent()
        self.assertEqual((r.vat_amount, r.service_invoice.tax_amount), (D('28'), D('28')))
        self.assertEqual(r.accrual_journal_entry.get_totals(), (D('228'), D('228')))
        self.assertEqual(r.payment_journal_entry.get_totals(), (D('228'), D('228')))
        self.assertEqual(bal('2130') - before, D('-28'))

    def test_the_return_refund_and_penalty_carry_the_contract_vat(self):
        from apps.tenant.invoicing.models import POSSession
        from apps.tenant.invoicing.shift_services import shift_cash_summary
        r = self.rent(method=Rental.PAYMENT_CREDIT)
        self.fund('200')
        TaxType.objects.filter(code='VAT').update(rate=D('5'))                # the contract's 14% still applies
        clerk = make_user(role='CASHIER', branch=self.w.branch)
        session = POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=clerk)
        before_vat = bal('2130')
        r.return_equipment(refund_amount='50', penalty_amount='20', refund_method='cash', treasury=self.w.treasury,
                           user=clerk)
        # refund 50 + 7 VAT back, penalty 20 + 2.8 VAT due: 34.20 out of the drawer
        self.assertEqual(bal('2130') - before_vat, D('7') - D('2.8'))
        self.assertEqual(shift_cash_summary(session)['total_rental_settlements'], D('-34.20'))

    def test_the_shift_counts_the_rental_with_its_vat(self):
        from apps.tenant.invoicing.models import POSSession
        from apps.tenant.invoicing.shift_services import shift_cash_summary
        session = POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.admin)
        self.rent()
        self.assertEqual(shift_cash_summary(session)['total_cash_rentals'], D('228'))



class TicketPageTaxRowsTests(Base):
    """The ticket's page shows its taxes one row per tax, from its service document (SRV) — none without one."""

    ticket = MaintenanceVatTests.ticket

    def page(self, t):
        from django.urls import reverse
        from apps.tenant.core.tests.factories import login
        login(self.client, self.w.admin)
        return self.client.get(reverse('maintenance:ticket_detail', args=[t.pk])).content.decode()

    def test_a_taxable_customer_shows_the_vat_row_of_its_service_document(self):
        t = self.ticket()
        t.deliver(self.w.admin, treasury=self.w.treasury)
        t = MaintenanceTicket.objects.get(pk=t.pk)
        vat = t.service_invoice.tax_rows[0]
        self.assertEqual((vat['name'], vat['amount']), (TaxType.objects.get(code='VAT').name, D('28.00')))
        self.assertRegex(self.page(t), re.escape(f"+ {vat['name']} (14%): ") + r'28[.,]00')
        assertInventoryMatchesLedger(self)

    def test_a_customer_not_taxable_shows_no_tax_row(self):
        type(self.w.customer).objects.filter(pk=self.w.customer.pk).update(is_taxable=False)
        self.w.customer.is_taxable = False
        t = self.ticket()
        t.deliver(self.w.admin, treasury=self.w.treasury)
        t = MaintenanceTicket.objects.get(pk=t.pk)
        html = self.page(t)
        self.assertEqual((t.service_invoice.tax_amount, t.service_invoice.tax_rows), (D('0'), []))
        self.assertNotIn(TaxType.objects.get(code='VAT').name, html)
        self.assertNotIn('الضرايب (تقديري', html)
        assertInventoryMatchesLedger(self)


class TwoAddedTaxesTests(Base):
    """Two «تُضاف» taxes (14% and 5%) on two accounts: the contract, its refund and penalty, and a ticket each book
    every tax on its own account — from their service documents' tax lines."""

    def setUp(self):
        from apps.tenant.accounting.models import Account
        vat_out = Account.objects.get(code='2130')
        Account.objects.create(code='2138', name='ضريبة الجدول - مبيعات', account_type=vat_out.account_type,
                               parent=vat_out.parent)
        vat_in = Account.objects.get(code='1190')
        Account.objects.create(code='1198', name='ضريبة الجدول - مشتريات', account_type=vat_in.account_type,
                               parent=vat_in.parent)
        TaxType.objects.create(name='ضريبة جدول 5%', kind=TaxType.ADD, rate=D('5'), sales_account_code='2138',
                               purchase_account_code='1198', eta_type='T1', eta_subtype='V001', sequence=5)
        self.eq = Equipment.objects.create(name='خلاطة', code=f'EQ2-{Equipment.objects.count() + 1}',
                                           daily_rate=D('100'))

    def net(self, entry, code):
        agg = entry.items.filter(account=account(code)).aggregate(d=Sum('debit'), c=Sum('credit'))
        return (agg['d'] or D('0')) - (agg['c'] or D('0'))

    def test_the_rental_its_refund_and_penalty_book_each_tax_on_its_account(self):
        r = Rental.objects.create(equipment=self.eq, customer=self.w.customer, days_rented=2,
                                  payment_method=Rental.PAYMENT_CREDIT, created_by=self.w.admin)
        r.post_rental(user=self.w.admin)
        r = Rental.objects.get(pk=r.pk)                                    # rent 200: 28 + 10
        self.assertEqual(r.vat_amount, D('38'))
        e = r.accrual_journal_entry
        self.assertEqual((self.net(e, '2130'), self.net(e, '2138')), (D('-28'), D('-10')))
        self.assertEqual(sorted(t['amount'] for t in r.service_invoice.tax_rows), [D('10'), D('28')])
        self.fund('300')
        r.return_equipment(refund_amount=D('50'), penalty_amount=D('20'), refund_method='account_balance',
                           user=self.w.admin)
        r = Rental.objects.get(pk=r.pk)
        e = r.refund_journal_entry                                         # refund 50: 7 + 2.50 back
        self.assertEqual((self.net(e, '2130'), self.net(e, '2138')), (D('7'), D('2.50')))
        e = r.penalty_journal_entry                                        # penalty 20: 2.80 + 1
        self.assertEqual((self.net(e, '2130'), self.net(e, '2138')), (D('-2.80'), D('-1')))
        self.assertEqual((r.refund_invoice.tax_amount, r.penalty_invoice.tax_amount), (D('9.50'), D('3.80')))

    def test_a_ticket_books_each_tax_on_its_account(self):
        t = MaintenanceTicket.objects.create(branch=self.w.branch, customer=self.w.customer, device_model='موبايل',
                                             issue_description='شاشة', labor_cost=D('100'))
        TicketPart(ticket=t, product=self.w.product, warehouse=self.w.warehouse, quantity=D('2'),
                   selling_price=D('50')).save()
        t = MaintenanceTicket.objects.get(pk=t.pk)
        t.deliver(self.w.admin, payment_method=MaintenanceTicket.PAYMENT_CREDIT)
        t = MaintenanceTicket.objects.get(pk=t.pk)                         # 200: 28 + 10
        self.assertEqual((t.vat_amount, t.service_invoice.tax_amount), (D('38'), D('38')))
        e = t.journal_entry
        self.assertEqual((self.net(e, '2130'), self.net(e, '2138')), (D('-28'), D('-10')))
        assertInventoryMatchesLedger(self)
