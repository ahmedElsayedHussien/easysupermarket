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

    def test_sent_by_default(self):
        from apps.tenant.einvoicing.models import EInvoiceLog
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
