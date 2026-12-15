"""فاتورة البيع من المكتب — phase 1: save_office_sale / post_office_sale, and the customer's credit limit shared with
the rep app (credit_control.check_credit_limit)."""
import datetime
import json
import re
import uuid
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.core.tests.factories import (add_perms, assertInventoryMatchesLedger, build_world, login,
                                              make_branch, make_invoice, make_partner, make_user, make_warehouse,
                                              system_settings)
from apps.tenant.invoicing.models import Invoice
from apps.tenant.invoicing.office_sale import office_sale_warehouses, post_office_sale, save_office_sale


class OfficeSaleBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        from apps.tenant.pricing.models import PriceList, PriceListItem
        cls.w = build_world()
        make_invoice(cls.w, invoice_type='PURCHASE', lines=[(cls.w.product, 100, 4), (cls.w.product2, 50, 30)],
                     payment_type='CREDIT')
        # the customer's own price list: product at 8 (the card says 10)
        plist = PriceList.objects.create(name='قايمة السلام', list_type=PriceList.CUSTOMER, partner=cls.w.customer)
        PriceListItem.objects.create(price_list=plist, product=cls.w.product, pricing_method=PriceListItem.FIXED,
                                     custom_price=D('8'))
        cls.user = make_user(role='ACCOUNTANT', branch=cls.w.branch, perms=('invoicing.add_office_sale',))

    def data(self, payment='CREDIT', lines=None, **kw):
        d = {'partner_id': self.w.customer.pk, 'warehouse_id': self.w.warehouse.pk, 'payment': payment,
             'treasury_id': self.w.treasury.pk if payment != 'CREDIT' else None,
             'lines': lines if lines is not None else [{'product_id': self.w.product.pk, 'qty': '5'}]}
        d.update(kw)
        return d

    def save(self, user=None, invoice=None, **kw):
        return save_office_sale(self.data(**kw), user or self.user, invoice=invoice)


class SaveAndPostTests(OfficeSaleBase):

    def test_a_draft_is_priced_from_the_customer_price_list(self):
        inv = self.save()
        self.assertEqual((inv.status, inv.source, inv.invoice_type), (Invoice.DRAFT, Invoice.SOURCE_OFFICE, Invoice.SALE))
        line = inv.lines.get()
        self.assertEqual((line.unit_price, line.quantity, line.add_rate), (D('8'), D('5'), D('14')))
        self.assertEqual((inv.subtotal, inv.tax_amount, inv.total_amount), (D('40'), D('5.60'), D('45.60')))
        self.assertEqual((inv.payment_type, inv.paid_credit, inv.paid_cash), ('CREDIT', D('45.60'), D('0')))
        self.assertEqual(inv.date, timezone.localdate())

    def test_credit_posts_with_its_due_date_from_the_payment_terms(self):
        inv = post_office_sale(self.save(), self.user)
        self.assertEqual(inv.status, Invoice.POSTED)
        self.assertEqual(inv.due_date, inv.date + datetime.timedelta(days=self.w.customer.payment_terms_days))
        self.assertEqual(self.w.customer.__class__.objects.get(pk=self.w.customer.pk).customer_balance, D('45.60'))
        assertInventoryMatchesLedger(self)

    def test_cash_posts_into_the_treasury(self):
        inv = post_office_sale(self.save(payment='CASH'), self.user)
        self.assertEqual((inv.status, inv.payment_type, inv.treasury_id, inv.paid_cash), (
            Invoice.POSTED, 'CASH', self.w.treasury.pk, D('45.60')))
        self.assertIsNone(inv.due_date)
        assertInventoryMatchesLedger(self)

    def test_split_cash_and_credit_must_make_the_total_exactly(self):
        with self.assertRaisesMessage(ValidationError, 'بالظبط'):
            self.save(payment='SPLIT', paid_cash='20', paid_credit='20')
        inv = post_office_sale(self.save(payment='SPLIT', paid_cash='20'), self.user)
        self.assertEqual((inv.payment_type, inv.paid_cash, inv.paid_credit), ('SPLIT', D('20'), D('25.60')))
        self.assertEqual(self.w.customer.__class__.objects.get(pk=self.w.customer.pk).customer_balance, D('25.60'))
        with self.assertRaisesMessage(ValidationError, 'أكبر من صفر'):
            self.save(payment='SPLIT', paid_cash='45.60')
        assertInventoryMatchesLedger(self)

    def test_cash_needs_a_treasury_of_the_user(self):
        from apps.tenant.core.tests.factories import make_branch, make_treasury
        other = make_treasury(make_branch())
        with self.assertRaisesMessage(ValidationError, 'الخزنة'):
            self.save(payment='CASH', treasury_id=other.pk)

    def test_credit_needs_a_real_customer_cash_may_go_without(self):
        with self.assertRaisesMessage(ValidationError, 'لعميل مسجّل'):
            self.save(partner_id=None)
        inv = self.save(payment='CASH', partner_id=None)
        self.assertEqual(inv.partner.name, 'عميل نقدي')

    def test_editing_a_draft_replaces_its_lines_and_payment(self):
        inv = self.save()
        again = self.save(invoice=inv, payment='CASH',
                          lines=[{'product_id': self.w.product2.pk, 'qty': '2'}], notes='معدّلة')
        self.assertEqual(again.pk, inv.pk)
        self.assertEqual([(l.product_id, l.quantity) for l in again.lines.all()], [(self.w.product2.pk, D('2'))])
        self.assertEqual((again.payment_type, again.total_amount, again.paid_cash, again.notes),
                         ('CASH', D('114.00'), D('114.00'), 'معدّلة'))

    def test_a_posted_invoice_is_never_edited_or_posted_again(self):
        inv = post_office_sale(self.save(), self.user)
        with self.assertRaisesMessage(ValidationError, 'مينفعش تتعدّل'):
            self.save(invoice=inv)
        with self.assertRaisesMessage(ValidationError, 'مش مسودة'):
            post_office_sale(inv, self.user)
        pos = make_invoice(self.w, lines=[(self.w.product, 1, 10)], confirm=False, source=Invoice.SOURCE_POS)
        with self.assertRaisesMessage(ValidationError, 'مش مسودة فاتورة بيع من المكتب'):
            self.save(invoice=pos)
        assertInventoryMatchesLedger(self)

    def test_without_the_permission_nothing_is_saved_or_posted(self):
        inv = self.save()
        nobody = make_user(role='CASHIER', branch=self.w.branch, perms=('invoicing.add_invoice',))
        with self.assertRaisesMessage(ValidationError, 'محتاجة صلاحية'):
            self.save(user=nobody)
        with self.assertRaisesMessage(ValidationError, 'محتاجة صلاحية'):
            post_office_sale(inv, nobody)
        self.assertEqual(Invoice.objects.get(pk=inv.pk).status, Invoice.DRAFT)

    def test_the_same_key_saves_once(self):
        key = str(uuid.uuid4())
        a = self.save(idempotency_key=key)
        b = self.save(idempotency_key=key)
        self.assertEqual(a.pk, b.pk)
        self.assertEqual(Invoice.objects.filter(idempotency_key=key).count(), 1)

    def test_not_enough_stock_is_refused_at_posting(self):
        inv = self.save(lines=[{'product_id': self.w.product.pk, 'qty': '101'}])
        with self.assertRaisesMessage(ValidationError, 'المخزون غير كافٍ'):
            post_office_sale(inv, self.user)
        self.assertEqual(Invoice.objects.get(pk=inv.pk).status, Invoice.DRAFT)
        assertInventoryMatchesLedger(self)

    def test_the_rep_on_the_invoice_counts_against_his_credit_limit(self):
        from apps.tenant.invoicing.models import SalesRep
        rep_user = make_user(role='SALES_REP', branch=self.w.branch)
        rep = SalesRep.objects.create(employee=rep_user.employee_profile, credit_limit=D('10'))
        inv = self.save(sales_rep_id=rep.pk)
        self.assertEqual(inv.sales_rep_id, rep.pk)
        with self.assertRaisesMessage(ValidationError, 'حد'):
            post_office_sale(inv, self.user)
        assertInventoryMatchesLedger(self)


