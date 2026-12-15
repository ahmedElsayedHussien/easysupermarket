"""قوايم الأسعار: القايمة العامة (أي عميل، والعميل النقدي، وفروع محددة)، أقل كمية بوحدة السطر، والأولوية بين القوايم —
ونفس السعر من المحرك ونقطة البيع (السيرفر وpos.js) والمكتب والمندوب."""
import datetime
import json
import shutil
import subprocess
from decimal import Decimal as D
from pathlib import Path

from django.conf import settings
from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_branch,
                                              make_invoice, make_partner, make_product, make_user, make_warehouse)
from apps.tenant.inventory.models import ProductUoM, UnitOfMeasure, Warehouse
from apps.tenant.pricing.models import CustomerSector, PriceList, PriceListItem
from apps.tenant.pricing.services import PricingEngineService, overlapping_lists

TODAY = datetime.date.today()
DAY = datetime.timedelta(days=1)

# pos.js itself (no page: the DOM is stubbed), its applyTierPrice on one cart line at each quantity in turn
POS_JS = """
const fs = require('fs'), vm = require('vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const ctx = {window: {}, document: {readyState: 'loading', addEventListener() {}}, console, localStorage: {}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(input.file, 'utf8') + ';window.POS = POS;', ctx);
const POS = ctx.window.POS;
POS.currentCustomerTiers = input.tiers;
const item = input.item;
console.log(JSON.stringify(input.quantities.map(q => { item.quantity = q; POS.applyTierPrice(item); return item.price; })));
"""


