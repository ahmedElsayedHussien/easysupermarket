"""«قرارات المندوب»: his collection is never settled by itself; his return is made from the invoice he picked, line by
line, at the invoice's price; without an invoice at the last price the customer bought at."""
import json
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from apps.tenant.accounting.allocation_services import allocate, open_invoices, unallocated_sources
from apps.tenant.accounting.models import DocumentAllocation
from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, cancel_invoice, login, make_invoice,
                                              make_partner, make_product, test_reason)
from apps.tenant.inventory.models import Product
from apps.tenant.invoicing import van_services as van
from apps.tenant.invoicing.models import Invoice
from apps.tenant.invoicing.rep_dashboard import rep_dashboard
from apps.tenant.invoicing.rep_services import rep_credit_exposure, rep_unsettled_collections
from apps.tenant.invoicing.route_services import todays_visits
from apps.tenant.invoicing.sale_rules import return_unit_price

from .test_van_fixes import VanBase


class Base(VanBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        Product.objects.filter(pk=cls.w.product.pk).update(sale_price=D('100'), is_taxable=True)
        cls.w.product.refresh_from_db()
        cls.c = make_partner('عميل القرارات')

    def setUp(self):
        self.load(50, cost=10)

    def sell(self, qty, payment='CREDIT', partner=None, **kw):
        row = {'product_id': self.w.product.id, 'qty': qty, 'reason_id': test_reason('DISCOUNT').pk, **kw.pop('row', {})}
        return van.rep_sale(self.rep, self.rep_user, [row],
                            partner=partner or self.c, payment=payment, **kw)

    def give_back(self, invoice, qty, product=None, partner=None, **kw):
        row = {'product_id': (product or self.w.product).id, 'qty': qty, **kw.pop('row', {})}
        return van.rep_return(self.rep, self.rep_user, [row], partner or self.c, invoice=invoice,
                              reason=test_reason('RETURN'), **kw)

    def price(self, value):
        Product.objects.filter(pk=self.w.product.pk).update(sale_price=D(value))
        self.w.product.refresh_from_db()

    def open(self):
        return {r['invoice'].pk: r['outstanding'] for r in open_invoices([self.c], 'SALE')[self.c.pk]['rows']
                if r['outstanding'] > 0}


class CollectionStaysOnAccountTests(Base):
    def test_nothing_is_settled_and_it_waits_with_the_pending_settlements(self):
        sale = self.sell(3)
        v = van.rep_collect(self.rep, self.rep_user, self.c, sale.total_amount)
        self.assertFalse(DocumentAllocation.objects.exists())
        self.assertEqual(self.open(), {sale.pk: sale.total_amount})
        self.assertEqual([(s['source'], s['unallocated']) for s in unallocated_sources('SALE')], [(v, sale.total_amount)])
        login(self.client, self.w.admin)
        self.assertContains(self.client.get(reverse('accounting:pending_settlements')), v.voucher_number)
        assertInventoryMatchesLedger(self)

    def test_shown_beside_what_is_due_everywhere_and_the_limit_is_unchanged(self):
        sale = self.sell(3)
        other = make_partner('عميل تاني')
        self.sell(1, partner=other)
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 5, 1)], payment_type='CREDIT')
        van.rep_collect(self.rep, self.rep_user, self.c, D('100'))
        from apps.tenant.accounting.models import Voucher                     # the office's own receipt: not the rep's
        office = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D('7'), partner=self.c, treasury=self.w.treasury,
                                        account=self.c.receivable_account, payment_method=Voucher.CASH,
                                        branch=self.w.branch, date=timezone.localdate())
        office.confirm_voucher()
        mine = rep_unsettled_collections([self.rep])[self.rep.pk]
        self.assertEqual((mine['total'], mine['customers']), (D('100'), {self.c.pk: D('100')}))
        self.assertEqual(rep_credit_exposure([self.rep])[self.rep.pk]['used'], sale.total_amount + D('114'))
        visits = todays_visits(self.rep, timezone.localdate())
        self.assertEqual({r['partner'].pk: r['on_account'] for r in visits['planned'] + visits['outside']},
                         {self.c.pk: D('100'), other.pk: D('0')})
        card = rep_dashboard([self.rep], timezone.localdate())
        self.assertEqual((card['cards'][0]['unsettled'], card['totals']['unsettled']), (D('100'), D('100')))
        login(self.client, self.rep_user)
        for name, args in (('rep_app_home', []), ('rep_app_due', []), ('rep_app_visits', []),
                           ('rep_app_customer', [self.c.pk])):
            self.assertContains(self.client.get(reverse(f'invoicing:{name}', args=args)), 'تحصيلات مستنية تسوية',
                                msg_prefix=name)
        login(self.client, self.w.admin)
        for url in (reverse('core:rep_credit_limits'), reverse('invoicing:rep_list'),
                    reverse('invoicing:rep_detail', args=[self.rep.pk])):
            self.assertContains(self.client.get(url), 'تحصيلات مستنية تسوية', msg_prefix=url)
        allocate(Voucher.objects.get(treasury=self.rep.treasury), {sale.pk: D('100')}, self.w.admin)
        self.assertEqual(rep_unsettled_collections([self.rep])[self.rep.pk]['total'], D('0'))
        self.assertEqual(rep_credit_exposure([self.rep])[self.rep.pk]['used'], sale.total_amount + D('14'))
        assertInventoryMatchesLedger(self)