class PriceAndDiscountTests(OfficeSaleBase):

    def test_a_price_within_the_pos_margin_is_still_refused_without_the_permission(self):
        system_settings(allow_pos_price_modification=True, pos_price_margin_percent=D('20'))
        with self.assertRaisesMessage(ValidationError, 'لازم يكون سعر العميل'):
            self.save(lines=[{'product_id': self.w.product.pk, 'qty': '1', 'price': '8.50'}])
        same = self.save(lines=[{'product_id': self.w.product.pk, 'qty': '1', 'price': '8.00'}])
        self.assertEqual(same.lines.get().unit_price, D('8'))

    def test_with_the_permission_any_price_goes(self):
        add_perms(self.user, 'invoicing.change_office_sale_price')
        user = type(self.user).objects.get(pk=self.user.pk)
        inv = self.save(user=user, lines=[{'product_id': self.w.product.pk, 'qty': '2', 'price': '9.25'}])
        self.assertEqual((inv.lines.get().unit_price, inv.subtotal), (D('9.25'), D('18.50')))

    def test_below_the_minimum_sale_price_is_refused(self):
        from apps.tenant.inventory.models import Product
        Product.objects.filter(pk=self.w.product.pk).update(min_sale_price=D('7.90'))
        with self.assertRaisesMessage(ValidationError, 'أدنى سعر بيع'):
            self.save(lines=[{'product_id': self.w.product.pk, 'qty': '1', 'discount_pct': '5'}])

    def test_the_discount_cap_of_the_pos_and_the_quotation(self):
        system_settings(max_pos_discount_percentage=D('10'), discount_reason_above_pct=D('100'))   # the cap alone
        with self.assertRaisesMessage(ValidationError, 'تتجاوز الحد الأقصى'):
            self.save(discount_pct='11')
        with self.assertRaisesMessage(ValidationError, 'يتجاوز الحد الأقصى'):
            self.save(lines=[{'product_id': self.w.product.pk, 'qty': '5', 'discount_pct': '6'}], discount_pct='5')
        inv = self.save(lines=[{'product_id': self.w.product.pk, 'qty': '5', 'discount_pct': '5'}], discount_pct='5')
        line = inv.lines.get()
        # 40 - 5% = 38, - 5% = 36.10: the line keeps its own 5% (for editing), the amount carries both
        self.assertEqual((line.discount_pct, line.discount_amount, line.subtotal), (D('5'), D('3.90'), D('36.10')))
        self.assertEqual((inv.discount_percentage, inv.subtotal), (D('5'), D('36.10')))

    def test_serials_one_line_each_from_the_warehouse(self):
        from apps.tenant.core.tests.factories import make_product
        from apps.tenant.inventory.models import SerialItem
        phone = make_product(self.w.category, 'موبايل', sale_price=D('1000'), product_type='SERIALIZED')
        s1 = SerialItem.objects.create(product=phone, serial_number=f'SN-{uuid.uuid4().hex[:8]}',
                                       warehouse=self.w.warehouse, actual_cost=D('700'))
        s2 = SerialItem.objects.create(product=phone, serial_number=f'SN-{uuid.uuid4().hex[:8]}',
                                       warehouse=self.w.warehouse, actual_cost=D('700'))
        with self.assertRaisesMessage(ValidationError, 'اختار سيريال لكل قطعة'):
            self.save(lines=[{'product_id': phone.pk, 'qty': '2', 'serial_ids': [s1.pk]}])
        inv = self.save(lines=[{'product_id': phone.pk, 'qty': '2', 'serial_ids': [s1.pk, s2.pk]}])
        self.assertEqual(sorted(inv.lines.values_list('serial_item_id', 'quantity')),
                         sorted([(s1.pk, D('1')), (s2.pk, D('1'))]))
        s2.is_sold, s2.warehouse = True, None
        s2.save()
        with self.assertRaisesMessage(ValidationError, 'مش متاح'):
            self.save(invoice=inv, lines=[{'product_id': phone.pk, 'qty': '2', 'serial_ids': [s1.pk, s2.pk]}])


class WarehouseAndPeriodTests(OfficeSaleBase):

    def test_a_damaged_warehouse_is_refused(self):
        damaged = make_warehouse(self.w.branch, is_damaged=True)
        self.assertNotIn(damaged, office_sale_warehouses(self.user))
        with self.assertRaisesMessage(ValidationError, 'مخزن التوالف'):
            self.save(warehouse_id=damaged.pk)

    def test_a_rep_van_is_refused(self):
        from apps.tenant.invoicing.models import SalesRep
        van = make_warehouse(self.w.branch)
        rep_user = make_user(role='SALES_REP', branch=self.w.branch)
        SalesRep.objects.create(employee=rep_user.employee_profile, van_warehouse=van)
        self.assertNotIn(van, office_sale_warehouses(self.user))
        with self.assertRaisesMessage(ValidationError, 'مخزن عربية مندوب'):
            self.save(warehouse_id=van.pk)

    def test_another_branch_warehouse_is_refused(self):
        from apps.tenant.core.tests.factories import make_branch
        far = make_warehouse(make_branch())
        with self.assertRaisesMessage(ValidationError, 'مش من مخازن البيع بتاعتك'):
            self.save(warehouse_id=far.pk)

    def test_a_closed_period_is_refused_at_saving_and_posting(self):
        today = timezone.localdate()
        with self.assertRaisesMessage(ValidationError, 'مقفلة'):
            system_settings(accounting_lock_date=today - datetime.timedelta(days=1))
            self.save(date=(today - datetime.timedelta(days=3)).isoformat())
        inv = self.save()
        system_settings(accounting_lock_date=today)
        with self.assertRaisesMessage(ValidationError, 'مقفلة'):
            post_office_sale(inv, self.user)


