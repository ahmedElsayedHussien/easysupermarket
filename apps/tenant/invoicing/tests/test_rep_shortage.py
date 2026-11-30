"""فاتورة عجز المندوب: goods missing from a van (or its «توالف العربية») are sold in cash to the «عجز مبيعات»
customer; the money lands in the rep's cash box until he hands it over (or it is charged to him).
Every test that moves stock ends with assertInventoryMatchesLedger."""
from decimal import Decimal as D

from django.core.exceptions import ValidationError

from apps.tenant.core.tests.factories import assertInventoryMatchesLedger, make_invoice
from apps.tenant.invoicing import van_services as van
from apps.tenant.invoicing.tests.test_van_fixes import VanBase
from apps.tenant.partners.models import Partner, rep_shortage_partner


class RepShortagePartnerTests(VanBase):
    """Phase 1: the «عجز مبيعات» customer and what it is kept out of."""

    def test_one_customer_never_deleted_never_unflagged(self):
        p = rep_shortage_partner()
        self.assertEqual((p.name, p.is_rep_shortage, p.partner_type), ('عجز مبيعات', True, 'CUSTOMER'))
        self.assertEqual(rep_shortage_partner(), p)                                    # the same one every time
        from django.db import transaction
        with self.assertRaisesMessage(ValidationError, 'مينفعش يتمسح'), transaction.atomic():
            p.delete()
        with self.assertRaisesMessage(ValidationError, 'مينفعش يتمسح'), transaction.atomic():
            Partner.objects.filter(pk=p.pk).delete()
        self.assertTrue(Partner.objects.filter(pk=p.pk).exists())
        p.is_rep_shortage = False
        with self.assertRaisesMessage(ValidationError, 'مينفعش يتشال'):
            p.save()

    def test_shortage_invoices_never_count_in_commission_or_target(self):
        import datetime
        from apps.tenant.invoicing.models import SalesRep
        from apps.tenant.invoicing.rep_services import month_performance
        SalesRep.objects.filter(pk=self.rep.pk).update(commission_rate=D('2'), monthly_target=D('1000'))
        self.rep.refresh_from_db()
        self.load(10)
        today = datetime.date.today()
        before = month_performance([self.rep], today.year, today.month)[self.rep.id]
        make_invoice(self.w, lines=[(self.w.product, 5, 15)], partner=rep_shortage_partner(), sales_rep=self.rep,
                     warehouse=self.rep.van_warehouse, treasury=self.rep.treasury)
        after = month_performance([self.rep], today.year, today.month)[self.rep.id]
        self.assertEqual((after['net'], after['commission'], after['achievement'], after['invoices']),
                         (before['net'], before['commission'], before['achievement'], before['invoices']))
        assertInventoryMatchesLedger(self)

    def test_the_rep_cannot_sell_to_it_from_his_app(self):
        self.load(3)
        with self.assertRaisesMessage(ValidationError, 'عجز مبيعات'):
            van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 1}],
                         partner=rep_shortage_partner(), payment='CREDIT')
        assertInventoryMatchesLedger(self)

    def test_selling_from_the_van_store_only_to_the_shortage_customer(self):
        self.load(4)
        self.to_damaged(4)
        dmg = self.rep.van_damaged_warehouse
        with self.assertRaisesMessage(ValidationError, 'مخزن التوالف'):                # an ordinary customer
            make_invoice(self.w, lines=[(self.w.product, 1, 15)], warehouse=dmg, treasury=self.w.treasury)
        inv = make_invoice(self.w, lines=[(self.w.product, 1, 15)], warehouse=dmg, partner=rep_shortage_partner(),
                           sales_rep=self.rep, treasury=self.rep.treasury)
        self.assertEqual(inv.status, 'POSTED')
        assertInventoryMatchesLedger(self)

    def test_not_from_the_main_damaged_warehouse(self):
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(self.w.product, 3, 4)], payment_type='CREDIT',
                     warehouse=self.damaged_wh)
        with self.assertRaisesMessage(ValidationError, 'مخزن التوالف'):
            make_invoice(self.w, lines=[(self.w.product, 1, 15)], warehouse=self.damaged_wh,
                         partner=rep_shortage_partner(), treasury=self.w.treasury)
        assertInventoryMatchesLedger(self)


