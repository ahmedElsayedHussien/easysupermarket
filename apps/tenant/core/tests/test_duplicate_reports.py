"""التقارير المكررة بقت نسخة واحدة: تقييم المخزون والصلاحية في التقارير (العناوين القديمة بتحوّل عليها)، وتقرير
ورديتي في نقطة البيع من نفس حسبة ملخص الوردية."""
import datetime
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, build_world, login, make_bank_account,
                                              make_invoice, system_settings)


class InventoryReportsAreOneTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        login(self.client, self.w.admin)

    def test_the_old_addresses_lead_to_the_reports(self):
        r = self.client.get('/inventory/valuation-report/', {'search_query': 'أرز'})
        self.assertRedirects(r, reverse('core:report_inventory_valuation') + '?search_query=%D8%A3%D8%B1%D8%B2',
                             fetch_redirect_response=False)
        r = self.client.get('/inventory/expiry-report/')
        self.assertRedirects(r, reverse('core:report_product_expiry'), fetch_redirect_response=False)
        page = self.client.get(reverse('inventory:dashboard')).content.decode()
        self.assertIn(reverse('core:report_inventory_valuation'), page)
        self.assertNotIn('/inventory/valuation-report/', page)

    def test_the_expiry_report_defaults_to_the_warning_days(self):
        from apps.tenant.inventory.models import InventoryBatch
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 5, 4)], payment_type='CREDIT')
        InventoryBatch.objects.filter(product=self.w.product).update(
            expiry_date=timezone.localdate() + datetime.timedelta(days=20))
        system_settings(expiry_warning_days=10)
        r = self.client.get(reverse('core:report_product_expiry'))
        self.assertEqual((r.context['days'], len(r.context['batches'])), (10, 0))
        system_settings(expiry_warning_days=25)
        self.assertEqual(len(self.client.get(reverse('core:report_product_expiry')).context['batches']), 1)
        self.assertEqual(len(self.client.get(reverse('core:report_product_expiry'), {'days': '15'})
                             .context['batches']), 0)
        assertInventoryMatchesLedger(self)


class MyShiftReportTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.bank = make_bank_account('ماكينة فيزا')

    def test_the_cashier_sees_the_shift_summarys_figures(self):
        from apps.tenant.invoicing.models import POSSession
        from apps.tenant.invoicing.shift_services import shift_cash_summary
        login(self.client, self.w.admin)
        make_invoice(self.w, 'PURCHASE', lines=[(self.w.product, 50, 4)], payment_type='CREDIT')
        s = POSSession.objects.create(branch=self.w.branch, treasury=self.w.treasury, user=self.w.admin)
        sale = make_invoice(self.w, lines=[(self.w.product, 10, 10)], pos_session=s)                  # cash 100
        make_invoice(self.w, lines=[(self.w.product, 5, 10)], pos_session=s, payment_type='CARD',
                     bank_account=self.bank)                                                         # card 50
        make_invoice(self.w, 'RETURN_SALE', lines=[(self.w.product, 2, 10)], pos_session=s,
                     parent_invoice=sale)                                                            # cash −20
        r = self.client.get(reverse('invoicing:shift_report'))
        summary = shift_cash_summary(s)
        self.assertEqual(r.context['session_obj'], s)
        self.assertEqual(r.context['cash_net'], D('80'))           # the old report counted the refund as +20
        self.assertEqual(r.context['summary']['total_card_sales'], D('50'))
        self.assertEqual(r.context['summary']['net_sales_amount'], D('130'))
        self.assertEqual(r.context['summary']['expected_balance'], summary['expected_balance'])
        assertInventoryMatchesLedger(self)

    def test_without_a_shift(self):
        login(self.client, self.w.admin)
        self.assertContains(self.client.get(reverse('invoicing:shift_report')), 'مفيش وردية ليك لسه')
