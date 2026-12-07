"""القوايم المالية من مصدر واحد (accounting.statements): قايمة الدخل = ملخص السنة، الميزانية متوازنة قبل الإقفال
وبعده، وتحليل المبيعات / مشتريات الصنف / تقييم المخزون."""
import datetime
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.accounting import statements
from apps.tenant.accounting.fiscal_year import close_year, year_summary
from apps.tenant.accounting.models import JournalEntry, JournalItem
from apps.tenant.core.tests.factories import (account, assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_product)


def post(date, ref, *lines):
    e = JournalEntry.objects.create(date=date, reference=ref, description=ref)
    for acc, debit, credit in lines:
        JournalItem.objects.create(entry=e, account=acc, debit=D(debit), credit=D(credit))
    e.post()
    return e


class StatementsBase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.today = timezone.localdate()
        make_invoice(cls.w, 'PURCHASE', lines=[(cls.w.product, 100, 4)], payment_type='CREDIT')   # stock + 1140

    def setUp(self):
        login(self.client, self.w.admin)

    def sale(self, qty=3, price=10):
        return make_invoice(self.w, lines=[(self.w.product, qty, price, 14)])


class IncomeStatementTests(StatementsBase):

    def test_a_full_year_equals_the_year_summary(self):
        self.sale()
        self.sale(2, 25)
        y = self.today.year
        st = statements.income_statement(datetime.date(y, 1, 1), datetime.date(y, 12, 31))
        self.assertEqual(st['net_income'], year_summary(y)['net_profit'])
        self.assertNotEqual(st['net_income'], 0)
        r = self.client.get(reverse('core:report_income_statement'))      # the default: start of the year → today
        self.assertEqual(r.context['net_income'], year_summary(y)['net_profit'])
        self.assertEqual(r.context['date_from'], datetime.date(y, 1, 1))

    def test_after_closing_the_year_its_statement_keeps_the_profit_and_the_balance_sheet_balances(self):
        last = self.today.year - 1
        cash = self.w.treasury.ensure_account()
        post(datetime.date(last, 3, 1), 'OLD-CAP', (cash, '5000', '0'), (account('3100'), '0', '5000'))
        post(datetime.date(last, 4, 1), 'OLD-SALE', (cash, '1000', '0'), (account('4100'), '0', '1000'))
        post(datetime.date(last, 5, 1), 'OLD-EXP', (account('5210'), '300', '0'), (cash, '0', '300'))
        mid = datetime.date(last, 6, 30)
        before = statements.balance_sheet(mid)
        self.assertTrue(before['is_balanced'], before['difference'])
        self.assertEqual(before['net_income'], D('700'))
        close_year(last, user=self.w.admin, accept_inventory_gap=True)
        st = statements.income_statement(datetime.date(last, 1, 1), datetime.date(last, 12, 31))
        self.assertEqual(st['net_income'], D('700'))                   # the closing entry is left out
        self.assertEqual(st['net_income'], year_summary(last)['net_profit'])
        after = statements.balance_sheet(self.today)
        self.assertTrue(after['is_balanced'], after['difference'])
        self.assertEqual(after['open_period_from'], datetime.date(last, 12, 31))
        retained = next(a for a in after['equity_accounts'] if a.code == '3200')
        self.assertEqual(retained.own_balance, D('700'))
        self.assertEqual(after['net_income'], year_summary(self.today.year)['net_profit'])
        self.assertTrue(statements.balance_sheet(mid)['is_balanced'])   # an old date: before its closing entry
        r = self.client.get(reverse('accounting:balance_sheet'), {'as_of': self.today.isoformat()}, follow=True)
        self.assertEqual(r.context['total_assets'], r.context['total_liabilities_and_equity'])

    def test_a_discount_is_netted_once_in_the_statement_and_the_sales_analysis(self):
        from apps.tenant.invoicing.models import InvoiceLine
        from apps.tenant.services.invoice_service import confirm_invoice
        inv = make_invoice(self.w, lines=[(self.w.product, 10, 100, 0)], confirm=False, payment_type='CREDIT')
        line = InvoiceLine.objects.get(invoice=inv)
        line.discount_fixed = D('100')
        line.save()
        inv.recalculate_totals()
        inv.refresh_from_db()
        type(inv).objects.filter(pk=inv.pk).update(paid_credit=inv.total_amount)
        confirm_invoice(inv.id)
        inv.refresh_from_db()
        self.assertEqual((inv.subtotal, inv.discount_amount), (D('900'), D('100')))
        st = statements.income_statement(self.today, self.today)
        self.assertEqual(st['net_sales'], D('900'))
        r = self.client.get(reverse('core:report_sales_analysis'))
        self.assertEqual((r.context['gross_sales'], r.context['sales_discount'], r.context['net_sales']),
                         (D('1000'), D('100'), D('900')))
        self.assertContains(r, 'من الفواتير، للتحليل')

    def test_a_maintenance_ticket_and_a_rental_are_revenue(self):
        from apps.tenant.maintenance.models import MaintenanceTicket, TicketPart
        from apps.tenant.rentals.models import Equipment, Rental
        before = statements.income_statement(self.today, self.today)['net_sales']
        t = MaintenanceTicket.objects.create(branch=self.w.branch, customer=self.w.customer, device_model='موبايل',
                                             issue_description='شاشة', labor_cost=D('100'))
        TicketPart(ticket=t, product=self.w.product, warehouse=self.w.warehouse, quantity=D('2'),
                   selling_price=D('50')).save()
        MaintenanceTicket.objects.get(pk=t.pk).deliver(self.w.admin, treasury=self.w.treasury)
        eq = Equipment.objects.create(name='خلاطة', code='EQ-FS-1', daily_rate=D('100'))
        Rental.objects.create(equipment=eq, customer=self.w.customer, days_rented=2,
                              payment_method=Rental.PAYMENT_CASH, treasury=self.w.treasury,
                              created_by=self.w.admin).post_rental(user=self.w.admin)
        st = statements.income_statement(self.today, self.today)
        self.assertEqual(st['net_sales'] - before, D('200') + D('200'))       # ticket 100 + 2×50, rent 2×100
        codes = {a.code for a in st['sales_accounts']}
        self.assertIn('4140', codes)
        assertInventoryMatchesLedger(self)

    def test_the_accounting_links_are_the_same_screens(self):
        for name, target in (('accounting:income_statement', 'core:report_income_statement'),
                             ('accounting:trial_balance', 'core:report_trial_balance'),
                             ('accounting:balance_sheet', 'core:report_balance_sheet')):
            r = self.client.get(reverse(name), {'x': '1'})
            self.assertRedirects(r, reverse(target) + '?x=1', fetch_redirect_response=False)
        self.sale()
        r = self.client.get(reverse('core:report_income_statement'))
        acc = r.context['sales_accounts'][0]
        self.assertContains(r, f'{reverse("core:report_general_ledger")}?account_id={acc.id}&start_date=')