class ShortageInvoiceEInvoiceSettingTests(VanBase):
    def setUp(self):
        from apps.tenant.einvoicing.models import TaxIntegrationSettings
        TaxIntegrationSettings.objects.update_or_create(id=1, defaults=dict(
            client_id='cid', client_secret='sec', company_id='123456789', taxpayer_activity_code='4711',
            enable_einvoicing=True, governate='القاهرة', region_city='المعادي', street='شارع 9',
            building_number='12', branch_code='0'))

    def shortage_sale(self):
        self.load(2)
        return make_invoice(self.w, lines=[(self.w.product, 1, 15, 14)], partner=rep_shortage_partner(),
                            sales_rep=self.rep, warehouse=self.rep.van_warehouse, treasury=self.rep.treasury)

    def test_kept_out_by_default(self):
        from apps.tenant.core.models import SystemSetting
        from apps.tenant.einvoicing.models import EInvoiceLog
        self.assertFalse(SystemSetting.get_settings().einvoice_rep_shortage)         # off unless turned on
        self.assertFalse(EInvoiceLog.objects.filter(invoice=self.shortage_sale()).exists())

    def test_sent_when_turned_on(self):
        from apps.tenant.core.tests.factories import system_settings
        from apps.tenant.einvoicing.models import EInvoiceLog
        system_settings(einvoice_rep_shortage=True)
        self.assertTrue(EInvoiceLog.objects.filter(invoice=self.shortage_sale()).exists())

    def test_kept_out_when_the_setting_is_off(self):
        from django.urls import reverse
        from apps.tenant.core.tests.factories import login, system_settings
        from apps.tenant.einvoicing.models import EInvoiceLog
        system_settings(einvoice_rep_shortage=False)
        inv = self.shortage_sale()
        self.assertFalse(EInvoiceLog.objects.filter(invoice=inv).exists())            # never queued
        log = EInvoiceLog.objects.create(invoice=inv)                                 # queued before the switch
        login(self.client, self.w.admin)
        self.client.post(reverse('einvoicing:approve_invoice', args=[log.id]))
        log.refresh_from_db()
        self.assertEqual(log.status, 'WAITING_APPROVAL')                              # cannot be approved
        r = self.client.get(reverse('einvoicing:invoice_approval_list'))
        self.assertNotIn(log, list(r.context['logs']))
        self.assertIn(inv, list(r.context['excluded']))
        self.assertContains(r, 'مستثناة')


def ledger(code_or_account):
    from apps.tenant.core.tests.factories import account
    acc = account(code_or_account) if isinstance(code_or_account, str) else code_or_account
    return sum((i.debit - i.credit for i in acc.journal_items.filter(entry__status='POSTED')), D('0'))


class ShortageInvoiceTests(VanBase):
    """Phase 2: the shortage invoice — an ordinary cash SALE to «عجز مبيعات» from the van or its damaged store."""

    def box(self):
        return ledger(self.rep.treasury.ensure_account())

    def shortage(self, source, qty, price=None, settle=()):
        from apps.tenant.invoicing.rep_shortage import create_shortage_invoice
        row = {'product_id': self.w.product.id, 'qty': qty}
        if price is not None:
            row['price'] = price
        return create_shortage_invoice(self.rep, source, [row], self.w.admin, unloading_line_ids=settle)

    def test_van_shortage_then_charged_on_hand_over(self):
        from apps.tenant.hr.models import EmployeeLoan
        self.load(10, cost=10)
        before = {c: ledger(c) for c in ('4100', '5100', '1135')}
        box = self.box()
        inv = self.shortage('VAN', 5, price=15)
        self.assertEqual((inv.partner.is_rep_shortage, inv.sales_rep, inv.warehouse, inv.payment_type),
                         (True, self.rep, self.rep.van_warehouse, 'CASH'))
        self.assertIn('فاتورة عجز عربية', inv.notes)
        self.assertEqual(self.in_van(), D('5'))
        self.assertEqual(self.box() - box, D('75'))
        self.assertEqual(before['4100'] - ledger('4100'), D('75'))                    # revenue (credit) 75
        self.assertEqual(ledger('5100') - before['5100'], D('50'))                    # COGS 5 x 10
        assertInventoryMatchesLedger(self)
        from apps.tenant.accounting.models import Treasury
        main = Treasury.objects.exclude(pk=self.rep.treasury_id).first()
        van.post_handover(self.rep, 0, self.w.admin, treasury=main, charge_shortage=True)   # never handed over
        self.assertEqual(ledger('1135') - before['1135'], D('75'))
        self.assertEqual(EmployeeLoan.objects.filter(employee=self.rep.employee).latest('id').amount, D('75'))

    def test_damaged_store_shortage(self):
        self.load(3, cost=10)
        self.to_damaged(3)
        cogs, box = ledger('5100'), self.box()
        inv = self.shortage('DAMAGED', 2, price=15)
        self.assertIn('فاتورة عجز توالف عربية', inv.notes)
        self.assertEqual(self.in_wh(self.rep.van_damaged_warehouse), D('1'))
        self.assertEqual((self.box() - box, ledger('5100') - cogs), (D('30'), D('20')))
        assertInventoryMatchesLedger(self)

    def test_never_more_than_the_store_nor_below_cost(self):
        self.load(4, cost=10)
        with self.assertRaisesMessage(ValidationError, 'أكبر من رصيد'):
            self.shortage('VAN', 5, price=15)
        with self.assertRaisesMessage(ValidationError, 'أقل من التكلفة'):
            self.shortage('VAN', 1, price=9)
        assertInventoryMatchesLedger(self)

    def settled(self):
        self.load(10, cost=10)
        order = van.create_unloading_request(self.rep, [{'product_id': self.w.product.id, 'sound': 10}], self.rep_user)
        line = order.lines.get()
        van.receive_unloading(order, {line.id: ('7', '0')}, self.w.admin)                # 3 missing, still in the van
        return line, self.shortage('VAN', 3, price=15, settle=[line.pk])

    def test_settles_an_unloading_count_shortage(self):
        from apps.tenant.invoicing.rep_shortage import open_shortages
        line, inv = self.settled()
        line.refresh_from_db()
        self.assertEqual(line.shortage_invoice, inv)
        self.assertEqual(list(open_shortages(self.rep)), [])                             # settled: gone
        assertInventoryMatchesLedger(self)

    def test_cancel_puts_everything_back(self):
        from apps.tenant.invoicing.rep_shortage import open_shortages
        from apps.tenant.services.invoice_service import cancel_invoice
        line, inv = self.settled()
        box = self.box()
        cancel_invoice(inv.id, user=self.w.admin)
        line.refresh_from_db()
        self.assertIsNone(line.shortage_invoice)
        self.assertEqual([l.pk for l in open_shortages(self.rep)], [line.pk])            # open again
        self.assertEqual(self.in_van(), D('3'))                                          # back in the same store
        self.assertEqual(box - self.box(), D('45'))                                      # out of the rep's box
        assertInventoryMatchesLedger(self)

    def test_cancel_refused_once_handed_over(self):
        from apps.tenant.accounting.models import Treasury
        from apps.tenant.services.invoice_service import cancel_invoice
        self.load(5, cost=10)
        inv = self.shortage('VAN', 2, price=15)
        main = Treasury.objects.exclude(pk=self.rep.treasury_id).first()
        van.post_handover(self.rep, 30, self.w.admin, treasury=main)
        with self.assertRaisesMessage(ValueError, 'فلوسها مش في خزنة المندوب'):
            cancel_invoice(inv.id, user=self.w.admin)
        assertInventoryMatchesLedger(self)

    def test_screen_needs_its_permission(self):
        from django.urls import reverse
        from apps.tenant.core.tests.factories import login, make_user
        self.load(5, cost=10)
        url = reverse('invoicing:rep_shortage_invoice')
        login(self.client, make_user('plain_clerk', role='CASHIER', branch=self.w.branch))
        self.assertEqual(self.client.get(url).status_code, 302)
        login(self.client, self.w.admin)
        r = self.client.get(url, {'rep': self.rep.id, 'source': 'VAN'})
        self.assertEqual([row['qty'] for row in r.context['rows']], [D('5')])
        r = self.client.post(url, {'rep': self.rep.id, 'source': 'VAN', 'product_id': [self.w.product.id],
                                   'qty': ['2'], 'price': ['15']})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.in_van(), D('3'))
        assertInventoryMatchesLedger(self)


