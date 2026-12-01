"""التحكم في الآجل على مستوى العميل: automatic due dates, blocking credit for a customer with overdue invoices,
the rep's «مستحق التحصيل» page and the reps' debt aging."""
import datetime
from decimal import Decimal as D

from django.test import TestCase

from apps.tenant.accounting.allocation_services import open_invoices
from apps.tenant.core.tests.factories import assertInventoryMatchesLedger, build_world, make_invoice, make_partner


class DueDateTests(TestCase):
    """Phase 1: a credit sale without a due date gets date + the customer's payment terms."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        make_invoice(cls.w, invoice_type='PURCHASE', lines=[(cls.w.product, 1000, 1)], payment_type='CREDIT')

    def setUp(self):
        self.customer = make_partner('عميل 30 يوم', payment_terms_days=30)

    def sell(self, payment_type='CREDIT', **kw):
        return make_invoice(self.w, lines=[(self.w.product, 1, 100)], payment_type=payment_type,
                            partner=kw.pop('partner', self.customer), date=datetime.date(2026, 12, 1), **kw)

    def test_credit_sale_is_due_after_the_customers_terms(self):
        inv = self.sell()
        self.assertEqual(inv.due_date, datetime.date(2026, 12, 31))
        rows = open_invoices([self.customer], 'SALE', as_of=datetime.date(2026, 12, 15))[self.customer.id]['rows']
        self.assertEqual([(r['invoice'].id, r['days_overdue']) for r in rows], [(inv.id, 0)])
        rows = open_invoices([self.customer], 'SALE', as_of=datetime.date(2027, 1, 5))[self.customer.id]['rows']
        self.assertEqual(rows[0]['days_overdue'], 5)
        assertInventoryMatchesLedger(self)

    def test_a_typed_due_date_is_kept(self):
        self.assertEqual(self.sell(due_date=datetime.date(2026, 12, 10)).due_date, datetime.date(2026, 12, 10))

    def test_no_terms_means_due_on_the_invoice_date(self):
        self.assertEqual(self.sell(partner=make_partner('عميل من غير مدة', payment_terms_days=0)).due_date,
                         datetime.date(2026, 12, 1))

    def test_split_with_a_credit_part_gets_it_and_cash_does_not(self):
        inv = make_invoice(self.w, lines=[(self.w.product, 1, 100)], payment_type='SPLIT', partner=self.customer,
                           date=datetime.date(2026, 12, 1), confirm=False, treasury=self.w.treasury)
        from apps.tenant.invoicing.models import Invoice
        from apps.tenant.services.invoice_service import confirm_invoice
        Invoice.objects.filter(pk=inv.pk).update(paid_cash=D('40'), paid_credit=inv.total_amount - D('40'))
        confirm_invoice(inv.id)
        inv.refresh_from_db()
        self.assertEqual(inv.due_date, datetime.date(2026, 12, 31))
        self.assertIsNone(self.sell(payment_type='CASH').due_date)
        assertInventoryMatchesLedger(self)

    def test_a_cash_sale_turned_into_credit_gets_the_terms(self):
        from apps.tenant.services.invoice_service import update_invoice_payment_method
        inv = self.sell(payment_type='CASH')
        update_invoice_payment_method(inv.id, 'CREDIT', user=self.w.admin)
        inv.refresh_from_db()
        self.assertEqual(inv.due_date, datetime.date(2026, 12, 31))


from django.core.exceptions import ValidationError                                       # noqa: E402

from apps.tenant.core.tests.factories import make_user                                   # noqa: E402


def set_block_days(days):
    from apps.tenant.core.models import SystemSetting
    s = SystemSetting.get_settings()
    s.credit_overdue_block_days = days
    s.save()


class OverdueBlockTests(TestCase):
    """Phase 2: no more credit for a customer with an invoice overdue past the setting; cash always goes."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        make_invoice(cls.w, invoice_type='PURCHASE', lines=[(cls.w.product, 1000, 1)], payment_type='CREDIT')

    def setUp(self):
        set_block_days(15)
        self.customer = make_partner('عميل متأخر', payment_terms_days=30)
        today = datetime.date.today()
        self.late = make_invoice(self.w, lines=[(self.w.product, 5, 100)], payment_type='CREDIT',
                                 partner=self.customer, date=today - datetime.timedelta(days=50))   # 20 days late

    def sell(self, payment_type='CREDIT', cashier=None):
        return make_invoice(self.w, lines=[(self.w.product, 1, 100)], payment_type=payment_type,
                            partner=self.customer, cashier=cashier or self.w.cashier)

    def test_credit_is_refused_and_cash_goes_through(self):
        with self.assertRaisesMessage(ValidationError, 'العميل عنده فواتير متأخرة بـ 20 يوم — حصّل الأول'):
            self.sell()
        try:
            self.sell()
        except ValidationError as e:
            self.assertIn(self.late.invoice_number, e.messages[0])
            self.assertIn('الباقي عليها', e.messages[0])
        self.assertEqual(self.sell(payment_type='CASH').status, 'POSTED')
        assertInventoryMatchesLedger(self)

    def test_once_the_late_invoice_is_paid_credit_goes_through(self):
        from apps.tenant.accounting.models import Voucher
        v = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=self.late.total_amount,
                                   partner=self.customer, account=self.customer.receivable_account,
                                   payment_method=Voucher.CASH, treasury=self.w.treasury, branch=self.w.branch,
                                   date=datetime.date.today(), description='سداد المتأخر')
        v.confirm_voucher()
        self.assertEqual(self.sell().status, 'POSTED')
        assertInventoryMatchesLedger(self)

    def test_off_by_default(self):
        set_block_days(0)
        self.assertEqual(self.sell().status, 'POSTED')

    def test_late_but_within_the_setting_goes_through(self):
        set_block_days(25)
        self.assertEqual(self.sell().status, 'POSTED')

    def test_a_manager_with_the_permission_goes_through_and_it_is_logged(self):
        from apps.tenant.core.models import AuditLog
        manager = make_user('credit_manager', role='MANAGER', branch=self.w.branch,
                            perms=('invoicing.override_overdue_block',))
        inv = self.sell(cashier=manager)
        self.assertEqual(inv.status, 'POSTED')
        log = AuditLog.objects.filter(object_id=str(inv.pk), user=manager).latest('id')
        self.assertIn('تجاوز منع الآجل (عميل متأخر)', log.changes)
        self.assertIn('متأخر 20 يوم', log.changes['تجاوز منع الآجل (عميل متأخر)'][0])
        assertInventoryMatchesLedger(self)

    def test_turning_a_cash_sale_into_credit_is_refused(self):
        from apps.tenant.services.invoice_service import update_invoice_payment_method
        cash = self.sell(payment_type='CASH')
        with self.assertRaisesMessage(ValidationError, 'متأخرة'):
            update_invoice_payment_method(cash.id, 'CREDIT', user=self.w.cashier)
        cash.refresh_from_db()
        self.assertEqual(cash.payment_type, 'CASH')
        assertInventoryMatchesLedger(self)

    def test_the_permission_is_in_the_catalog_for_the_manager(self):
        from apps.tenant.core.permission_catalog import ALL_PERMS, ROLE_DEFAULTS
        self.assertIn('invoicing.override_overdue_block', ALL_PERMS)
        self.assertIn('invoicing.override_overdue_block', ROLE_DEFAULTS['MANAGER'])
        self.assertNotIn('invoicing.override_overdue_block', ROLE_DEFAULTS['CASHIER'])


