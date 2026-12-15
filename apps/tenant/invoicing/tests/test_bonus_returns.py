"""البونص والعروض — phase 4: returns of a sale with a bonus, returns without invoice, and the promotions report."""
import datetime
import json
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.urls import reverse

from apps.tenant.core.tests.factories import (test_reason, assertInventoryMatchesLedger, login, make_invoice, make_partner,
                                              make_user, make_warehouse)
from apps.tenant.invoicing.models import Invoice
from apps.tenant.invoicing.tests.test_bonus_lines import BonusBase, balance
from apps.tenant.pricing import promotions as promos
from apps.tenant.pricing.models import Promotion
from apps.tenant.core.tests.factories import cancel_invoice


class BonusReturnTests(BonusBase):

    def sale(self, qty=10, bonus=1, **kw):
        return self.post(self.draft(qty, bonus=bonus, **kw))

    def give_back(self, sale, qty, lacks=False, condition='SOUND', bonus_qty=None):
        login(self.client, self.w.admin)
        items = [{'line_id': sale.lines.get(is_bonus=False).id, 'quantity': qty, 'condition': condition}]
        if bonus_qty:
            items.append({'line_id': sale.lines.get(is_bonus=True).id, 'quantity': bonus_qty})
        return self.client.post(reverse('invoicing:process_invoice_return', args=[sale.id]), content_type='application/json',
                                data=json.dumps({'items': items, 'payment_type': 'CASH',
                                                 'customer_lacks_bonus': lacks})).json()

    def last_return(self):
        return Invoice.objects.filter(invoice_type=Invoice.RETURN_SALE, status=Invoice.POSTED).latest('id')

    def test_the_bonus_comes_back_by_itself_entry_and_refund(self):
        sale = self.sale(10, 1)
        r = self.give_back(sale, 5)
        self.assertEqual(r.get('status'), 'success', r)
        ret = self.last_return()
        self.assertEqual(sorted((l.is_bonus, l.quantity) for l in ret.lines.all()), [(False, D('5')), (True, D('1'))])
        self.assertEqual(ret.total_amount, D('570'))                     # 5 × 100 + 14% — the bonus is free
        bonus = ret.lines.get(is_bonus=True)
        self.assertEqual((bonus.cogs_amount, bonus.subtotal), (D('4'), D('0')))   # its original cost
        self.assertEqual((balance('5260'), balance('5100')), (D('0'), D('20')))  # 4 − 4 ; 40 − 20
        self.assertEqual(balance('1140'), D('2000') - D('44') + D('24'))  # bought 500 × 4; 11 out (44), 6 back (24)
        assertInventoryMatchesLedger(self)

    def test_refused_when_the_customer_no_longer_has_the_bonus(self):
        sale = self.sale(10, 1)
        r = self.give_back(sale, 5, lacks=True)
        self.assertNotEqual(r.get('status'), 'success')
        self.assertIn('العميل مش معاه البونص', r.get('message', ''))
        self.assertFalse(Invoice.objects.filter(invoice_type=Invoice.RETURN_SALE).exists())
        assertInventoryMatchesLedger(self)

    def test_only_what_the_rest_does_not_earn_comes_back(self):
        sale = self.sale(20, 2)
        self.give_back(sale, 5)                                          # 15 left → still earns 1
        self.assertEqual(self.last_return().lines.get(is_bonus=True).quantity, D('1'))
        self.give_back(sale, 4)                                          # 11 left → still 1: nothing more
        self.assertFalse(self.last_return().lines.filter(is_bonus=True).exists())
        self.give_back(sale, 2)                                          # 9 left → 0: the last one
        self.assertEqual(self.last_return().lines.get(is_bonus=True).quantity, D('1'))
        assertInventoryMatchesLedger(self)

    def test_a_damaged_return_takes_the_bonus_to_the_damaged_warehouse(self):
        dmg = make_warehouse(self.w.branch, 'توالف البونص', is_damaged=True)
        sale = self.sale(10, 1)
        r = self.give_back(sale, 5, condition='DAMAGED')
        self.assertEqual(r.get('status'), 'success', r)
        self.assertEqual(self.w.product.get_stock(dmg), D('6'))          # 5 paid + 1 bonus
        self.assertEqual(balance('5260'), D('0'))
        assertInventoryMatchesLedger(self)

    def test_the_snapshot_rule_decides_not_the_promotion_as_it_is_now(self):
        sale = self.sale(30, 3)
        Promotion.objects.filter(pk=self.promo.pk).update(buy_qty=D('5'))   # changed behind the lock
        self.give_back(sale, 5)                                          # 25 left: snapshot 10 → 2 earned
        self.assertEqual(self.last_return().lines.get(is_bonus=True).quantity, D('1'))
        assertInventoryMatchesLedger(self)

    def test_the_snapshot_max_decides(self):
        Promotion.objects.filter(pk=self.promo.pk).update(max_free_per_invoice=D('1'))
        self.promo.refresh_from_db()
        sale = self.sale(30, 1)                                          # earns 3, capped 1
        self.assertEqual(sale.lines.get(is_bonus=True).bonus_max, D('1'))
        Promotion.objects.filter(pk=self.promo.pk).update(max_free_per_invoice=None)
        self.give_back(sale, 15)                                         # 15 left → 1, cap 1: nothing back
        self.assertFalse(self.last_return().lines.filter(is_bonus=True).exists())
        assertInventoryMatchesLedger(self)

    def test_a_cancelled_return_gives_the_bonus_back_to_the_customer(self):
        sale = self.sale(10, 1)
        self.give_back(sale, 5)
        cancel_invoice(self.last_return().id, user=self.w.admin)
        r = self.give_back(sale, 5)                                      # again: the bonus is asked again
        self.assertEqual(r.get('status'), 'success', r)
        self.assertEqual(self.last_return().lines.get(is_bonus=True).quantity, D('1'))
        self.assertEqual(balance('5260'), D('0'))
        assertInventoryMatchesLedger(self)

    def test_more_bonus_back_than_given_is_refused(self):
        sale = self.sale(10, 1)
        r = self.give_back(sale, 10, bonus_qty=2)
        self.assertNotEqual(r.get('status'), 'success')
        assertInventoryMatchesLedger(self)

    def test_the_used_promotion_locks_its_max_too(self):
        self.sale(10, 1)
        fresh = Promotion.objects.get(pk=self.promo.pk)
        fresh.max_free_per_invoice = D('5')
        with self.assertRaisesMessage(ValidationError, 'اعمل عرض جديد بالشرط الجديد'):
            promos.save_promotion(fresh, [])