class PurchasesAndValuationTests(StatementsBase):

    def test_product_purchases_two_invoices_and_one_return(self):
        p = make_product(name='صنف مشتريات', sale_price=D('20'))
        a = make_invoice(self.w, 'PURCHASE', lines=[(p, 10, 5)], payment_type='CREDIT')
        make_invoice(self.w, 'PURCHASE', lines=[(p, 4, 5)], payment_type='CREDIT')
        make_invoice(self.w, 'RETURN_PURCHASE', lines=[(p, 3, 5)], payment_type='CREDIT', parent_invoice=a)
        r = self.client.get(reverse('core:report_product_purchases'), {'search_query': 'صنف مشتريات'})
        row = next(x for x in r.context['products_data'] if x['product__name'] == 'صنف مشتريات')
        self.assertEqual((row['purchased_qty'], row['returned_qty'], row['net_qty']), (D('14'), D('3'), D('11')))
        assertInventoryMatchesLedger(self)

    def test_valuation_shows_a_stopped_product_and_matches_the_batches(self):
        from apps.tenant.accounting.periods import inventory_gap
        p = make_product(name='صنف موقوف', sale_price=D('20'))
        make_invoice(self.w, 'PURCHASE', lines=[(p, 5, 7)], payment_type='CREDIT')
        type(p).objects.filter(pk=p.pk).update(is_active=False)
        r = self.client.get(reverse('core:report_inventory_valuation'), {'branch': 'all'})   # the whole company
        names = [x.name for x in r.context['products']]
        self.assertIn('صنف موقوف', names)
        stock, ledger, gap = inventory_gap()
        self.assertEqual(r.context['grand_totals']['total_value'], stock)
        self.assertEqual(r.context['ledger_check'], {'batches': stock, 'ledger': ledger, 'gap': gap})
        self.assertEqual(gap, 0)
        assertInventoryMatchesLedger(self)