class ReturnFromTheChosenInvoiceTests(Base):
    def test_it_closes_that_invoice_only(self):
        old, last = self.sell(3), self.sell(2)
        ret = self.give_back(old, 3)
        self.assertEqual((ret.parent_invoice_id, ret.lines.get().original_line_id), (old.pk, old.lines.get().pk))
        self.assertEqual(self.open(), {last.pk: last.total_amount})
        assertInventoryMatchesLedger(self)

    def test_no_invoice_is_ever_picked_by_itself(self):
        self.sell(3)
        with self.assertRaisesMessage(ValidationError, 'اختار الفاتورة'):
            self.give_back(None, 1)

    def test_more_than_what_is_left_on_the_line_is_refused(self):
        first, second = self.sell(3), self.sell(10)
        with self.assertRaisesMessage(ValidationError, 'تتجاوز الكمية المسموحة'):
            self.give_back(first, 4)                                       # he bought 13 in all: judged by the line
        self.give_back(first, 2)
        with self.assertRaisesMessage(ValidationError, 'تتجاوز الكمية المسموحة'):
            self.give_back(first, 2)
        line = first.lines.get()
        with self.assertRaisesMessage(ValidationError, 'تتجاوز الكمية المسموحة'):      # sound + damaged together
            van.rep_return(self.rep, self.rep_user, [{'line_id': line.pk, 'qty': 1},
                                                     {'line_id': line.pk, 'qty': 1, 'condition': 'DAMAGED'}],
                           self.c, invoice=first, reason=test_reason('RETURN'))
        self.assertEqual((line.returned_quantity, second.lines.get().returned_quantity), (D('2'), D('0')))
        assertInventoryMatchesLedger(self)

    def test_cancelling_gives_the_quantity_back(self):
        sale = self.sell(5)
        ret = self.give_back(sale, 3)
        self.assertEqual(sale.lines.get().returned_quantity, D('3'))
        cancel_invoice(ret.pk, user=self.w.admin)
        self.assertEqual(sale.lines.get().returned_quantity, D('0'))
        self.assertEqual(self.open(), {sale.pk: sale.total_amount})
        self.give_back(sale, 5)                                            # all of it may come back again
        assertInventoryMatchesLedger(self)

    def test_a_product_not_in_the_invoice_is_refused(self):
        other = make_product(name='صنف تاني')
        sale = self.sell(2)
        with self.assertRaisesMessage(ValidationError, 'الصنف ده مش في الفاتورة دي — اختار فاتورة تانية أو مرتجع '
                                                       'بدون فاتورة.'):
            self.give_back(sale, 1, product=other)
        foreign = self.sell(1, partner=make_partner('غيره'))
        with self.assertRaisesMessage(ValidationError, 'مش من فواتيرك'):              # another customer's invoice
            self.give_back(foreign, 1)

    def test_cash_never_more_than_what_was_paid(self):
        self.sell(5, payment='CASH')                                      # the box has cash
        credit = self.sell(2)
        with self.assertRaisesMessage(ValidationError, 'المدفوع على الفاتورة دي'):
            self.give_back(credit, 1, refund='CASH')
        assertInventoryMatchesLedger(self)

    def test_the_screen_lists_his_invoices_with_what_is_left(self):
        old, last = self.sell(3), self.sell(2)
        self.give_back(old, 1)
        self.give_back(last, 2)
        login(self.client, self.rep_user)
        url = reverse('invoicing:rep_app_sell')
        rows = self.client.get(url, {'returnable': self.c.pk}).json()['invoices']
        self.assertEqual([(i['id'], i['number'], [(l['line_id'], l['qty']) for l in i['lines']]) for i in rows],
                         [(old.pk, old.invoice_number, [(old.lines.get().pk, '2')])])          # the last: all back
        body = {'mode': 'return', 'partner_id': self.c.pk, 'invoice_id': old.pk, 'quote': True,
                'cart': [{'line_id': old.lines.get().pk, 'qty': '2'}]}
        quote = self.client.post(url, json.dumps(body), content_type='application/json').json()
        r = self.client.post(url, json.dumps({**body, 'quote': False, 'reason_id': test_reason('RETURN').pk}),
                             content_type='application/json').json()
        self.assertEqual(str(Invoice.objects.get(pk=r['invoice_id']).total_amount), quote['total'])
        assertInventoryMatchesLedger(self)


