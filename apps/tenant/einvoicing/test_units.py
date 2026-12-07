"""Unit codes from the official ETA file (data/unit_types.json), and the submission period warning."""
import datetime
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from apps.tenant.core.tests.factories import login, make_invoice
from apps.tenant.einvoicing import services
from apps.tenant.einvoicing.models import EInvoiceLog, TaxIntegrationSettings
from apps.tenant.einvoicing.tests import ETATestBase
from apps.tenant.einvoicing.units import UNKNOWN_UNIT, unit_codes
from apps.tenant.invoicing.models import InvoiceLine


class UnitCodesTests(ETATestBase):

    def test_every_code_of_the_two_maps_is_in_the_official_file(self):
        codes = unit_codes()
        self.assertGreater(len(codes), 100)
        for name, mapping in (('UNIT_TYPES', services.UNIT_TYPES), ('UNIT_NAME_TYPES', services.UNIT_NAME_TYPES)):
            for key, code in mapping.items():
                self.assertIn(code, codes, f'{name}[{key!r}] = {code}')
        self.assertEqual([services.UNIT_NAME_TYPES[n] for n in ('كرتونة', 'كرتون', 'كرتونه', 'متر')],
                         ['CT', 'CT', 'CT', 'M'])
        self.assertEqual((services.UNIT_TYPES['BOX'], services.UNIT_TYPES['METER']), ('BOX', 'M'))

    def test_a_unit_code_must_be_from_the_file(self):
        from apps.tenant.inventory.models import UnitOfMeasure
        with self.assertRaisesMessage(ValidationError, UNKNOWN_UNIT):
            UnitOfMeasure.objects.create(name='صندوق', eta_code='BX')
        self.assertEqual(UnitOfMeasure.objects.create(name='صندوق', eta_code='box').eta_code, 'BOX')
        login(self.client, self.w.admin)
        r = self.client.get(reverse('inventory:uom_create'))
        self.assertContains(r, '<option value="CT">')                   # a list from the file
        r = self.client.post(reverse('inventory:uom_create'), {'name': 'شوال', 'eta_code': 'XYZ'})
        self.assertContains(r, UNKNOWN_UNIT)
        self.assertFalse(UnitOfMeasure.objects.filter(name='شوال').exists())
        self.client.post(reverse('inventory:uom_create'), {'name': 'شوال', 'eta_code': 'BG'})
        self.assertEqual(UnitOfMeasure.objects.get(name='شوال').eta_code, 'BG')

    def test_the_builder_refuses_a_unit_without_a_valid_code(self):
        from apps.tenant.inventory.models import ProductUoM, UnitOfMeasure
        box = UnitOfMeasure.objects.create(name='صندوق كبير', eta_code='BOX')
        puom = ProductUoM.objects.create(product=self.w.product, uom=box, conversion_factor=D('6'))
        inv = make_invoice(self.w, lines=[(self.w.product, 1, 10, 14)])
        InvoiceLine.objects.filter(invoice=inv).update(uom=puom)
        self.assertEqual(services.build_invoice_json(inv.id)['invoiceLines'][0]['unitType'], 'BOX')
        UnitOfMeasure.objects.filter(pk=box.pk).update(eta_code='BX')        # an old code, written before the check
        with self.assertRaises(services.ETAValidationError) as cm:
            services.build_invoice_json(inv.id)
        self.assertIn('وحدة «صندوق كبير» مالهاش كود ضرايب صحيح', ' '.join(cm.exception.errors))


class SubmissionPeriodTests(ETATestBase):

    def late_log(self, days):
        inv = make_invoice(self.w, lines=[(self.w.product, 1, 10, 14)])
        EInvoiceLog.objects.filter(invoice=inv).update(created_at=timezone.now() - datetime.timedelta(days=days))
        return EInvoiceLog.objects.get(invoice=inv)

    def test_a_late_document_is_only_warned_on_approval(self):
        login(self.client, self.w.admin)
        log = self.late_log(3)
        r = self.client.post(reverse('einvoicing:approve_invoice', args=[log.id]), follow=True)
        self.assertContains(r, 'الفاتورة متأخرة عن مدة الإرسال')
        log.refresh_from_db()
        self.assertEqual(log.status, 'PENDING')                          # approved all the same
        TaxIntegrationSettings.objects.filter(id=1).update(max_submission_days=5)
        r = self.client.post(reverse('einvoicing:approve_invoice', args=[self.late_log(3).id]), follow=True)
        self.assertNotContains(r, 'الفاتورة متأخرة عن مدة الإرسال')

    def test_the_simulation_warns_and_accepts_an_old_document(self):
        TaxIntegrationSettings.objects.filter(id=1).update(mode=TaxIntegrationSettings.SIMULATION)
        login(self.client, self.w.admin)
        log = self.late_log(10)                                          # beyond the old 7-day refusal too
        self.client.post(reverse('einvoicing:approve_invoice', args=[log.id]))
        r = self.client.post(reverse('einvoicing:confirm_eta_submission', args=[log.id]), follow=True)
        log.refresh_from_db()
        self.assertEqual(log.status, 'VALID', log.eta_response)
        self.assertEqual(log.eta_response['warnings'], ['الفاتورة متأخرة عن مدة الإرسال — المنظومة ممكن ترفضها'])
        self.assertContains(r, 'الفاتورة متأخرة عن مدة الإرسال')
