"""مراجعة التقارير — المبيعات والمشتريات والمخزون: الكميات بالوحدة الأساسية، كارت الصنف بتاريخ المستند وأسعاره،
مبيعات المستخدمين بالمندوب، وإجمالي مديونية العملاء على كل الفلتر."""
import datetime
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import (account, assertInventoryMatchesLedger, build_world, login, make_invoice,
                                              make_partner, make_product, make_user, make_warehouse)


def with_units(w, invoice_type, lines, **kw):
    """An invoice of [(product, qty, price, ProductUoM|None)] — each line in its own unit — confirmed."""
    from apps.tenant.invoicing.models import InvoiceLine
    from apps.tenant.services.invoice_service import confirm_invoice
    inv = make_invoice(w, invoice_type, lines=[(p, q, price) for p, q, price, _ in lines], confirm=False,
                       payment_type='CREDIT', **kw)
    for line, (_, _, _, uom) in zip(InvoiceLine.objects.filter(invoice=inv).order_by('id'), lines):
        if uom is not None:
            line.uom = uom
            line.save()
    confirm_invoice(inv.id)
    inv.refresh_from_db()
    return inv


class ReportsBase(TestCase):

    @classmethod
    def setUpTestData(cls):
        from apps.tenant.inventory.models import ProductUoM, UnitOfMeasure
        cls.w = build_world()
        cls.p = make_product(name='عصير علبة', sale_price=D('11'))
        carton, _ = UnitOfMeasure.objects.get_or_create(name='كرتونة')
        cls.carton = ProductUoM.objects.create(product=cls.p, uom=carton, conversion_factor=D('12'))
        cls.today = datetime.date.today()

    def setUp(self):
        login(self.client, self.w.admin)


class BaseUnitQuantityTests(ReportsBase):

    def test_a_carton_and_pieces_are_seventeen_in_the_product_reports(self):
        make_invoice(self.w, 'PURCHASE', lines=[(self.p, 30, 8)], payment_type='CREDIT')
        with_units(self.w, 'SALE', [(self.p, 1, 120, self.carton), (self.p, 5, 11, None)])
        q = {'search_query': 'عصير علبة'}
        r = self.client.get(reverse('core:report_sales_product'), q)
        row = next(x for x in r.context['products_data'] if x['product__id'] == self.p.pk)
        self.assertEqual((row['total_qty'], row['unit_name']), (D('17'), 'قطعة'))
        self.assertContains(r, '17 قطعة')
        r = self.client.get(reverse('core:report_item_profitability'), q)
        row = next(x for x in r.context['products_data'] if x['product__id'] == self.p.pk)
        self.assertEqual(row['total_qty'], D('17'))
        r = self.client.get(reverse('core:report_sales_detailed'), q)
        carton_line = next(x for x in r.context['invoice_lines'] if x.uom_id == self.carton.pk)
        self.assertEqual((carton_line.qty_base, carton_line.base_unit_price), (D('12'), D('10')))
        self.assertEqual(r.context['grand_totals']['total_qty'], D('17'))
        assertInventoryMatchesLedger(self)

    def test_price_variation_compares_per_piece(self):
        with_units(self.w, 'PURCHASE', [(self.p, 1, 120, self.carton)])
        with_units(self.w, 'PURCHASE', [(self.p, 1, 11, None)])
        r = self.client.get(reverse('core:report_purchase_price_variation'), {'search_query': 'عصير علبة'})
        row = next(x for x in r.context['variations'] if x['product__name'] == 'عصير علبة')
        self.assertEqual((row['min_price'], row['max_price'], row['last_price']), (D('10'), D('11'), D('11')))
        self.assertEqual(row['variation_percent'], D('10'))
        r = self.client.get(reverse('core:report_product_purchases'), {'search_query': 'عصير علبة'})
        row = r.context['products_data'][0]
        self.assertEqual(row['purchased_qty'], D('13'))
        assertInventoryMatchesLedger(self)