class CreditLimitTests(OfficeSaleBase):

    def setUp(self):
        self.w.customer.__class__.objects.filter(pk=self.w.customer.pk).update(credit_limit=D('50'))
        make_invoice(self.w, lines=[(self.w.product, 1, 10)], payment_type='CREDIT')       # balance 10
        self.w.customer.refresh_from_db()

    def test_over_the_limit_is_refused(self):
        inv = self.save()                                  # 45.60 credit + 10 = 55.60 > 50
        with self.assertRaisesMessage(ValidationError, 'حد الائتمان (50.00)'):
            post_office_sale(inv, self.user)
        self.assertEqual(Invoice.objects.get(pk=inv.pk).status, Invoice.DRAFT)
        assertInventoryMatchesLedger(self)

    def test_a_draft_saved_under_the_limit_is_refused_once_another_sale_used_the_room(self):
        draft = self.save(lines=[{'product_id': self.w.product.pk, 'qty': '3'}])     # 27.36 + 10 <= 50
        other = post_office_sale(self.save(lines=[{'product_id': self.w.product.pk, 'qty': '2'}]), self.user)
        self.assertEqual(other.status, Invoice.POSTED)                                # now 10 + 18.24
        with self.assertRaisesMessage(ValidationError, 'حد الائتمان (50.00)'):
            post_office_sale(draft, self.user)                                        # 28.24 + 27.36 > 50
        self.assertEqual(Invoice.objects.get(pk=draft.pk).status, Invoice.DRAFT)
        assertInventoryMatchesLedger(self)

    def test_the_limit_is_on_the_whole_balance_of_every_branch(self):
        from apps.tenant.invoicing.credit_control import check_credit_limit
        from apps.tenant.partners.balances import with_net_balance
        b2 = make_branch('فرع تاني')
        wh2 = make_warehouse(b2, 'مخزن تاني')
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 10, 1)], branch=b2, warehouse=wh2)
        make_invoice(self.w, lines=[(self.w.product, 2, 10)], payment_type='CREDIT', branch=b2, warehouse=wh2)
        customer = self.w.customer.__class__.objects.get(pk=self.w.customer.pk)
        here = with_net_balance(customer.__class__.objects.filter(pk=customer.pk),
                                branch_ids=[self.w.branch.pk]).get().net_ledger
        self.assertEqual((here, customer.customer_balance), (D('10'), D('30')))       # 10 here + 20 there
        check_credit_limit(customer, D('20'))                                          # 30 + 20 = the limit
        with self.assertRaisesMessage(ValidationError, 'رصيده الحالي 30.00'):
            check_credit_limit(customer, D('20.01'))                                   # 10 + 20.01 would have passed
        sale = self.save(lines=[{'product_id': self.w.product.pk, 'qty': '3'}])       # 27.36: 37.36 of this branch
        with self.assertRaisesMessage(ValidationError, 'حد الائتمان (50.00)'):
            post_office_sale(sale, self.user)
        assertInventoryMatchesLedger(self)

    def test_posting_locks_the_customer_row(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as ctx:
            post_office_sale(self.save(lines=[{'product_id': self.w.product.pk, 'qty': '1'}]), self.user)
        locked = [q['sql'] for q in ctx.captured_queries
                  if 'FOR UPDATE' in q['sql'] and '"partners_partner"' in q['sql'].split('FOR UPDATE')[0].split('FROM')[1]]
        self.assertTrue(locked, 'the customer row must be locked while posting')
        assertInventoryMatchesLedger(self)

    def test_cash_or_the_cash_part_never_counts(self):
        self.assertEqual(post_office_sale(self.save(payment='CASH'), self.user).status, Invoice.POSTED)
        self.assertEqual(post_office_sale(self.save(payment='SPLIT', paid_cash='10'), self.user).status,
                         Invoice.POSTED)                   # 35.60 credit + 10 = 45.60 <= 50
        assertInventoryMatchesLedger(self)

    def test_the_override_permission_goes_through_and_is_logged(self):
        from apps.tenant.core.models import AuditLog
        add_perms(self.user, 'invoicing.override_overdue_block')
        user = type(self.user).objects.get(pk=self.user.pk)
        inv = post_office_sale(self.save(user=user), user)
        self.assertEqual(inv.status, Invoice.POSTED)
        log = AuditLog.objects.filter(object_id=str(inv.pk), user=user).latest('id')
        self.assertIn('تجاوز حد ائتمان العميل', log.changes)
        assertInventoryMatchesLedger(self)

    def test_the_rep_app_uses_the_same_rule_without_override(self):
        from apps.tenant.invoicing.credit_control import check_credit_limit
        manager = make_user(role='MANAGER', branch=self.w.branch, perms=('invoicing.override_overdue_block',))
        with self.assertRaisesMessage(ValidationError, 'حد الائتمان (50.00)'):
            check_credit_limit(self.w.customer, D('41'))                  # no user: the van never overrides
        check_credit_limit(self.w.customer, D('40'))                       # exactly the limit is fine
        inv = make_invoice(self.w, lines=[(self.w.product, 1, 10)], confirm=False)
        check_credit_limit(self.w.customer, D('41'), user=manager, invoice=inv)

    def pos_credit_sale(self, user, qty=6):
        from apps.tenant.invoicing.models import POSSession
        POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=user)
        login(self.client, user)
        return self.client.post(reverse('invoicing:complete_sale'), content_type='application/json', data=json.dumps({
            'idempotency_key': str(uuid.uuid4()), 'cart': [{'product_id': self.w.product.id, 'quantity': qty}],
            'payment_type': 'CREDIT', 'warehouse_id': self.w.warehouse.id, 'branch_id': self.w.branch.id,
            'invoice_type': 'SALE', 'discount_percentage': 0, 'partner_id': self.w.customer.pk})).json()

    def test_the_pos_is_refused_over_the_customer_credit_limit(self):
        cashier = make_user(role='CASHIER', branch=self.w.branch, perms=('invoicing.add_invoice',))
        before = Invoice.objects.count()
        r = self.pos_credit_sale(cashier)
        self.assertFalse(r['success'])
        self.assertIn('هيعدّي حد الائتمان', r['error'])
        self.assertEqual(Invoice.objects.count(), before)
        assertInventoryMatchesLedger(self)

    def test_the_pos_passes_the_limit_with_the_permission_and_it_is_logged(self):
        from apps.tenant.core.models import AuditLog
        cashier = make_user(role='CASHIER', branch=self.w.branch, perms=('invoicing.add_invoice', 'invoicing.override_overdue_block',))
        r = self.pos_credit_sale(cashier)
        pos = Invoice.objects.get(pk=r['invoice_id'])
        self.assertEqual((pos.source, pos.status, pos.payment_type), (Invoice.SOURCE_POS, Invoice.POSTED, 'CREDIT'))
        logged = [x for x in AuditLog.objects.filter(object_id=str(pos.pk)) if 'تجاوز حد ائتمان العميل' in (x.changes or {})]
        self.assertEqual([x.user for x in logged], [cashier])
        assertInventoryMatchesLedger(self)

    def test_a_payment_change_counts_the_increase_in_credit_only(self):
        from apps.tenant.services.invoice_service import update_invoice_payment_method
        clerk = make_user(role='ACCOUNTANT', branch=self.w.branch)
        partner = self.w.customer.__class__.objects.get(pk=self.w.customer.pk)
        owed = D(str(partner.customer_balance))
        cash = make_invoice(self.w, lines=[(self.w.product, 1, 100)])
        with self.assertRaisesMessage(ValidationError, 'هيعدّي حد الائتمان'):
            update_invoice_payment_method(cash.pk, 'CREDIT', user=clerk)
        type(partner).objects.filter(pk=partner.pk).update(credit_limit=owed + D('100'))
        update_invoice_payment_method(cash.pk, 'CREDIT', user=clerk)           # exactly the limit
        type(partner).objects.filter(pk=partner.pk).update(credit_limit=D('1'))      # lowered under what he owes
        update_invoice_payment_method(cash.pk, 'SPLIT', user=clerk, paid_cash=D('60'), paid_credit=D('40'),
                                      treasury_id=self.w.treasury.pk)          # less credit: nothing to check
        assertInventoryMatchesLedger(self)


