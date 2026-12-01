"""The APIs closed after the URL guard review: each opens for the permissions of the screens that call it (so no
screen stops working) and answers 403 to a logged-in user without them."""
from decimal import Decimal as D

from django.test import TestCase
from django.urls import NoReverseMatch, reverse

from apps.tenant.core.tests.factories import build_world, login, make_invoice, make_user

# url name -> (the permissions that open it, query string)
APIS = {
    'invoicing:product_by_barcode': (['invoicing.view_invoice'], '?barcode=0000'),
    'pricing:api_customer_prices': (['invoicing.view_invoice'], ''),
    'invoicing:pos_shift_stats_api': (['invoicing.view_invoice'], ''),
    'invoicing:get_available_serials': (['invoicing.view_invoice', 'maintenance.view_maintenanceticket',
                                         'maintenance.add_maintenanceticket', 'maintenance.change_maintenanceticket'],
                                        ''),
    'invoicing:get_product_last_prices': (['invoicing.view_invoice', 'invoicing.add_purchase_invoice'], ''),
    'inventory:api_products': (['invoicing.view_invoice', 'inventory.view_product', 'inventory.add_stockadjustment',
                                'inventory.view_stockadjustment', 'inventory.change_inventorybatch',
                                'core.view_inventory_reports'], ''),
    'pricing:api_resolve_price': (['invoicing.add_quotation', 'invoicing.change_quotation'], ''),
}
ADMIN_ONLY = ['core:branch_status_api', 'core:warehouses_by_branch_api', 'invoicing:recent_transactions_api']


class ClosedApisTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def get(self, user, name, query=''):
        login(self.client, user)
        return self.client.get(reverse(name) + query)

    def test_each_api_opens_for_every_screen_permission_and_only_for_them(self):
        nobody = make_user('api_nobody', branch=self.w.branch)
        for name, (perms, query) in APIS.items():
            with self.subTest(name, perm=None):
                self.assertEqual(self.get(nobody, name, query).status_code, 403)
            for perm in perms:
                with self.subTest(name, perm=perm):
                    user = make_user(f'api_{perm.replace(".", "_")}_{name.split(":")[1]}', branch=self.w.branch,
                                     perms=(perm,))
                    self.assertNotIn(self.get(user, name, query).status_code, (302, 401, 403))

    def test_the_admin_dashboard_apis_are_for_admins_only(self):
        cashier = make_user('api_cashier', branch=self.w.branch, perms=('invoicing.view_invoice',))
        for name in ADMIN_ONLY:
            with self.subTest(name):
                self.assertEqual(self.get(cashier, name).status_code, 403)
                self.assertEqual(self.get(self.w.admin, name).status_code, 200)

    def test_the_receipt(self):
        from apps.tenant.invoicing.models import SalesRep
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 10, 1)], payment_type='CREDIT')
        rep_user = make_user('receipt_rep', role='SALES_REP', branch=self.w.branch, perms=('invoicing.use_rep_app',))
        rep = SalesRep.objects.create(employee=rep_user.employee_profile, source_warehouse=self.w.warehouse)
        his = make_invoice(self.w, lines=[(self.w.product, 1, D('10'))], sales_rep=rep)
        shop = make_invoice(self.w, lines=[(self.w.product, 1, D('10'))])
        url = lambda inv: reverse('invoicing:receipt', args=[inv.pk])               # noqa: E731
        login(self.client, make_user('receipt_cashier', branch=self.w.branch, perms=('invoicing.view_invoice',)))
        self.assertEqual(self.client.get(url(shop)).status_code, 200)
        login(self.client, rep_user)
        self.assertEqual(self.client.get(url(his)).status_code, 200)                # his own invoice
        self.assertEqual(self.client.get(url(shop)).status_code, 404)               # not his — after the check
        login(self.client, make_user('receipt_nobody', branch=self.w.branch))
        self.assertEqual(self.client.get(url(shop)).status_code, 302)               # refused before any lookup

    def test_the_dead_cart_endpoint_is_gone(self):
        with self.assertRaises(NoReverseMatch):
            reverse('invoicing:add_to_cart')