class Base(TestCase):

    @classmethod
    def setUpTestData(cls):
        from apps.tenant.invoicing.models import SalesRep
        w = cls.w = build_world()
        cls.p = make_product(w.category, 'شاي', sale_price=D('10'))
        cls.carton = ProductUoM.objects.create(product=cls.p, conversion_factor=D('6'),
                                               uom=UnitOfMeasure.objects.create(name='كرتونة شاي'))
        make_invoice(w, 'PURCHASE', lines=[(cls.p, 1000, 1)], payment_type='CREDIT')
        cls.c = make_partner('عميل من غير قايمة')
        cls.office = make_user(role='ACCOUNTANT', branch=w.branch, perms=('invoicing.add_office_sale',))
        cls.rep_user = make_user(role='SALES_REP', branch=w.branch)
        cls.rep = SalesRep.objects.create(employee=cls.rep_user.employee_profile,
                                          van_warehouse=Warehouse.objects.create(name='عربية', branch=w.branch))

    def price_list(self, name='قايمة', kind=PriceList.GENERAL, price=None, discount=None, uom=None, min_qty='1',
                   branches=(), **kw):
        plist = PriceList.objects.create(name=name, list_type=kind, **kw)
        plist.branches.set(branches)
        PriceListItem.objects.create(
            price_list=plist, product=self.p, uom=uom, min_quantity=D(min_qty),
            pricing_method=PriceListItem.FIXED if price else PriceListItem.DISCOUNT,
            custom_price=D(price) if price else None, discount_percentage=D(discount) if discount else None)
        return plist

    def engine(self, partner, qty='1', puom=None, branch=None, **kw):
        return PricingEngineService.get_effective_price(self.p, partner=partner, branch=branch or self.w.branch,
                                                        uom=puom, quantity=D(qty), price_per_uom=True, **kw)

    # --- the same line on every screen ---------------------------------------------------------------------------
    def pos_sale(self, partner, qty, puom=None, branch=None, warehouse=None):
        from apps.tenant.invoicing.models import Invoice, POSSession
        if not POSSession.objects.filter(user=self.w.admin, status='OPEN').exists():
            POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.admin)
        login(self.client, self.w.admin)
        r = self.client.post(reverse('invoicing:complete_sale'), content_type='application/json', data=json.dumps({
            'cart': [{'product_id': self.p.pk, 'quantity': qty, 'uom_id': puom.pk if puom else 'base',
                      'discount_percent': 0, 'tax_rate': 0}],
            'payment_type': 'CASH', 'warehouse_id': self.w.warehouse.pk, 'branch_id': self.w.branch.pk,
            'partner_id': partner.pk if partner else None})).json()
        self.assertTrue(r['success'], r)
        return Invoice.objects.get(pk=r['invoice_id']).lines.get().unit_price

    def office_sale(self, partner, qty, puom=None):
        from apps.tenant.invoicing.office_sale import save_office_sale
        inv = save_office_sale({'partner_id': partner.pk, 'warehouse_id': self.w.warehouse.pk, 'payment': 'CREDIT',
                                'lines': [{'product_id': self.p.pk, 'qty': qty, 'uom_id': puom.pk if puom else ''}]},
                               self.office)
        return inv.lines.get().unit_price

    def rep_cart(self, partner, qty, puom=None):
        from apps.tenant.invoicing import van_services as van
        cart = van.price_cart(self.rep, self.rep_user, [{'product_id': self.p.pk, 'qty': qty,
                                                         'uom_id': puom.pk if puom else ''}], partner=partner)
        return cart['lines'][0]['price']

    def pos_js(self, partner, quantities, puom=None):
        """The prices pos.js shows for one cart line at each quantity in turn (None without node)."""
        node = shutil.which('node')
        if not node:
            self.skipTest('node مش موجود')
        login(self.client, self.w.admin)
        data = self.client.get(reverse('pricing:api_customer_prices'), {
            'partner_id': partner.pk if partner else '', 'branch_id': self.w.branch.pk}).json()
        item = {'id': self.p.pk, 'price': 10, 'base_price': 10, 'original_base_price': 10,
                'uom_id': puom.pk if puom else 'base',
                'uoms': [{'id': 'base', 'name': 'قطعة', 'factor': 1},
                         {'id': self.carton.pk, 'unit_id': self.carton.uom_id, 'name': 'كرتونة', 'factor': 6}]}
        run = subprocess.run([node, '-e', POS_JS], capture_output=True, timeout=60, input=json.dumps({
            'file': str(Path(settings.BASE_DIR) / 'static/js/pos.js'), 'tiers': data['tiers'], 'item': item,
            'quantities': quantities}).encode('utf-8'))
        self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
        return [D(str(round(x, 4))) for x in json.loads(run.stdout)]

    def assertEverywhere(self, partner, qty, expected, puom=None):
        expected = D(expected)
        self.assertEqual(self.engine(partner, qty, puom)['unit_price'], expected, 'المحرك')
        self.assertEqual(self.pos_sale(partner, qty, puom), expected, 'نقطة البيع')
        self.assertEqual(self.office_sale(partner, qty, puom), expected, 'المكتب')
        self.assertEqual(self.rep_cart(partner, qty, puom), expected, 'المندوب')