class CancelAfterHandOverTests(VanBase):
    """A cash invoice of the rep is not cancelled once he handed cash over after it — whatever his box holds now."""

    def test_shortage_handover_then_a_sale_still_refuses(self):
        from apps.tenant.accounting.models import Treasury
        from apps.tenant.invoicing.rep_shortage import create_shortage_invoice
        from apps.tenant.services.invoice_service import cancel_invoice
        self.load(30, cost=10)
        inv = create_shortage_invoice(self.rep, 'VAN', [{'product_id': self.w.product.id, 'qty': 5, 'price': 15}],
                                      self.w.admin)                                        # 75
        main = Treasury.objects.exclude(pk=self.rep.treasury_id).first()
        van.post_handover(self.rep, 75, self.w.admin, treasury=main)
        van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 20}])   # 200 back in the box
        self.assertGreaterEqual(van.cash_balance(self.rep), D('200'))
        with self.assertRaisesMessage(ValueError, 'اتعمل توريد بعدها'):
            cancel_invoice(inv.id, user=self.w.admin)
        inv.refresh_from_db()
        self.assertEqual(inv.status, 'POSTED')
        assertInventoryMatchesLedger(self)

    def test_the_rep_own_cancel_uses_the_same_rule(self):
        from apps.tenant.accounting.models import Treasury
        from apps.tenant.core.tests.factories import system_settings
        system_settings(rep_allow_cancel_invoice=True)
        self.load(30, cost=10)
        first = van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 5}])
        main = Treasury.objects.exclude(pk=self.rep.treasury_id).first()
        van.post_handover(self.rep, 10, self.w.admin, treasury=main)
        van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 20}])   # refills the box
        with self.assertRaisesMessage(ValidationError, 'ورّدت فلوس بعدها'):
            van.rep_cancel(self.rep, self.rep_user, first, 'غلط')
        later = van.rep_sale(self.rep, self.rep_user, [{'product_id': self.w.product.id, 'qty': 1}])
        van.rep_cancel(self.rep, self.rep_user, later, 'غلط')                              # no hand-over since
        later.refresh_from_db()
        self.assertEqual(later.status, 'CANCELLED')
        assertInventoryMatchesLedger(self)