class ReturnWithoutInvoiceTests(BonusBase):

    def no_invoice_return(self, qty=5):
        login(self.client, self.w.admin)
        return self.client.post(reverse('invoicing:sales_return_no_invoice'), {
            'partner_id': self.w.customer.pk, 'warehouse_id': self.w.warehouse.pk, 'payment_type': 'CREDIT',
            'product_ids[]': [self.w.product.pk], 'quantities[]': [str(qty)], 'prices[]': ['100'], 'uom_ids[]': ['']},
            follow=True)

    def test_refused_when_a_recent_sale_still_holds_its_bonus_and_fine_for_an_old_one(self):
        today = datetime.date.today()
        recent = self.post(self.draft(10, bonus=1, date=today - datetime.timedelta(days=10)))
        r = self.no_invoice_return()
        self.assertContains(r, f'الصنف ده عليه بونص في الفاتورة {recent.invoice_number}')
        self.assertFalse(Invoice.objects.filter(invoice_type=Invoice.RETURN_SALE, status=Invoice.POSTED).exists())
        Invoice.objects.filter(pk=recent.pk).update(date=today - datetime.timedelta(days=40))   # an old sale
        self.no_invoice_return()
        self.assertTrue(Invoice.objects.filter(invoice_type=Invoice.RETURN_SALE, status=Invoice.POSTED).exists())
        assertInventoryMatchesLedger(self)

    def test_on_the_invoice_it_asks_the_bonus(self):
        sale = self.post(self.draft(10, bonus=1))
        self.assertContains(self.no_invoice_return(), 'رجّعه على الفاتورة')
        login(self.client, self.w.admin)
        r = self.client.post(reverse('invoicing:process_invoice_return', args=[sale.id]), content_type='application/json',
                             data=json.dumps({'items': [{'line_id': sale.lines.get(is_bonus=False).id, 'quantity': 5}],
                                              'payment_type': 'CASH'})).json()
        self.assertEqual(r.get('status'), 'success', r)
        assertInventoryMatchesLedger(self)


from apps.tenant.invoicing.tests.test_van_fixes import VanBase                           # noqa: E402