class ReturnPriceTests(Base):
    def test_the_invoice_price_with_its_discounts_and_taxes_not_todays(self):
        sale = self.sell(3, row={'disc': '10', 'disc_type': 'amt'}, discount_pct=D('25'), discount_type='amt')
        self.assertEqual(sale.subtotal, D('265'))                         # 300 − 10 − 25
        self.price('150')
        Product.objects.filter(pk=self.w.product.pk).update(is_taxable=False)
        parts = [self.give_back(sale, 1) for _ in range(3)]
        self.assertEqual([p.subtotal for p in parts], [D('88.33'), D('88.34'), D('88.33')])     # adds up exactly
        self.assertEqual(sum(p.subtotal for p in parts), D('265'))
        self.assertTrue(all(p.lines.get().unit_price == D('100') and p.tax_amount > 0 for p in parts))
        # the tax is worked out on each return's own net (the tax authority's rule): a piaster of rounding at most
        self.assertAlmostEqual(sum(p.tax_amount for p in parts), sale.tax_amount, delta=D('0.01'))
        assertInventoryMatchesLedger(self)

    def test_the_office_return_gives_the_same_figures(self):
        sale = self.sell(3, row={'disc': '10', 'disc_type': 'amt'})
        login(self.client, self.w.admin)
        r = self.client.post(reverse('invoicing:process_invoice_return', args=[sale.pk]), content_type='application/json',
                             data=json.dumps({'items': [{'line_id': sale.lines.get().pk, 'quantity': 3}],
                                              'payment_type': 'CREDIT', 'reason_id': test_reason('RETURN').pk})).json()
        self.assertEqual(r.get('status'), 'success', r)
        self.assertEqual(Invoice.objects.get(pk=r['invoice_id']).total_amount, sale.total_amount)
        self.assertEqual(self.open(), {})
        assertInventoryMatchesLedger(self)

    def test_without_invoice_the_last_net_price_else_the_normal_one(self):
        args = (self.w.product, None, self.c, self.w.branch)
        self.assertEqual(return_unit_price(*args)[0], D('100'))            # never bought: the normal price
        self.sell(1, row={'disc': '30'})
        self.sell(2, row={'disc': '20'})
        ret = self.give_back(None, 1, without_invoice=True)
        self.assertEqual((ret.parent_invoice_id, ret.subtotal), (None, D('80')))
        self.price('60')                                                   # never above the normal price
        self.assertEqual(return_unit_price(*args)[0], D('60'))
        new = make_partner('أول مرة')
        self.assertEqual(self.give_back(None, 1, partner=new, without_invoice=True).subtotal, D('60'))
        assertInventoryMatchesLedger(self)


class LinkOldReturnsMigrationTests(Base):
    def test_an_old_return_is_tied_to_its_line_and_counted(self):
        import importlib
        from django.apps import apps
        from apps.tenant.invoicing.models import InvoiceLine
        sale = self.sell(5)
        ret = self.give_back(sale, 2)
        InvoiceLine.objects.filter(invoice=ret).update(original_line=None)               # as they were before
        InvoiceLine.objects.filter(invoice=sale).update(returned_quantity=0)
        importlib.import_module('apps.tenant.invoicing.migrations.0067_link_rep_returns').link(apps, None)
        self.assertEqual(sale.lines.get().returned_quantity, D('2'))
        self.assertEqual(ret.lines.get().original_line_id, sale.lines.get().pk)
        assertInventoryMatchesLedger(self)