class OfficeSalePermissionTests(TestCase):
    def test_the_permissions_are_in_the_catalog(self):
        from apps.tenant.core.permission_catalog import ALL_PERMS, ROLE_DEFAULTS
        for code in ('invoicing.add_office_sale', 'invoicing.change_office_sale_price'):
            self.assertIn(code, ALL_PERMS)
        self.assertIn('invoicing.add_office_sale', ROLE_DEFAULTS['ACCOUNTANT'])
        self.assertIn('invoicing.add_office_sale', ROLE_DEFAULTS['MANAGER'])
        self.assertNotIn('invoicing.add_office_sale', ROLE_DEFAULTS['CASHIER'])
        self.assertIn('invoicing.change_office_sale_price', ROLE_DEFAULTS['MANAGER'])
        self.assertNotIn('invoicing.change_office_sale_price', ROLE_DEFAULTS['ACCOUNTANT'])


class OfficeRepScopeTests(OfficeSaleBase):

    def test_a_rep_of_another_branch_is_refused_and_not_listed(self):
        from apps.tenant.core.tests.factories import make_branch
        from apps.tenant.invoicing.models import SalesRep
        from apps.tenant.invoicing.office_sale import office_sale_reps
        here = SalesRep.objects.create(employee=make_user(role='SALES_REP', branch=self.w.branch).employee_profile)
        far = SalesRep.objects.create(employee=make_user(role='SALES_REP', branch=make_branch()).employee_profile)
        self.assertEqual(list(office_sale_reps(self.user)), [here])
        with self.assertRaisesMessage(ValidationError, 'مش من فروعك'):
            self.save(sales_rep_id=far.pk)
        self.assertEqual(self.save(sales_rep_id=here.pk).sales_rep_id, here.pk)