class GeneralListTests(Base):

    def test_ramadan_list_is_for_every_customer_without_his_own_price(self):
        self.price_list('رمضان', discount='10')
        own = make_partner('عميل بقايمته')
        self.price_list('خاصة', PriceList.CUSTOMER, price='7', partner=own)
        sector = CustomerSector.objects.create(name='جملة')
        self.price_list('جملة', PriceList.SECTOR, price='8', sector=sector)
        trader = make_partner('تاجر', sector=sector)

        info = self.engine(self.c)
        self.assertEqual((info['tier'], info['tier_display'], info['unit_price']),
                         ('GENERAL', 'قايمة عامة: رمضان', D('9')))
        self.assertEqual(len({self.engine(x)['badge_text'] for x in (self.c, own, trader)}), 3)
        self.assertEverywhere(self.c, '1', '9')
        self.assertEverywhere(own, '1', '7')
        self.assertEverywhere(trader, '1', '8')
        self.assertEqual(self.pos_sale(None, '1'), D('9'))                        # the walk-in at the POS
        assertInventoryMatchesLedger(self)

    def test_the_pos_gets_the_general_prices_without_a_customer(self):
        self.price_list('رمضان', discount='10')
        login(self.client, self.w.admin)
        url = reverse('pricing:api_customer_prices')
        for partner_id in ('', 'null', str(self.c.pk)):
            data = self.client.get(url, {'partner_id': partner_id, 'branch_id': self.w.branch.pk}).json()
            row = data['prices'][str(self.p.pk)]
            self.assertEqual((row['tier'], row['price'], row['original_price']), ('GENERAL', 9.0, 10.0), partner_id)
        self.assertEqual(self.pos_js(None, [1, 3]), [D('9'), D('9')])

    def test_a_list_of_one_branch(self):
        other = make_branch('فرع تاني')
        self.price_list('افتتاح', discount='10', branches=[self.w.branch])
        self.assertEqual(self.engine(self.c)['unit_price'], D('9'))
        self.assertEqual(self.engine(self.c, branch=other)['tier'], 'DEFAULT')
        self.assertEqual(self.engine(self.c, branch=other)['unit_price'], D('10'))
        self.assertTrue(PricingEngineService.get_customer_price_tiers(None, branch=self.w.branch))
        self.assertEqual(PricingEngineService.get_customer_price_tiers(None, branch=other), {})

    def test_a_scan_is_priced_for_the_branch_of_the_warehouse(self):
        self.p.barcode = '6221000000017'
        self.p.save()
        other = make_branch('فرع تاني')
        far = make_warehouse(other, 'مخزن التاني')
        self.price_list('افتتاح', discount='10', branches=[other])
        login(self.client, self.w.admin)
        for warehouse, price in ((self.w.warehouse, '10'), (far, '9')):
            data = self.client.get('/invoicing/api/product/barcode/', {
                'barcode': self.p.barcode, 'warehouse_id': warehouse.pk}).json()
            self.assertEqual(D(data['product']['unit_price']), D(price), warehouse.name)

    def test_the_period(self):
        self.price_list('رمضان', discount='10', start_date=TODAY - 5 * DAY, end_date=TODAY)
        self.assertEqual(self.engine(self.c)['unit_price'], D('9'))
        for day in (TODAY + DAY, TODAY - 6 * DAY):                                # after its end, before its start
            self.assertEqual(self.engine(self.c, as_of_date=day)['tier'], 'DEFAULT')


class QuantityUnitTests(Base):

    def test_a_base_unit_line_counts_base_units(self):
        self.price_list(price='8', min_qty='12')                                  # from 12 pieces
        self.assertEverywhere(self.c, '2', '48', self.carton)                     # 2 × 6 = 12
        self.assertEverywhere(self.c, '1', '60', self.carton)
        self.assertEverywhere(self.c, '11', '10')
        self.assertEverywhere(self.c, '12', '8')
        # the cart follows the quantity both ways
        self.assertEqual(self.pos_js(self.c, [11, 12, 11]), [D('10'), D('8'), D('10')])
        self.assertEqual(self.pos_js(self.c, [1, 2, 1], self.carton), [D('60'), D('48'), D('60')])

    def test_a_carton_line_counts_cartons(self):
        self.price_list(price='50', uom=self.carton.uom, min_qty='5')
        self.assertEverywhere(self.c, '4', '60', self.carton)
        self.assertEverywhere(self.c, '5', '50', self.carton)
        self.assertEqual(self.engine(self.c, '30')['unit_price'], D('10'))        # 30 pieces are not 5 cartons
        self.assertEqual(self.pos_js(self.c, [4, 5], self.carton), [D('60'), D('50')])

    def test_a_line_in_the_base_unit_itself_is_the_same_as_no_unit(self):
        self.price_list(price='8', uom=self.p.uoms.get(is_base=True).uom, min_qty='12')
        self.assertEverywhere(self.c, '12', '8')
        self.assertEverywhere(self.c, '2', '48', self.carton)
        self.assertEqual(self.pos_js(self.c, [12]), [D('8')])