from apps.tenant.invoicing.tests.test_van_fixes import VanBase                           # noqa: E402


class OverdueBlockFromTheVanTests(VanBase):
    """The rep from his app never goes past the block — not even holding the permission."""

    def test_the_rep_is_refused_even_with_the_permission(self):
        from apps.tenant.core.tests.factories import add_perms
        from apps.tenant.invoicing import van_services as van
        set_block_days(15)
        customer = make_partner('عميل المندوب المتأخر', payment_terms_days=30)
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 10, 1)], payment_type='CREDIT')
        make_invoice(self.w, lines=[(self.w.product, 5, 100)], payment_type='CREDIT', partner=customer,
                     date=datetime.date.today() - datetime.timedelta(days=50))
        self.load(10)
        add_perms(self.rep_user, 'invoicing.override_overdue_block')
        from django.contrib.auth.models import User
        rep_user = User.objects.get(pk=self.rep_user.pk)                         # fresh permission cache
        with self.assertRaisesMessage(ValidationError, 'متأخرة بـ 20 يوم'):
            van.rep_sale(self.rep, rep_user, [{'product_id': self.w.product.id, 'qty': 1}], partner=customer,
                         payment='CREDIT')
        self.assertEqual(van.rep_sale(self.rep, rep_user, [{'product_id': self.w.product.id, 'qty': 1}],
                                      partner=customer, payment='CASH').payment_type, 'CASH')
        assertInventoryMatchesLedger(self)