class OfficeSaleScreenTests(OfficeSaleBase):
    """The screen through the client: create, edit, post, the permissions, a posted invoice, the queries."""

    def setUp(self):
        login(self.client, self.user)
        self.create_url = reverse('invoicing:office_sale_create')

    def submit(self, url, action='draft', **kw):
        return self.client.post(url, {'payload': json.dumps(self.data(**kw)), 'action': action,
                                      'idempotency_key': str(uuid.uuid4())})

    def test_the_page_opens_with_the_sellable_warehouses_and_the_list_links_it(self):
        damaged = make_warehouse(self.w.branch, name='توالف الفرع', is_damaged=True)
        r = self.client.get(self.create_url)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, self.w.warehouse.name)
        self.assertNotContains(r, damaged.name)
        add_perms(self.user, 'invoicing.view_invoice')
        self.assertContains(self.client.get(reverse('invoicing:sales_invoice_list')), self.create_url)

    def test_save_a_draft_then_edit_it_then_post_it(self):
        r = self.submit(self.create_url)
        inv = Invoice.objects.get(source=Invoice.SOURCE_OFFICE, cashier=self.user)
        self.assertRedirects(r, reverse('invoicing:office_sale_edit', args=[inv.pk]), fetch_redirect_response=False)
        self.assertEqual(inv.status, Invoice.DRAFT)
        edit_url = reverse('invoicing:office_sale_edit', args=[inv.pk])
        page = self.client.get(edit_url)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['state']['lines'][0]['product_id'], self.w.product.pk)
        self.submit(edit_url, lines=[{'product_id': self.w.product.pk, 'qty': '7'}])
        self.assertEqual(Invoice.objects.get(pk=inv.pk).lines.get().quantity, D('7'))
        r = self.submit(edit_url, action='post', payment='CASH', lines=[{'product_id': self.w.product.pk, 'qty': '7'}])
        self.assertRedirects(r, reverse('invoicing:invoice_detail', args=[inv.pk]), fetch_redirect_response=False)
        inv.refresh_from_db()
        self.assertEqual((inv.status, inv.payment_type, inv.total_amount), (Invoice.POSTED, 'CASH', D('63.84')))
        assertInventoryMatchesLedger(self)

    def test_an_error_keeps_what_was_typed_and_saves_nothing(self):
        r = self.submit(self.create_url, action='post', lines=[{'product_id': self.w.product.pk, 'qty': '500'}])
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'المخزون غير كافٍ')
        self.assertEqual(r.context['state']['lines'][0]['qty'], '500')      # the page comes back as typed
        self.assertFalse(Invoice.objects.filter(source=Invoice.SOURCE_OFFICE, cashier=self.user).exists())
        assertInventoryMatchesLedger(self)

    def test_a_posted_invoice_is_never_edited_from_the_screen(self):
        inv = post_office_sale(self.save(), self.user)
        url = reverse('invoicing:office_sale_edit', args=[inv.pk])
        self.assertRedirects(self.client.get(url), reverse('invoicing:invoice_detail', args=[inv.pk]),
                             fetch_redirect_response=False)
        r = self.submit(url, lines=[{'product_id': self.w.product.pk, 'qty': '1'}])
        self.assertContains(r, 'مينفعش تتعدّل')
        self.assertEqual(Invoice.objects.get(pk=inv.pk).lines.get().quantity, D('5'))
        assertInventoryMatchesLedger(self)

    def test_the_old_confirm_button_does_not_post_an_office_draft(self):
        add_perms(self.user, 'invoicing.change_invoice')
        inv = self.save()
        r = self.client.post(reverse('invoicing:confirm_invoice', args=[inv.pk]))
        self.assertFalse(r.json()['success'])
        self.assertEqual(Invoice.objects.get(pk=inv.pk).status, Invoice.DRAFT)

    def test_without_the_permission_the_screen_and_its_apis_are_closed(self):
        login(self.client, make_user(role='CASHIER', branch=self.w.branch, perms=('invoicing.view_invoice',)))
        self.assertEqual(self.client.get(self.create_url).status_code, 302)
        self.submit(self.create_url)
        self.assertFalse(Invoice.objects.filter(source=Invoice.SOURCE_OFFICE, invoice_type=Invoice.SALE).exists())
        for name in ('office_sale_customers', 'office_sale_customer', 'office_sale_products', 'office_sale_serials'):
            self.assertEqual(self.client.get(reverse(f'invoicing:{name}')).status_code, 403, name)
        self.assertEqual(self.client.post(reverse('invoicing:office_sale_quote'), '{}',
                                          content_type='application/json').status_code, 403)

    def test_the_quote_gives_the_saved_figures_and_the_stock(self):
        r = self.client.post(reverse('invoicing:office_sale_quote'), json.dumps(self.data(
            lines=[{'product_id': self.w.product.pk, 'qty': '120'}])), content_type='application/json').json()
        self.assertTrue(r['success'], r)
        row = r['quote']['rows'][0]
        self.assertEqual((D(row['price']), D(row['subtotal']), D(row['stock']), row['short']),
                         (D('8'), D('960'), D('100'), True))
        self.assertEqual(D(r['quote']['total']), D('1094.40'))
        bad = self.client.post(reverse('invoicing:office_sale_quote'), json.dumps(self.data(
            lines=[{'product_id': self.w.product.pk, 'qty': '1', 'price': '9'}])),
            content_type='application/json').json()
        self.assertIn('لازم يكون سعر العميل', bad['error'])

    def test_the_customer_panel_and_the_searches(self):
        self.w.customer.__class__.objects.filter(pk=self.w.customer.pk).update(credit_limit=D('100'))
        make_invoice(self.w, lines=[(self.w.product, 1, 10)], payment_type='CREDIT')
        c = self.client.get(reverse('invoicing:office_sale_customer'), {'id': self.w.customer.pk}).json()['customer']
        self.assertEqual((D(c['balance']), D(c['credit_limit']), D(c['available'])), (D('10'), D('100'), D('90')))
        found = self.client.get(reverse('invoicing:office_sale_customers'), {'q': 'السلام'}).json()['results']
        self.assertIn(self.w.customer.name, [x['name'] for x in found])
        found = self.client.get(reverse('invoicing:office_sale_products'), {'q': 'أرز'}).json()['results']
        self.assertEqual(found[0]['id'], self.w.product.pk)

    def test_the_edit_page_queries_do_not_grow_with_the_lines(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from apps.tenant.core.tests.factories import make_product, stock_in

        def count(n):
            products = [make_product(self.w.category) for _ in range(n)]
            for p in products:
                stock_in(p, self.w.warehouse, 10, 1)
            inv = self.save(lines=[{'product_id': p.pk, 'qty': '1'} for p in products])
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.client.get(reverse('invoicing:office_sale_edit', args=[inv.pk])).status_code, 200)
            return [q['sql'] for q in ctx.captured_queries]
        count(1)                                          # warm-up: the first request fills the caches
        one, five = count(1), count(5)
        import collections
        key = lambda q: re.sub(r"\d+|'[^']*'", '#', q)[:160]
        extra = collections.Counter(map(key, five)) - collections.Counter(map(key, one))
        self.assertEqual(len(one), len(five), extra)