class RepReturnBonusTests(VanBase):

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from apps.tenant.inventory.models import Product
        Product.objects.filter(pk=cls.w.product.pk).update(sale_price=D('100'), is_taxable=False)
        cls.w.product.refresh_from_db()
        cls.promo = promos.save_promotion(Promotion(
            name='مندوب 10+1', buy_product=cls.w.product, buy_qty=D('10'), free_product=cls.w.product, free_qty=D('1'),
            for_rep_app=True, for_office=False, date_from=datetime.date(2026, 1, 1)), [])
        cls.customer = make_partner('عميل مرتجع المندوب')

    def test_his_return_brings_the_bonus_and_without_it_is_refused(self):
        from apps.tenant.invoicing import van_services as van
        self.load(30, cost=1)
        sale = van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 10}],
                            partner=self.customer)
        self.assertTrue(sale.lines.filter(is_bonus=True).exists())
        rows = [{'product_id': self.w.product.id, 'qty': 5}]
        with self.assertRaisesMessage(ValidationError, 'العميل مش معاه البونص'):
            van.rep_return(self.rep, self.rep_user, rows, self.customer, invoice=sale, customer_has_bonus=False,
                           reason=test_reason('RETURN'))
        ret = van.rep_return(self.rep, self.rep_user, rows, self.customer, invoice=sale, reason=test_reason('RETURN'))
        self.assertEqual(sorted((l.is_bonus, l.quantity) for l in ret.lines.all()), [(False, D('5')), (True, D('1'))])
        with self.assertRaisesMessage(ValidationError, 'رجّعه على الفاتورة'):     # without invoice: refused
            sale2 = van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 10}],
                                 partner=self.customer)
            from apps.tenant.core.models import SystemSetting
            s = SystemSetting.get_settings()
            s.rep_allow_return_without_invoice = True
            s.save()
            van.rep_return(self.rep, self.rep_user, rows, self.customer, without_invoice=True, reason=test_reason('RETURN'))
        self.assertTrue(sale2.lines.filter(is_bonus=True).exists())
        assertInventoryMatchesLedger(self)


class PromotionReportTests(BonusBase):

    def test_per_promotion_net_of_returns_equals_the_ledger(self):
        from apps.tenant.core.tests.factories import make_product
        from apps.tenant.pricing.promotion_report import promotion_report
        other = make_product(self.w.category, 'صنف عرض تاني', sale_price=D('50'), is_taxable=False)
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(other, 100, 2)], payment_type='CREDIT')
        promo2 = promos.save_promotion(Promotion(
            name='5 + 1', buy_product=other, buy_qty=D('5'), free_product=other, free_qty=D('1'), for_office=True,
            for_rep_app=False, date_from=datetime.date(2026, 1, 1)), [])
        rep_user = make_user('report_rep', role='SALES_REP', branch=self.w.branch)
        from apps.tenant.invoicing.models import SalesRep
        rep = SalesRep.objects.create(employee=rep_user.employee_profile, source_warehouse=self.w.warehouse)
        a = self.post(self.draft(20, bonus=2, sales_rep=rep))           # promo 1: 20 + 2
        inv = make_invoice(self.w, lines=[(other, 10, 50)], confirm=False, source=Invoice.SOURCE_OFFICE,
                           partner=make_partner('عميل التقرير'))
        from apps.tenant.invoicing.bonus import make_bonus_line
        make_bonus_line(inv, promo2, 2)
        inv.recalculate_totals()
        self.post(Invoice.objects.get(pk=inv.pk))                        # promo 2: 10 + 2
        login(self.client, self.w.admin)
        self.client.post(reverse('invoicing:process_invoice_return', args=[a.id]), content_type='application/json',
                         data=json.dumps({'items': [{'line_id': a.lines.get(is_bonus=False).id, 'quantity': 5}],
                                          'payment_type': 'CASH'}))       # 15 left → 1 back
        today = datetime.date.today()
        data = {e['promotion'].pk: e for e in promotion_report(today, today)}
        self.assertEqual((data[self.promo.pk]['buy_qty'], data[self.promo.pk]['bonus_qty'], data[self.promo.pk]['cost']),
                         (D('15'), D('1'), D('4')))
        self.assertEqual((data[promo2.pk]['buy_qty'], data[promo2.pk]['bonus_qty'], data[promo2.pk]['cost']),
                         (D('10'), D('2'), D('4')))
        self.assertEqual([r['rep'] for r in data[self.promo.pk]['rows']], [rep])
        self.assertEqual(sum(e['cost'] for e in data.values()), balance('5260', today, today))   # no manual entries
        r = self.client.get(reverse('pricing:promotion_report') + '?export=xlsx')
        import io
        import openpyxl
        self.assertEqual(openpyxl.load_workbook(io.BytesIO(r.content)).sheetnames, ['العروض', 'التفاصيل'])
        assertInventoryMatchesLedger(self)