class PriorityTests(Base):

    def own(self, name, price, **kw):
        return self.price_list(name, PriceList.CUSTOMER, price=price, partner=self.c, **kw)

    def test_the_bigger_priority_wins_even_when_older(self):
        old = self.own('قديمة', '7', priority=5, start_date=TODAY - 9 * DAY)
        new = self.own('جديدة', '6', start_date=TODAY)
        self.assertEverywhere(self.c, '1', '7')
        self.assertEqual(self.pos_js(self.c, [1]), [D('7')])
        self.assertEqual(overlapping_lists(new), ([old], old))

    def test_a_tie_goes_to_the_newest_start_then_the_newest_created(self):
        self.own('بدأت النهارده', '7', start_date=TODAY)
        self.own('بدأت امبارح', '6', start_date=TODAY - DAY)
        self.own('من غير تاريخ', '5')
        self.assertEqual(self.engine(self.c)['unit_price'], D('7'))
        self.own('النهارده وأحدث إنشاءً', '4', start_date=TODAY)
        self.assertEqual(self.engine(self.c)['unit_price'], D('4'))
        self.assertEqual(self.pos_js(self.c, [1]), [D('4')])

    def test_the_bigger_quantity_comes_before_the_priority(self):
        self.own('أولوية', '7', priority=5)
        self.own('كمية', '6', min_qty='12')
        self.assertEqual(self.engine(self.c, '12')['unit_price'], D('6'))
        self.assertEqual(self.engine(self.c, '11')['unit_price'], D('7'))
        self.assertEqual(self.pos_js(self.c, [11, 12]), [D('7'), D('6')])


class ScreenTests(Base):

    def setUp(self):
        login(self.client, self.w.admin)

    def test_the_form_saves_the_branches_and_the_priority(self):
        self.assertContains(self.client.get(reverse('pricing:pricelist_create')), 'name="priority"')
        self.client.post(reverse('pricing:pricelist_create'), {
            'name': 'رمضان', 'list_type': 'GENERAL', 'is_active': 'on', 'priority': '3', 'branches': [self.w.branch.pk]})
        plist = PriceList.objects.get(name='رمضان')
        self.assertEqual((plist.priority, list(plist.branches.all())), (3, [self.w.branch]))
        self.assertContains(self.client.get(reverse('pricing:pricelist_list')), 'الأولوية')
        edit = reverse('pricing:pricelist_edit', args=[plist.pk])
        self.assertContains(self.client.get(edit), 'checked> الفرع الرئيسي')
        self.client.post(edit, {'name': 'رمضان', 'list_type': 'GENERAL', 'is_active': 'on', 'priority': '-1'})
        plist.refresh_from_db()
        self.assertEqual((plist.priority, plist.branches.count()), (-1, 0))

    def test_the_list_page_warns_of_overlaps_and_names_the_unit(self):
        a = self.price_list('أ', discount='10', min_qty='12')
        page = reverse('pricing:pricelist_detail', args=[a.pk])
        response = self.client.get(page)
        self.assertNotContains(response, 'متداخلة')
        self.assertContains(response, '12 قطعة')
        b = self.price_list('ب', discount='5', priority=1, uom=self.carton.uom)
        self.assertContains(self.client.get(page), 'فيه 1 قايمة متداخلة — اللي هتكسب: <strong>ب</strong>')
        self.assertContains(self.client.get(reverse('pricing:pricelist_detail', args=[b.pk])), '1 كرتونة شاي')
        # another period, another branch, another customer or stopped: no overlap
        b.start_date = TODAY + 10 * DAY
        b.save()
        a.end_date = TODAY + DAY
        a.save()
        self.assertEqual(overlapping_lists(a)[0], [])
        a.end_date = None
        a.save()
        self.assertEqual(overlapping_lists(a)[0], [b])
        a.branches.set([self.w.branch])
        b.branches.set([make_branch('فرع بعيد')])
        self.assertEqual(overlapping_lists(PriceList.objects.get(pk=a.pk))[0], [])
        b.branches.clear()
        PriceList.objects.filter(pk=b.pk).update(is_active=False)
        self.assertEqual(overlapping_lists(a)[0], [])
