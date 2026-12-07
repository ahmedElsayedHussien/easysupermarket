"""البونص والعروض — phase 3, the rep app: the bonus in the cart, lowered / removed by the rep, never raised, capped by
the van, saved as bonus lines and shown as «🎁 بونص — العرض»."""
import datetime
import json
import uuid
from decimal import Decimal as D

from django.urls import reverse

from apps.tenant.core.tests.factories import assertInventoryMatchesLedger, login, make_partner
from apps.tenant.invoicing.models import Invoice
from apps.tenant.invoicing.tests.test_van_fixes import VanBase
from apps.tenant.pricing import promotions as promos
from apps.tenant.pricing.models import Promotion


class _RepAppBonusBase(VanBase):
    """A rep, a «10 + 1» promotion for the rep app and a customer (no tests here)."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from apps.tenant.inventory.models import Product
        Product.objects.filter(pk=cls.w.product.pk).update(sale_price=D('100'), is_taxable=False)
        cls.w.product.refresh_from_db()
        cls.promo = promos.save_promotion(Promotion(
            name='عشرة وواحد', buy_product=cls.w.product, buy_qty=D('10'), free_product=cls.w.product,
            free_qty=D('1'), for_rep_app=True, for_office=False, date_from=datetime.date(2026, 1, 1)), [])
        cls.customer = make_partner('عميل البونص')

    def setUp(self):
        login(self.client, self.rep_user)

    def call(self, qty, bonus=None, quote=True, key=None):
        body = {'mode': 'sale', 'partner_id': self.customer.pk, 'payment': 'CASH', 'discount_pct': '0',
                'cart': [{'product_id': self.w.product.id, 'uom_id': '', 'qty': str(qty), 'disc': '0'}]}
        if bonus is not None:
            body['bonus'] = bonus
        if quote:
            body['quote'] = True
        else:
            body['idempotency_key'] = key or str(uuid.uuid4())
        return self.client.post(reverse('invoicing:rep_app_sell'), json.dumps(body), content_type='application/json')


class RepAppBonusTests(_RepAppBonusBase):

    def test_the_bonus_appears_and_follows_the_quantities(self):
        self.load(50, cost=1)
        q = self.call(10).json()
        self.assertEqual([(b['promotion_id'], b['qty'], b['max']) for b in q['bonus']], [(self.promo.pk, '1', '1')])
        self.assertEqual(q['total'], '1000.00')                          # the bonus is free
        self.assertEqual(self.call(25).json()['bonus'][0]['qty'], '2')
        self.assertEqual(self.call(9).json()['bonus'], [])

    def test_saved_with_its_bonus_line_and_the_entry(self):
        self.load(50, cost=1)
        r = self.call(20, quote=False).json()
        inv = Invoice.objects.get(pk=r['invoice_id'])
        bonus = inv.lines.get(is_bonus=True)
        self.assertEqual((inv.source, bonus.quantity, bonus.promotion_id, bonus.subtotal, inv.total_amount),
                         (Invoice.SOURCE_REP_APP, D('2'), self.promo.pk, D('0'), D('2000')))
        page = self.client.get(reverse('invoicing:rep_app_invoice', args=[inv.pk]))
        self.assertContains(page, '🎁 بونص — عشرة وواحد')
        assertInventoryMatchesLedger(self)

    def test_lowering_and_removing_are_kept(self):
        self.load(60, cost=1)
        r = self.call(20, bonus={str(self.promo.pk): '1'}, quote=False).json()
        self.assertEqual(Invoice.objects.get(pk=r['invoice_id']).lines.get(is_bonus=True).quantity, D('1'))
        r = self.call(20, bonus={str(self.promo.pk): '0'}, quote=False).json()
        self.assertFalse(Invoice.objects.get(pk=r['invoice_id']).lines.filter(is_bonus=True).exists())
        assertInventoryMatchesLedger(self)

    def test_raising_is_refused_by_the_server(self):
        self.load(50, cost=1)
        for quote in (True, False):
            r = self.call(20, bonus={str(self.promo.pk): '3'}, quote=quote)
            with self.subTest(quote=quote):
                self.assertFalse(r.json()['success'])
                self.assertIn('مينفعش تزوّد البونص', r.json()['error'])
        self.assertFalse(Invoice.objects.filter(invoice_type=Invoice.SALE, sales_rep=self.rep).exists())
        assertInventoryMatchesLedger(self)

    def test_a_short_van_lowers_the_bonus_with_a_note(self):
        self.load(11, cost=1)
        q = self.call(11).json()                                         # earned 1, nothing left after the sale
        self.assertEqual((q['bonus'][0]['qty'], q['bonus'][0]['max']), ('0', '0'))
        self.assertIn('البونص المستحق 1 — الموجود في العربية 0', q['bonus_notes'][0])
        q = self.call(10).json()                                         # earned 1, 1 left: fits
        self.assertEqual(q['bonus'][0]['qty'], '1')
        r = self.call(11, quote=False).json()                            # saved without a bonus
        self.assertFalse(Invoice.objects.get(pk=r['invoice_id']).lines.filter(is_bonus=True).exists())
        assertInventoryMatchesLedger(self)

    def test_the_same_key_twice_is_one_invoice_and_one_bonus_line(self):
        self.load(50, cost=1)
        key = str(uuid.uuid4())
        a = self.call(10, quote=False, key=key).json()
        b = self.call(10, quote=False, key=key).json()
        self.assertEqual(a['invoice_id'], b['invoice_id'])
        inv = Invoice.objects.get(pk=a['invoice_id'])
        self.assertEqual(inv.lines.filter(is_bonus=True).count(), 1)
        assertInventoryMatchesLedger(self)


class BonusChangedBeforeSavingTests(_RepAppBonusBase):
    """The bonus the rep saw must still be there when he saves — never saved without it unnoticed."""

    def save_seen(self, qty, seen, bonus=None):
        body = {'mode': 'sale', 'partner_id': self.customer.pk, 'payment': 'CASH', 'discount_pct': '0',
                'idempotency_key': str(uuid.uuid4()), 'bonus_seen': seen,
                'cart': [{'product_id': self.w.product.id, 'uom_id': '', 'qty': str(qty), 'disc': '0'}]}
        if bonus is not None:
            body['bonus'] = bonus
        return self.client.post(reverse('invoicing:rep_app_sell'), json.dumps(body), content_type='application/json')

    def test_a_promotion_stopped_after_the_quote_refuses_the_save(self):
        self.load(50, cost=1)
        seen = {str(b['promotion_id']): b['qty'] for b in self.call(10).json()['bonus']}
        promos.stop_promotion(Promotion.objects.get(pk=self.promo.pk))
        r = self.save_seen(10, seen).json()
        self.assertFalse(r['success'])
        self.assertIn('العرض «عشرة وواحد» مبقاش شغّال', r['error'])
        self.assertFalse(Invoice.objects.filter(invoice_type=Invoice.SALE, sales_rep=self.rep).exists())
        assertInventoryMatchesLedger(self)

    def test_a_lower_bonus_than_shown_refuses_unless_the_rep_lowered_it(self):
        self.load(11, cost=1)
        r = self.save_seen(11, {str(self.promo.pk): '1'}).json()         # shown 1, the van now leaves 0
        self.assertFalse(r['success'])
        self.assertIn('اتغيّر', r['error'])
        r = self.save_seen(10, {str(self.promo.pk): '1'}, bonus={str(self.promo.pk): '0'}).json()   # he removed it
        self.assertTrue(r['success'], r)
        assertInventoryMatchesLedger(self)