class OfficeBonusTests(OfficeSaleBase):
    """Phase 3: the bonus computed by the service itself (quote and save) — the screen sends only what it lowered."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from apps.tenant.pricing import promotions as promos
        from apps.tenant.pricing.models import Promotion
        cls.promo = promos.save_promotion(Promotion(
            name='10 + 1 مكتب', buy_product=cls.w.product, buy_qty=D('10'), free_product=cls.w.product,
            free_qty=D('1'), for_rep_app=False, for_office=True, date_from=datetime.date(2026, 1, 1)), [])

    def qty(self, q, **kw):
        return self.save(lines=[{'product_id': self.w.product.pk, 'qty': str(q)}], **kw)

    def quote(self, q, **kw):
        from apps.tenant.invoicing.office_sale import quote_office_sale
        return quote_office_sale(self.data(lines=[{'product_id': self.w.product.pk, 'qty': str(q)}], **kw), self.user)

    def bonus_lines(self, inv):
        return [(l.promotion_id, l.quantity) for l in inv.lines.filter(is_bonus=True)]

    def test_the_quote_shows_the_bonus_of_the_office_channel(self):
        b = self.quote(20)['bonus']
        self.assertEqual([(x['promotion_id'], x['qty'], x['max'], x['price']) for x in b],
                         [(self.promo.pk, D('2'), D('2'), D('8'))])
        from apps.tenant.pricing.models import Promotion
        Promotion.objects.filter(pk=self.promo.pk).update(for_office=False, for_rep_app=True)
        self.assertEqual(self.quote(20)['bonus'], [])                      # a rep-app promotion: nothing here

    def test_saving_makes_the_bonus_line_and_posting_takes_its_cost(self):
        from apps.tenant.invoicing.tests.test_bonus_lines import balance
        inv = self.qty(10)
        self.assertEqual(self.bonus_lines(inv), [(self.promo.pk, D('1'))])
        bonus = inv.lines.get(is_bonus=True)
        self.assertEqual((bonus.unit_price, bonus.discount_pct, bonus.subtotal), (D('8'), D('100'), D('0')))
        self.assertEqual(inv.total_amount, D('91.20'))                   # the bonus is free
        inv = post_office_sale(inv, self.user)
        self.assertEqual(inv.status, Invoice.POSTED)
        self.assertEqual(balance('5260'), D('4'))
        assertInventoryMatchesLedger(self)

    def test_lowered_or_removed_never_raised(self):
        pid = str(self.promo.pk)
        self.assertEqual(self.bonus_lines(self.qty(20, bonus={pid: '1'})), [(self.promo.pk, D('1'))])
        self.assertEqual(self.bonus_lines(self.qty(20, bonus={pid: '0'})), [])
        with self.assertRaisesMessage(ValidationError, 'مينفعش تزوّد البونص'):
            self.qty(20, bonus={pid: '3'})
        with self.assertRaisesMessage(ValidationError, 'مش مستحقاه'):
            self.qty(5, bonus={pid: '1'})

    def test_the_stock_must_hold_the_sold_goods_and_the_bonus(self):
        q = self.quote(100)
        self.assertEqual((q['bonus'][0]['qty'], q['bonus'][0]['max'], q['bonus'][0]['earned']), (D('0'), D('0'), D('10')))
        self.assertTrue(q['bonus_notes'])
        self.assertEqual(self.bonus_lines(self.qty(99)), [(self.promo.pk, D('1'))])   # 9 earned, 1 left in stock
        with self.assertRaisesMessage(ValidationError, 'مينفعش تزوّد البونص'):
            self.qty(100, bonus={str(self.promo.pk): '1'})

    def test_the_invoice_date_and_the_warehouse_branch_decide(self):
        self.assertEqual(self.bonus_lines(self.qty(10, date='2025-12-31')), [])        # before the promotion
        from apps.tenant.core.tests.factories import make_branch
        self.promo.branches.set([make_branch()])                                      # another branch only
        self.assertEqual(self.bonus_lines(self.qty(10)), [])

    def test_a_promotion_stopped_after_the_quote_refuses_the_save(self):
        from apps.tenant.pricing.promotions import stop_promotion
        seen = {str(self.promo.pk): '1'}
        stop_promotion(self.promo)
        with self.assertRaisesMessage(ValidationError, 'مبقاش شغّال'):
            self.qty(10, bonus_seen=seen)

    def test_editing_the_draft_recomputes_the_bonus(self):
        inv = self.qty(10)
        again = self.save(invoice=inv, lines=[{'product_id': self.w.product.pk, 'qty': '30'}])
        self.assertEqual(self.bonus_lines(again), [(self.promo.pk, D('3'))])
        self.assertEqual(again.lines.filter(is_bonus=False).get().quantity, D('30'))

    def test_a_reopened_draft_lowers_its_bonus_by_itself_when_the_quantity_went_down(self):
        pid = str(self.promo.pk)
        inv = self.qty(20)
        self.assertEqual(self.bonus_lines(inv), [(self.promo.pk, D('2'))])
        q = self.quote(12, bonus_kept={pid: '2'})                       # the screen shows it lowered, with a note
        self.assertEqual(q['bonus'][0]['qty'], D('1'))
        self.assertIn('اتقلل لـ 1', ' '.join(q['bonus_notes']))
        again = self.save(invoice=inv, lines=[{'product_id': self.w.product.pk, 'qty': '12'}],
                          bonus_kept={pid: '2'}, bonus_seen={pid: '2'})  # saved, not refused
        self.assertEqual(self.bonus_lines(again), [(self.promo.pk, D('1'))])
        self.assertEqual(post_office_sale(again, self.user).status, Invoice.POSTED)
        assertInventoryMatchesLedger(self)

    def test_a_reopened_draft_never_raises_its_bonus_by_itself(self):
        pid = str(self.promo.pk)
        inv = self.qty(20, bonus={pid: '1'})
        again = self.save(invoice=inv, lines=[{'product_id': self.w.product.pk, 'qty': '30'}], bonus_kept={pid: '1'})
        self.assertEqual(self.bonus_lines(again), [(self.promo.pk, D('1'))])          # 3 earned, kept 1
        removed = self.save(invoice=inv, lines=[{'product_id': self.w.product.pk, 'qty': '30'}], bonus_kept={})
        self.assertEqual(self.bonus_lines(removed), [])                               # removed stays removed
        asked = self.save(invoice=inv, lines=[{'product_id': self.w.product.pk, 'qty': '30'}],
                          bonus_kept={pid: '1'}, bonus={pid: '3'})                     # «↺ المستحق»
        self.assertEqual(self.bonus_lines(asked), [(self.promo.pk, D('3'))])
        with self.assertRaisesMessage(ValidationError, 'مينفعش تزوّد البونص'):
            self.save(invoice=inv, lines=[{'product_id': self.w.product.pk, 'qty': '30'}],
                      bonus_kept={pid: '1'}, bonus={pid: '4'})

    def test_a_huge_bonus_kept_without_any_draft_gives_exactly_what_is_earned(self):
        pid = str(self.promo.pk)
        q = self.quote(20, bonus_kept={pid: '999'})
        self.assertEqual((q['bonus'][0]['qty'], q['bonus'][0]['max']), (D('2'), D('2')))
        inv = self.qty(20, bonus_kept={pid: '999'})                       # a NEW invoice, no draft before it
        self.assertEqual(self.bonus_lines(inv), [(self.promo.pk, D('2'))])
        self.assertEqual(post_office_sale(inv, self.user).status, Invoice.POSTED)
        assertInventoryMatchesLedger(self)

    def test_a_return_of_an_office_sale_brings_the_bonus_back_end_to_end(self):
        sale = post_office_sale(self.qty(10, payment='CASH'), self.user)
        login(self.client, self.w.admin)
        r = self.client.post(reverse('invoicing:process_invoice_return', args=[sale.id]),
                             content_type='application/json',
                             data=json.dumps({'items': [{'line_id': sale.lines.get(is_bonus=False).id, 'quantity': 5}],
                                              'payment_type': 'CASH', 'treasury_id': self.w.treasury.pk})).json()
        self.assertEqual(r.get('status'), 'success', r)
        ret = Invoice.objects.get(parent_invoice=sale, invoice_type=Invoice.RETURN_SALE)
        self.assertEqual((ret.source, ret.status), (Invoice.SOURCE_OFFICE, Invoice.POSTED))
        self.assertEqual(sorted((l.is_bonus, l.quantity) for l in ret.lines.all()), [(False, D('5')), (True, D('1'))])
        assertInventoryMatchesLedger(self)

    def test_the_screen_saves_the_bonus_and_reopens_the_draft_with_it(self):
        login(self.client, self.user)
        payload = self.data(lines=[{'product_id': self.w.product.pk, 'qty': '20'}],
                            bonus={str(self.promo.pk): '1'}, bonus_seen={str(self.promo.pk): '1'})
        self.client.post(reverse('invoicing:office_sale_create'), {
            'payload': json.dumps(payload), 'action': 'draft', 'idempotency_key': str(uuid.uuid4())})
        inv = Invoice.objects.get(source=Invoice.SOURCE_OFFICE, invoice_type=Invoice.SALE, cashier=self.user)
        self.assertEqual(self.bonus_lines(inv), [(self.promo.pk, D('1'))])
        state = self.client.get(reverse('invoicing:office_sale_edit', args=[inv.pk])).context['state']
        self.assertEqual(state['bonus_saved'], {str(self.promo.pk): '1.0000'})
        self.assertEqual(len(state['lines']), 1)                                      # the bonus is not a typed line


class OfficeQuotationTests(OfficeSaleBase):
    """Phase 4: «فتح كفاتورة بيع» from a quotation, CONVERTED when posted, never converted twice; the source filter."""

    def setUp(self):
        from apps.tenant.invoicing.models import Quotation, QuotationLine
        login(self.client, self.user)
        self.q = Quotation.objects.create(partner=self.w.customer, branch=self.w.branch, warehouse=self.w.warehouse,
                                          discount_percentage=D('5'), status=Quotation.POSTED)
        # quoted at 9.50 (the customer's list says 8): the quoted price goes through without the price permission
        QuotationLine.objects.create(quotation=self.q, product=self.w.product, quantity=D('4'), unit_price=D('9.50'),
                                     discount_pct=D('2'))
        from apps.tenant.invoicing.line_taxes import apply_quotation_taxes
        apply_quotation_taxes(self.q)                    # its lines' taxes, as the quotation screen writes them
        self.open_url = reverse('invoicing:office_sale_create') + f'?quotation={self.q.pk}'

    def opened(self):
        return self.client.get(self.open_url).context['state']

    def submit(self, state, action='draft', url=None, **kw):
        state = {**state, 'payment': 'CREDIT', **kw}
        return self.client.post(url or reverse('invoicing:office_sale_create'), {
            'payload': json.dumps(state), 'action': action, 'idempotency_key': str(uuid.uuid4())})

    def test_opening_fills_the_lines_prices_and_discounts(self):
        s = self.opened()
        self.assertEqual((s['quotation_id'], s['partner_id'], s['warehouse_id'], s['discount_pct']),
                         (self.q.pk, self.w.customer.pk, self.w.warehouse.pk, '5.00'))
        line = s['lines'][0]
        self.assertEqual((line['product_id'], D(line['qty']), D(line['price']), D(line['discount_pct']), line['from_quote']),
                         (self.w.product.pk, D('4'), D('9.50'), D('2'), True))

    def test_the_draft_keeps_the_quoted_prices_and_posting_marks_the_quotation_converted(self):
        from apps.tenant.invoicing.models import Quotation
        self.submit(self.opened())
        inv = Invoice.objects.get(source=Invoice.SOURCE_OFFICE, invoice_type=Invoice.SALE, cashier=self.user)
        line = inv.lines.get()
        self.assertEqual((line.unit_price, line.discount_pct, inv.discount_percentage), (D('9.5'), D('2'), D('5')))
        self.q.refresh_from_db()
        self.assertEqual((self.q.status, self.q.converted_invoice_id), (Quotation.POSTED, inv.pk))  # not yet
        with self.assertRaisesMessage(ValidationError, 'لازم يكون سعر العميل'):
            self.save(lines=[{'product_id': self.w.product.pk, 'qty': '4', 'price': '9.50'}])   # no quotation: refused
        edit_url = reverse('invoicing:office_sale_edit', args=[inv.pk])
        state = self.client.get(edit_url).context['state']
        self.assertEqual((state['quotation_id'], state['lines'][0]['from_quote']), (self.q.pk, True))
        r = self.submit(state, action='post', url=edit_url)
        self.assertRedirects(r, reverse('invoicing:invoice_detail', args=[inv.pk]), fetch_redirect_response=False)
        self.q.refresh_from_db()
        self.assertEqual((self.q.status, self.q.converted_invoice_id), (Quotation.CONVERTED, inv.pk))
        assertInventoryMatchesLedger(self)

    def test_never_converted_twice(self):
        state = self.opened()
        self.submit(state)
        draft = Invoice.objects.get(source=Invoice.SOURCE_OFFICE, invoice_type=Invoice.SALE, cashier=self.user)
        # opened again while its draft is open: back to that draft, never a second one
        self.assertRedirects(self.client.get(self.open_url), reverse('invoicing:office_sale_edit', args=[draft.pk]),
                             fetch_redirect_response=False)
        r = self.submit(state)
        self.assertContains(r, 'متفتح بالفعل')
        # the old «تحويل» refuses a quotation open as an office draft
        add_perms(self.user, 'invoicing.change_quotation')
        self.client.post(reverse('invoicing:quotation_convert', args=[self.q.pk]))
        self.assertEqual(Invoice.objects.filter(invoice_type=Invoice.SALE, status=Invoice.POSTED).count(), 0)
        # posted: opening it again is refused, and the old «تحويل» only shows the invoice
        post_office_sale(draft, self.user)
        self.assertRedirects(self.client.get(self.open_url), reverse('invoicing:invoice_detail', args=[draft.pk]),
                             fetch_redirect_response=False)
        self.client.post(reverse('invoicing:quotation_convert', args=[self.q.pk]))
        self.assertEqual(Invoice.objects.filter(invoice_type=Invoice.SALE, status=Invoice.POSTED).count(), 1)
        assertInventoryMatchesLedger(self)

    def test_a_quotation_converted_the_old_way_cannot_be_opened_or_saved_as_an_office_invoice(self):
        from apps.tenant.services.invoice_service import confirm_invoice
        state = self.opened()
        self.q.convert_to_invoice(user=self.user)                        # posted (the office invoice's path)
        r = self.submit(state)
        self.assertContains(r, 'اتحوّل لفاتورة قبل كده')
        self.assertFalse(Invoice.objects.filter(source=Invoice.SOURCE_OFFICE, invoice_type=Invoice.SALE,
                                                status=Invoice.DRAFT).exists())
        assertInventoryMatchesLedger(self)

    def test_the_sales_list_filters_by_source(self):
        add_perms(self.user, 'invoicing.view_invoice')
        office = post_office_sale(self.save(), self.user)
        pos = make_invoice(self.w, lines=[(self.w.product, 1, 10)], source=Invoice.SOURCE_POS)
        url = reverse('invoicing:sales_invoice_list')
        ids = lambda src: {i.pk for i in self.client.get(url, {'source': src}).context['invoices']}
        self.assertIn(office.pk, ids('OFFICE'))
        self.assertNotIn(pos.pk, ids('OFFICE'))
        self.assertEqual(ids('POS') & {office.pk, pos.pk}, {pos.pk})
        self.assertTrue({office.pk, pos.pk} <= ids(''))
        assertInventoryMatchesLedger(self)


class OfficeQuotationPriceGuardTests(OfficeSaleBase):
    """The quoted prices pass without the permission ONLY from the quotation the server linked, while it holds:
    confirmed, within valid_until on the invoice date, for the same customer."""
    setUp = OfficeQuotationTests.setUp
    opened = OfficeQuotationTests.opened

    def quoted_line(self, **kw):
        return [{'product_id': self.w.product.pk, 'qty': '4', 'price': '9.50', 'discount_pct': '2', **kw}]

    def test_a_draft_not_linked_cannot_borrow_a_quotation_number_from_the_screen(self):
        inv = self.save()                                                  # a plain draft, no quotation
        with self.assertRaisesMessage(ValidationError, 'لازم يكون سعر العميل'):
            self.save(invoice=inv, quotation_id=self.q.pk, lines=self.quoted_line())
        with self.assertRaisesMessage(ValidationError, 'لازم يكون سعر العميل'):
            self.save(invoice=inv, quotation_id=self.q.pk, lines=self.quoted_line(price='9.00'))
        self.assertIsNone(type(self.q).objects.get(pk=self.q.pk).converted_invoice_id)

    def test_an_expired_quotation_gives_the_customer_price_list(self):
        type(self.q).objects.filter(pk=self.q.pk).update(valid_until=timezone.localdate() - datetime.timedelta(days=1))
        s = self.opened()
        self.assertIn('انتهى', s['quotation_note'])
        self.assertEqual((s['lines'][0]['price'], s['lines'][0]['from_quote']), (None, False))
        with self.assertRaisesMessage(ValidationError, 'انتهى'):
            self.save(quotation_id=self.q.pk, lines=self.quoted_line())
        inv = self.save(quotation_id=self.q.pk, lines=self.quoted_line(price=None))
        self.assertEqual(inv.lines.get().unit_price, D('8'))               # the customer's price list
        # still valid on the invoice date (the day it ends): the quoted price goes
        type(self.q).objects.filter(pk=self.q.pk).update(valid_until=timezone.localdate())
        again = self.save(invoice=inv, lines=self.quoted_line())
        self.assertEqual(again.lines.get().unit_price, D('9.5'))

    def test_an_unconfirmed_or_cancelled_quotation_never_gives_its_prices(self):
        from apps.tenant.invoicing.models import Quotation
        type(self.q).objects.filter(pk=self.q.pk).update(status=Quotation.DRAFT)
        with self.assertRaisesMessage(ValidationError, 'مش متأكد'):
            self.save(quotation_id=self.q.pk, lines=self.quoted_line())
        type(self.q).objects.filter(pk=self.q.pk).update(status=Quotation.CANCELLED)
        with self.assertRaisesMessage(ValidationError, 'ملغى'):
            self.save(quotation_id=self.q.pk, lines=self.quoted_line(price=None))

    def test_another_customer_never_gets_the_quoted_price(self):
        other = make_partner('عميل تاني', 'CUSTOMER')
        with self.assertRaisesMessage(ValidationError, 'لعميل تاني'):
            self.save(quotation_id=self.q.pk, partner_id=other.pk, lines=self.quoted_line())
        # a linked draft whose customer is changed: the prices stop, the link stays (CONVERTED when posted)
        inv = self.save(quotation_id=self.q.pk, lines=self.quoted_line())
        with self.assertRaisesMessage(ValidationError, 'لعميل تاني'):
            self.save(invoice=inv, partner_id=other.pk, lines=self.quoted_line())
        inv = self.save(invoice=inv, partner_id=other.pk, lines=self.quoted_line(price=None))
        self.assertEqual(inv.lines.get().unit_price, D('10'))              # the other customer's (card) price
        self.assertIn('لعميل تاني', self.client.get(
            reverse('invoicing:office_sale_edit', args=[inv.pk])).context['state']['quotation_note'])
        post_office_sale(inv, self.user)
        self.assertEqual(type(self.q).objects.get(pk=self.q.pk).status, type(self.q).CONVERTED)
        assertInventoryMatchesLedger(self)


class OfficeQuotationGoneDraftTests(OfficeSaleBase):
    """A quotation whose office draft was deleted or cancelled is free again: opened or converted anew, a new link."""
    setUp = OfficeQuotationTests.setUp
    opened = OfficeQuotationTests.opened
    submit = OfficeQuotationTests.submit

    def draft(self):
        self.submit(self.opened())
        return Invoice.objects.get(source=Invoice.SOURCE_OFFICE, invoice_type=Invoice.SALE, status=Invoice.DRAFT)

    def office_drafts(self):
        return Invoice.objects.filter(source=Invoice.SOURCE_OFFICE, invoice_type=Invoice.SALE, status=Invoice.DRAFT)

    def test_a_deleted_draft_unlinks_the_quotation(self):
        draft = self.draft()
        Invoice.objects.filter(pk=draft.pk).delete()
        self.q.refresh_from_db()
        self.assertIsNone(self.q.converted_invoice_id)                     # SET_NULL
        state = self.opened()                                              # opens again, a new draft
        self.assertEqual(state['quotation_id'], self.q.pk)
        self.submit(state)
        self.q.refresh_from_db()
        self.assertEqual(self.q.converted_invoice_id, self.office_drafts().get().pk)

    def test_a_deleted_draft_lets_the_old_convert_work(self):
        from apps.tenant.services.invoice_service import confirm_invoice
        Invoice.objects.filter(pk=self.draft().pk).delete()
        inv = self.q.convert_to_invoice(user=self.user)                    # posted (the office invoice's path)
        self.q.refresh_from_db()
        self.assertEqual((self.q.status, self.q.converted_invoice_id), (type(self.q).CONVERTED, inv.pk))
        assertInventoryMatchesLedger(self)

    def test_a_cancelled_draft_counts_as_gone_for_the_open_button(self):
        from apps.tenant.core.tests.factories import cancel_invoice
        old = self.draft()
        cancel_invoice(old.pk, user=self.user)
        self.assertEqual(Invoice.objects.get(pk=old.pk).status, Invoice.CANCELLED)
        r = self.client.get(self.open_url)                                 # not sent back to the cancelled draft
        self.assertEqual(r.status_code, 200)
        self.submit(r.context['state'])
        new = self.office_drafts().get()
        self.q.refresh_from_db()
        self.assertEqual(self.q.converted_invoice_id, new.pk)              # a new link
        post_office_sale(new, self.user)
        self.q.refresh_from_db()
        self.assertEqual(self.q.status, type(self.q).CONVERTED)
        assertInventoryMatchesLedger(self)

    def test_a_cancelled_draft_counts_as_gone_for_the_old_convert(self):
        from apps.tenant.services.invoice_service import confirm_invoice
        from apps.tenant.core.tests.factories import cancel_invoice
        old = self.draft()
        cancel_invoice(old.pk, user=self.user)
        inv = self.q.convert_to_invoice(user=self.user)                    # passes, a new link (posted)
        self.q.refresh_from_db()
        self.assertEqual((self.q.status, self.q.converted_invoice_id), (type(self.q).CONVERTED, inv.pk))
        self.assertNotEqual(inv.pk, old.pk)
        assertInventoryMatchesLedger(self)