from django.urls import reverse                                                          # noqa: E402


class DueForCollectionTests(VanBase):
    """Phase 3: «مستحق التحصيل» in the rep app — the figures are those of open_invoices for the rep's invoices."""

    def setUp(self):
        from apps.tenant.core.tests.factories import login
        from apps.tenant.inventory.models import Product
        Product.objects.filter(pk=self.w.product.pk).update(sale_price=D('100'), tax_rate=D('0'))
        self.w.product.refresh_from_db()
        self.load(100, cost=1)
        login(self.client, self.rep_user)

    def sell(self, partner, qty, days_late=None):
        from apps.tenant.invoicing import van_services as van
        from apps.tenant.invoicing.models import Invoice
        inv = van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': qty}],
                           partner=partner, payment='CREDIT')
        if days_late is not None:
            Invoice.objects.filter(pk=inv.pk).update(
                due_date=datetime.date.today() - datetime.timedelta(days=days_late))
        return inv

    def expected(self, partners):
        """Straight from open_invoices: the rows of this rep's invoices."""
        data = open_invoices(partners, 'SALE')
        rows = [r for p in partners for r in data[p.pk]['rows'] if r['invoice'].sales_rep_id == self.rep.pk]
        return (sum((r['outstanding'] for r in rows), D('0')),
                sum((r['outstanding'] for r in rows if r['days_overdue'] > 0), D('0')))

    def test_the_page_figures_are_the_sum_of_open_invoices_rows(self):
        a, b, c = make_partner('عميل أ'), make_partner('عميل ب'), make_partner('عميل ج')
        self.sell(a, 3, days_late=5)
        self.sell(a, 2)                                   # not due yet
        self.sell(b, 4, days_late=40)
        self.sell(c, 1)
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 5, 1)], payment_type='CREDIT')
        make_invoice(self.w, lines=[(self.w.product, 5, 100)], payment_type='CREDIT', partner=a)   # the shop's
        r = self.client.get(reverse('invoicing:rep_app_due'))
        due = r.context['due']
        total, overdue = self.expected([a, b, c])
        self.assertEqual((due['total'], due['overdue']), (total, overdue))
        self.assertEqual((total, overdue), (D('1000'), D('700')))
        self.assertEqual([x['partner'].pk for x in due['rows']], [b.pk, a.pk, c.pk])       # most overdue first
        self.assertEqual([(x['total'], x['overdue'], x['days']) for x in due['rows']],
                         [(D('400'), D('400'), 40), (D('500'), D('300'), 5), (D('100'), D('0'), 0)])
        self.assertContains(r, reverse('invoicing:rep_app_customer', args=[b.pk]))
        home = self.client.get(reverse('invoicing:rep_app_home'))
        self.assertEqual((home.context['due']['total'], home.context['due']['overdue']), (total, overdue))
        self.assertContains(home, 'مستحق التحصيل')
        assertInventoryMatchesLedger(self)

    def test_a_collection_takes_it_off_the_page(self):
        from apps.tenant.invoicing import van_services as van
        a = make_partner('عميل التحصيل')
        self.sell(a, 3, days_late=10)
        van.rep_collect(self.rep, self.rep_user, a, D('300'))
        due = self.client.get(reverse('invoicing:rep_app_due')).context['due']
        self.assertEqual((due['total'], due['rows']), (D('0'), []))
        assertInventoryMatchesLedger(self)

    def test_the_customer_screen_lists_his_open_invoices(self):
        a = make_partner('عميل الشاشة')
        inv = self.sell(a, 3, days_late=7)
        r = self.client.get(reverse('invoicing:rep_app_customer', args=[a.pk]))
        self.assertEqual([(x['invoice'].pk, x['outstanding'], x['days_overdue']) for x in r.context['open_rows']],
                         [(inv.pk, D('300'), 7)])
        self.assertContains(r, 'متأخرة 7 يوم')
        assertInventoryMatchesLedger(self)

    def test_no_n_plus_one(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        url = reverse('invoicing:rep_app_due')
        self.sell(make_partner('عميل واحد'), 1, days_late=3)
        self.client.get(url)                     # warm-up: the first request after login sets up the session
        with CaptureQueriesContext(connection) as one:
            self.client.get(url)
        for i in range(5):
            self.sell(make_partner(f'عميل زيادة {i}'), 1, days_late=i)
        with self.assertNumQueries(len(one)):    # six customers: the same queries as one
            r = self.client.get(url)
        self.assertEqual(len(r.context['due']['rows']), 6)
