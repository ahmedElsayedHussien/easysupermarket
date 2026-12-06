"""مراجعة المبيعات 2: نقطة البيع والمرتجعات — خزن المرتجع من غير «أول واحدة»، حسابات الفلوس من الطلب متأكد منها،
مخازن العربيات، صرف المرتجع من غير ما الدرج يقل عن صفر، «عميل نقدي» بعلامة، والمرتجع من فرعه."""
import json
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import (build_world, login, make_bank_account, make_branch, make_ewallet,
                                              make_invoice, make_treasury, stock_in)
from apps.tenant.invoicing.models import Invoice, POSSession


class Base(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        stock_in(self.w.product, self.w.warehouse, 50, '4')
        login(self.client, self.w.admin)

    def ret(self, inv, qty, payment_type, **extra):
        line = inv.lines.order_by('id').first()
        payload = {'items': [{'line_id': line.id, 'quantity': str(qty)}], 'payment_type': payment_type}
        payload.update(extra)
        return self.client.post(reverse('invoicing:process_invoice_return', args=[inv.id]),
                                data=json.dumps(payload), content_type='application/json').json()

    def sale(self, client=None, **extra):
        payload = {'cart': [{'product_id': self.w.product.id, 'quantity': 1, 'unit_price': 10,
                             'discount_percent': 0, 'tax_rate': 0}],
                   'payment_type': 'CASH', 'warehouse_id': self.w.warehouse.id, 'branch_id': self.w.branch.id}
        payload.update(extra)
        return (client or self.client).post(reverse('invoicing:complete_sale'), data=json.dumps(payload),
                                            content_type='application/json')

    def open_shift(self, user):
        return POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=user)


class ReturnBoxTests(Base):
    """1) the refund's box: the drawer, the chosen one, the original's or the branch default — never «any first»."""

    def test_a_card_refund_without_a_bank_is_refused_not_sent_to_the_first_bank(self):
        make_bank_account('بنك عشوائي')                                    # .first() used to pick it
        sale = make_invoice(self.w, lines=[(self.w.product, 3, 10)], payment_type='CASH')
        r = self.ret(sale, 1, 'CARD')
        self.assertEqual(r['status'], 'error')
        self.assertIn('حدد حساب البنك', r['message'])

    def test_a_treasury_of_another_branch_or_a_missing_box_is_refused(self):
        other = make_treasury(make_branch('فرع تاني', code='B9'), 'خزنة بعيدة')
        sale = make_invoice(self.w, lines=[(self.w.product, 3, 10)], payment_type='CASH')
        r = self.ret(sale, 1, 'CASH', treasury_id=other.id)
        self.assertEqual(r['status'], 'error')
        self.assertIn('فرع تاني', r['message'])
        r = self.ret(sale, 1, 'EWALLET', ewallet_id=987654)
        self.assertIn('مش موجود', r['message'])

    def test_the_chosen_wallet_is_used(self):
        wallet = make_ewallet('فودافون')
        sale = make_invoice(self.w, lines=[(self.w.product, 3, 10)], payment_type='CASH')
        r = self.ret(sale, 1, 'EWALLET', ewallet_id=wallet.id)
        self.assertEqual(r['status'], 'success', r)
        self.assertEqual(Invoice.objects.get(pk=r['invoice_id']).ewallet_id, wallet.id)


class SaleBoxTests(Base):
    """2) every bank / wallet id of the POS request is checked: a missing one is a message, not a 500."""

    def test_a_missing_bank_or_an_inactive_wallet_is_a_clear_message(self):
        self.open_shift(self.w.admin)
        r = self.sale(payment_type='CARD', bank_account_id=987654)
        self.assertEqual(r.status_code, 400)
        self.assertIn('مش موجود', r.json()['error'] if 'error' in r.json() else r.json()['message'])
        wallet = make_ewallet('محفظة موقوفة')
        type(wallet.account).objects.filter(pk=wallet.account_id).update(is_active=False)
        r = self.sale(payment_type='EWALLET', ewallet_id=wallet.id)
        body = r.json()
        self.assertIn('مش نشط', body.get('error') or body.get('message'))
        self.assertFalse(Invoice.objects.filter(invoice_type=Invoice.SALE, payment_type='EWALLET').exists())

    def test_a_good_bank_sells(self):
        bank = make_bank_account('بنك الفيزا')
        self.open_shift(self.w.admin)
        r = self.sale(payment_type='CARD', bank_account_id=bank.id)
        self.assertTrue(r.json().get('success'), r.json())