class ItemCardTests(ReportsBase):

    def card(self, **params):
        return self.client.get(reverse('core:report_item_movement'), {'product_id': self.p.pk, **params})

    def test_an_invoice_dated_yesterday_keyed_in_today_is_yesterdays(self):
        yesterday, before = self.today - datetime.timedelta(days=1), self.today - datetime.timedelta(days=2)
        make_invoice(self.w, 'PURCHASE', lines=[(self.p, 20, 8)], payment_type='CREDIT', date=before)
        make_invoice(self.w, lines=[(self.p, 2, 11)], payment_type='CREDIT')                     # today, keyed first
        late = make_invoice(self.w, lines=[(self.p, 3, 11)], payment_type='CREDIT', date=yesterday)   # keyed after
        r = self.card()
        rows = [(m.document_date, m.movement_type, m.quantity, m.running_balance) for m in r.context['movements']]
        self.assertEqual(rows, [(before, 'IN', D('20'), D('20')), (yesterday, 'OUT', D('3'), D('17')),
                                (self.today, 'OUT', D('2'), D('15'))])
        sale = next(m for m in r.context['movements'] if m.reference == late.invoice_number)
        self.assertEqual(sale.selling_price, D('11'))                  # the line's price, not the product's
        self.assertEqual(sale.purchase_price, D('8'))                  # the movement's own cost
        purchase = r.context['movements'][0]
        self.assertEqual((purchase.purchase_price, purchase.selling_price), (D('8'), None))
        r = self.card(date_from=yesterday.isoformat(), date_to=yesterday.isoformat())
        self.assertEqual([m.reference for m in r.context['movements']], [late.invoice_number])
        self.assertEqual((r.context['opening_balance'], r.context['movements'][0].running_balance,
                          r.context['closing_balance']), (D('20'), D('17'), D('17')))
        assertInventoryMatchesLedger(self)

    def test_a_carton_sale_shows_the_price_per_piece_and_a_transfer_has_no_selling_price(self):
        from apps.tenant.inventory.transfer_services import post_transfer
        make_invoice(self.w, 'PURCHASE', lines=[(self.p, 30, 8)], payment_type='CREDIT')
        inv = with_units(self.w, 'SALE', [(self.p, 1, 120, self.carton)])
        other = make_warehouse(self.w.branch, 'مخزن تاني', code='WH-2')
        doc = post_transfer(self.w.warehouse, other, [{'product': self.p, 'uom': None, 'factor': D('1'),
                                                       'qty': D('4'), 'base_qty': D('4')}], user=self.w.admin)
        r = self.card()
        sale = next(m for m in r.context['movements'] if m.reference == inv.invoice_number)
        self.assertEqual((sale.quantity, sale.selling_price), (D('12'), D('10')))
        moved = [m for m in r.context['movements'] if m.reference == doc.number]
        self.assertEqual({m.movement_type for m in moved}, {'TRANSFER_OUT', 'TRANSFER_IN'})
        for m in moved:
            self.assertIsNone(m.selling_price)
            self.assertEqual(m.purchase_price, D('8'))
        self.assertContains(r, '<td style="text-align: center; font-weight: 600; color: var(--neon-gold);">-</td>')
        self.assertEqual(r.context['closing_balance'], D('18'))
        assertInventoryMatchesLedger(self)


class UserSalesAndDebtsTests(ReportsBase):

    def test_a_reps_invoice_is_under_the_rep(self):
        from apps.tenant.invoicing.models import SalesRep
        make_invoice(self.w, 'PURCHASE', lines=[(self.p, 30, 8)], payment_type='CREDIT')
        user = make_user('rep_karim', role='SALES_REP', branch=self.w.branch, first_name='كريم', last_name='المندوب')
        rep = SalesRep.objects.create(employee=user.employee_profile)
        make_invoice(self.w, lines=[(self.p, 2, 11)], payment_type='CREDIT', sales_rep=rep)
        make_invoice(self.w, lines=[(self.p, 1, 11)], payment_type='CREDIT')
        r = self.client.get(reverse('core:report_sales_users'), {'group_by': 'rep'})
        rows = {x['name']: x for x in r.context['users_data']}
        self.assertEqual(set(rows), {'كريم المندوب', 'بدون مندوب'})
        self.assertEqual((rows['كريم المندوب']['sales_count'], rows['كريم المندوب']['total_sales']), (1, D('22')))
        self.assertEqual(rows['بدون مندوب']['total_sales'], D('11'))
        r = self.client.get(reverse('core:report_sales_users'))               # by cashier: both are the admin's
        self.assertEqual([x['total_sales'] for x in r.context['users_data']], [D('33')])
        assertInventoryMatchesLedger(self)

    def test_the_debt_total_covers_every_page(self):
        from apps.tenant.accounting.models import JournalEntry, JournalItem
        from apps.tenant.partners.balances import _accounts
        e = JournalEntry.objects.create(date=self.today, reference='DEBTS-60', description='أرصدة')
        total = D('0')
        for i in range(1, 61):
            c = make_partner(f'عميل مديونية {i:02d}')
            JournalItem.objects.create(entry=e, account_id=_accounts(c)[0], debit=D(i), credit=D('0'))
            total += i
        JournalItem.objects.create(entry=e, account=account('3100'), debit=D('0'), credit=total)
        e.post()
        r = self.client.get(reverse('core:report_customer_debts'), {'search_query': 'عميل مديونية'})
        self.assertEqual(len(r.context['customers']), 50)                     # the first page
        self.assertEqual(r.context['total_debt'], D('1830'))                  # all 60

    def test_the_supplier_debt_total_covers_every_page(self):
        from apps.tenant.accounting.models import JournalEntry, JournalItem
        from apps.tenant.partners.balances import _accounts
        e = JournalEntry.objects.create(date=self.today, reference='SUPP-DEBTS-60', description='أرصدة موردين')
        total = D('0')
        for i in range(1, 61):
            s = make_partner(f'مورد مديونية {i:02d}', 'SUPPLIER')
            JournalItem.objects.create(entry=e, account_id=_accounts(s)[1], debit=D('0'), credit=D(i))
            total += i
        JournalItem.objects.create(entry=e, account=account('3100'), debit=total, credit=D('0'))
        e.post()
        r = self.client.get(reverse('core:report_supplier_debts'), {'search_query': 'مورد مديونية'})
        self.assertEqual(len(r.context['suppliers']), 50)                     # the first page
        self.assertEqual(r.context['total_debts'], D('1830'))                 # all 60
        self.assertContains(r, '1830')
