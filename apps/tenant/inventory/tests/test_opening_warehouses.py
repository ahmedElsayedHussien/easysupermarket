"""The opening balance never lands in a damaged-goods warehouse or a rep's van — even when such a warehouse
sorts first by name; by default it goes to the main warehouse of the user's branch. (A suspect for the item
that «disappeared»: an opening balance put in a van / damaged store is not sellable stock.)"""
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_user,
                                              make_warehouse)
from apps.tenant.invoicing import van_services as van
from apps.tenant.invoicing.models import SalesRep
from apps.tenant.services.opening_stock_service import (default_opening_warehouse, get_product_opening_info,
                                                         opening_warehouses,
                                                         update_or_create_product_opening_stock)


class OpeningWarehousesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        rep_user = make_user('open_rep', role='SALES_REP', branch=cls.w.branch)
        cls.rep = SalesRep.objects.create(employee=rep_user.employee_profile, source_warehouse=cls.w.warehouse)
        van.ensure_rep_setup(cls.rep, create_van=True)
        cls.rep.refresh_from_db()
        # names that sort BEFORE «المخزن الرئيسي»
        cls.rep.van_damaged_warehouse.name = 'الف - توالف عربية'
        cls.rep.van_damaged_warehouse.save()
        cls.rep.van_warehouse.name = 'الأ عربية المندوب'
        cls.rep.van_warehouse.save()
        cls.dmg = make_warehouse(cls.w.branch, 'ا توالف الفرع', is_damaged=True)

    def test_first_by_name_is_a_van_store_but_the_default_is_the_main_warehouse(self):
        from apps.tenant.inventory.models import Warehouse
        self.assertNotEqual(Warehouse.objects.filter(is_active=True).first(), self.w.warehouse)   # the old bug
        self.assertEqual(default_opening_warehouse(), self.w.warehouse)
        allowed = set(opening_warehouses())
        for bad in (self.rep.van_warehouse, self.rep.van_damaged_warehouse, self.dmg):
            self.assertNotIn(bad, allowed)
        self.assertEqual(get_product_opening_info(self.w.product)['warehouse'], self.w.warehouse)

    def test_the_service_refuses_a_van_or_a_damaged_warehouse(self):
        for bad in (self.rep.van_warehouse, self.rep.van_damaged_warehouse, self.dmg):
            with self.assertRaisesMessage(ValidationError, 'مينفعش يتحط فيه رصيد أول المدة'):
                update_or_create_product_opening_stock(self.w.product, bad, D('5'), D('4'), user=self.w.admin)
        update_or_create_product_opening_stock(self.w.product, self.w.warehouse, D('5'), D('4'), user=self.w.admin)
        self.assertEqual(self.w.product.get_stock(self.w.warehouse), D('5'))
        assertInventoryMatchesLedger(self)

    def test_screens_default_to_the_main_warehouse(self):
        login(self.client, self.w.admin)
        data = self.client.get(reverse('inventory:api_product_opening_stock', args=[self.w.product.pk])).json()
        ids = {w['id'] for w in data['warehouses']}
        self.assertNotIn(self.rep.van_warehouse.id, ids)
        self.assertNotIn(self.dmg.id, ids)
        self.assertEqual(data['selected_warehouse_id'], self.w.warehouse.id)
        r = self.client.get(reverse('inventory:product_create'))
        self.assertEqual(r.context['default_opening_warehouse'], self.w.warehouse)
        self.assertNotIn(self.rep.van_damaged_warehouse, list(r.context['warehouses']))
        self.client.post(reverse('inventory:product_opening_stock', args=[self.w.product.pk]),
                         {'quantity': '7', 'unit_cost': '4', 'reason': 'جرد'})
        self.assertEqual(self.w.product.get_stock(self.w.warehouse), D('7'))            # no warehouse given -> main
        self.assertEqual(self.w.product.get_stock(self.rep.van_damaged_warehouse), D('0'))
        assertInventoryMatchesLedger(self)


class MisplacedOpeningTests(TestCase):
    """An opening balance recorded before the rule in a warehouse that may not hold one: it can only be ZEROED
    (then entered again in the main warehouse) — never changed to another quantity there."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        from apps.tenant.inventory.models import Warehouse
        self.store = make_warehouse(self.w.branch, 'توالف عربية قديمة')
        update_or_create_product_opening_stock(self.w.product, self.store, D('8'), D('4'), user=self.w.admin)
        Warehouse.objects.filter(pk=self.store.pk).update(is_damaged=True)       # as recorded before the rule
        from apps.tenant.inventory.inventory_account import reclassify_damaged_stock
        reclassify_damaged_stock()                         # its value to 1141, as after the migrate
        self.store.refresh_from_db()

    def test_zero_it_then_enter_it_in_the_main_warehouse(self):
        from apps.tenant.services.opening_stock_service import misplaced_openings
        self.assertEqual([b.warehouse_id for b in misplaced_openings(self.w.product)], [self.store.id])
        with self.assertRaisesMessage(ValidationError, 'مينفعش يتحط فيه رصيد أول المدة'):
            update_or_create_product_opening_stock(self.w.product, self.store, D('5'), D('4'), user=self.w.admin)
        login(self.client, self.w.admin)
        url = reverse('inventory:product_opening_stock', args=[self.w.product.pk])
        r = self.client.get(url)
        self.assertContains(r, 'اتسجّل في مخزن غلط')
        self.assertContains(r, 'تصفير')
        self.client.post(url, {'action': 'zero_misplaced', 'warehouse': self.store.id})
        self.assertEqual(self.w.product.get_stock(self.store), D('0'))
        self.assertEqual(list(misplaced_openings(self.w.product)), [])                 # gone from the screen
        self.assertNotContains(self.client.get(url), 'اتسجّل في مخزن غلط')
        update_or_create_product_opening_stock(self.w.product, self.w.warehouse, D('8'), D('4'), user=self.w.admin)
        self.assertEqual(self.w.product.get_stock(self.w.warehouse), D('8'))
        assertInventoryMatchesLedger(self)

    def test_diagnose_points_to_the_screen(self):
        import io
        from django.core.management import call_command
        out = io.StringIO()
        call_command('diagnose_product', '--q', self.w.product.name, stdout=out)
        self.assertIn('اتسجّل في مخزن غلط', out.getvalue())
        self.assertIn(f'/inventory/products/{self.w.product.pk}/opening-stock/', out.getvalue())
