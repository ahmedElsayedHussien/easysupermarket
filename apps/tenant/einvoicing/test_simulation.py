"""Simulation mode of the e-invoice: the whole cycle runs locally, the documents reviewed as the ETA would — and no
HTTP request ever leaves the program."""
import datetime
from decimal import Decimal as D
from unittest import mock

from django.urls import reverse

from apps.tenant.core.tests.factories import login, make_invoice, make_partner
from apps.tenant.einvoicing import simulator
from apps.tenant.einvoicing.models import EInvoiceLog, TaxIntegrationSettings
from apps.tenant.einvoicing.tests import ETATestBase
from apps.tenant.invoicing.models import Invoice


class SimulationTests(ETATestBase):

    def setUp(self):
        super().setUp()
        TaxIntegrationSettings.objects.filter(id=1).update(mode=TaxIntegrationSettings.SIMULATION)
        # any HTTP call (requests: post / get / put … all go through Session.request) is a failure here
        self.http = mock.patch('requests.sessions.Session.request', side_effect=AssertionError('HTTP!')).start()
        self.addCleanup(mock.patch.stopall)
        login(self.client, self.w.admin)

    def tearDown(self):
        self.assertFalse(self.http.called, 'an HTTP request left the program in the simulation')
        super().tearDown()

    # ---------------------------------------------------------------- helpers
    def post(self, name, log=None, data=None):
        url = reverse(f'einvoicing:{name}', args=[log.id] if log is not None else [])
        return self.client.post(url, data or {}, follow=True)

    def approve(self, invoice):
        log = EInvoiceLog.objects.get(invoice=invoice)
        self.post('approve_invoice', log)
        log.refresh_from_db()
        return log

    def send(self, invoice):
        log = self.approve(invoice)
        self.assertEqual(log.status, 'SIGNED')
        self.post('confirm_eta_submission', log)
        log.refresh_from_db()
        return log

    def step(self, log, name):
        return next(s for s in log.eta_response['details']['validationSteps'] if s['name'] == name)

    # ---------------------------------------------------------------- the cycle
    def test_a_sound_invoice_is_valid(self):
        inv = make_invoice(self.w, lines=[(self.w.product, 2, 10, 14), (self.w.product2, 1, 30, 14)])
        log = self.approve(inv)
        self.assertEqual(log.status, 'SIGNED')                    # no Local Signer
        self.assertTrue(log.simulated)
        self.assertNotIn('signatures', log.signed_payload)
        self.post('confirm_eta_submission', log)
        log.refresh_from_db()
        self.assertEqual(log.status, 'VALID', log.eta_response)
        self.assertTrue(log.uuid.startswith('SIM-'))
        self.assertTrue(log.submission_id.startswith('SIM-'))
        self.assertEqual([s['name'] for s in log.eta_response['details']['validationSteps']], list(simulator.STEPS))
        self.assertTrue(all(s['status'] == 'Valid' for s in log.eta_response['details']['validationSteps']))
        r = self.client.get(reverse('einvoicing:invoice_history'))
        self.assertContains(r, TaxIntegrationSettings.SIMULATION_BANNER)
        self.assertContains(r, 'محاكاة')

    def test_a_number_changed_by_hand_is_invalid_in_the_calculations(self):
        inv = make_invoice(self.w, lines=[(self.w.product, 2, 10, 14)])
        log = self.approve(inv)
        doc = log.signed_payload
        doc['invoiceLines'][0]['netTotal'] = doc['invoiceLines'][0]['netTotal'] + 1
        log.signed_payload = doc
        log.save(update_fields=['signed_payload'])
        self.post('confirm_eta_submission', log)
        log.refresh_from_db()
        self.assertEqual(log.status, 'INVALID')
        self.assertEqual(self.step(log, simulator.SIMPLE)['status'], 'Invalid')
        self.assertEqual(self.step(log, simulator.CODE)['status'], 'Valid')
        self.assertTrue(any(e.startswith(simulator.SIMPLE) for e in log.eta_response['errors']))

    def test_a_return_beyond_the_original_is_invalid_in_the_reference(self):
        sale = make_invoice(self.w, lines=[(self.w.product, 3, 10, 14)])
        self.assertEqual(self.send(sale).status, 'VALID')
        first = make_invoice(self.w, 'RETURN_SALE', lines=[(self.w.product, 2, 10, 14)], parent_invoice=sale)
        self.assertEqual(self.send(first).status, 'VALID')
        # 2 more: the original had 3, 2 already given back
        from apps.tenant.core.tests.factories import _fund_for
        _fund_for(self.w.treasury, D('100'))                  # the cash refund needs the cash
        second = make_invoice(self.w, 'RETURN_SALE', lines=[(self.w.product, 2, 10, 14)], parent_invoice=sale)
        log = self.send(second)
        self.assertEqual(log.status, 'INVALID')
        self.assertEqual(self.step(log, simulator.REFERENCE)['status'], 'Invalid')
        self.assertEqual(self.step(log, simulator.SIMPLE)['status'], 'Valid')

    def test_a_person_over_the_threshold_without_national_id_is_invalid(self):
        inv = make_invoice(self.w, lines=[(self.w.product, 10, 10, 14)])
        log = self.approve(inv)                         # the builder passes it (the threshold is high now) …
        TaxIntegrationSettings.objects.filter(id=1).update(receiver_id_threshold=D('100'))
        self.post('confirm_eta_submission', log)        # … the simulation reviews it on its own
        log.refresh_from_db()
        self.assertEqual(log.status, 'INVALID')
        self.assertEqual(self.step(log, simulator.NATIONAL_ID)['status'], 'Invalid')

    def test_a_person_is_sent_with_the_real_national_id_not_the_encrypted_one(self):
        from django.db import connection
        person = make_partner('منى سمير', 'CUSTOMER', national_id='29001011234567')
        with connection.cursor() as cur:                  # encrypted in the database (core.crypto)
            cur.execute('SELECT national_id FROM partners_partner WHERE id = %s', [person.pk])
            self.assertNotIn('29001011234567', cur.fetchone()[0])
        TaxIntegrationSettings.objects.filter(id=1).update(receiver_id_threshold=D('100'))
        inv = make_invoice(self.w, lines=[(self.w.product, 10, 10, 14)], partner=person)
        log = self.send(inv)
        self.assertEqual(log.signed_payload['receiver']['id'], '29001011234567')
        self.assertEqual(self.step(log, simulator.NATIONAL_ID)['status'], 'Valid')
        self.assertEqual(log.status, 'VALID', log.eta_response)

    def test_cancel_requested_then_cancelled_then_the_invoice_may_be_cancelled(self):
        from apps.tenant.core.tests.factories import cancel_invoice
        inv = make_invoice(self.w, lines=[(self.w.product, 1, 10, 14)])
        log = self.send(inv)
        with self.assertRaisesMessage(ValueError, EInvoiceLog.HELD_MESSAGE):
            cancel_invoice(inv.id, user=self.w.admin)
        self.post('cancel_eta_document', log, {'reason': 'Wrong buyer details'})
        log.refresh_from_db()
        self.assertEqual(log.status, 'CANCEL_REQUESTED')
        self.post('refresh_eta_status', log)
        log.refresh_from_db()
        self.assertEqual(log.status, 'CANCELLED')
        cancel_invoice(inv.id, user=self.w.admin)
        self.assertEqual(Invoice.objects.get(pk=inv.pk).status, Invoice.CANCELLED)

    def test_refresh_keeps_the_status(self):
        log = self.send(make_invoice(self.w, lines=[(self.w.product, 1, 10, 14)]))
        self.post('refresh_all_eta_status')
        self.post('refresh_eta_status', log)
        log.refresh_from_db()
        self.assertEqual(log.status, 'VALID')

    # ---------------------------------------------------------------- isolation
    def test_the_eta_only_features_are_closed(self):
        r = self.post('sync_eta_documents')
        self.assertContains(r, 'مش متاحة في المحاكاة')
        r = self.client.get(reverse('einvoicing:received_documents') + '?load=1')
        self.assertContains(r, 'مش متاحة في المحاكاة')
        r = self.client.post(reverse('einvoicing:egs_codes'), {'action': 'sync'}, follow=True)
        self.assertContains(r, 'مش متاحة في المحاكاة')
        r = self.client.post(reverse('einvoicing:egs_codes'), {'action': 'request', 'selected': [self.w.product.pk]},
                             follow=True)
        self.assertContains(r, 'مش متاحة في المحاكاة')

    def test_a_real_document_never_enters_the_simulation(self):
        inv = make_invoice(self.w, lines=[(self.w.product, 1, 10, 14)])
        EInvoiceLog.objects.filter(invoice=inv).update(status='SIGNED', signed_payload={'d': 1})
        log = EInvoiceLog.objects.get(invoice=inv)
        r = self.post('confirm_eta_submission', log)
        self.assertContains(r, 'مستند فعلي')
        log.refresh_from_db()
        self.assertEqual((log.status, log.simulated), ('SIGNED', False))
        EInvoiceLog.objects.filter(pk=log.pk).update(status='INVALID', uuid='REAL-1')
        self.post('resend_invoice', log)
        log.refresh_from_db()
        self.assertEqual((log.status, log.uuid), ('INVALID', 'REAL-1'))
        EInvoiceLog.objects.filter(pk=log.pk).update(status='VALID')
        self.post('refresh_eta_status', log)                   # would query the ETA: refused, nothing sent
        self.assertEqual(EInvoiceLog.objects.get(pk=log.pk).status, 'VALID')

    def test_the_vat_close_never_settles_a_simulated_document(self):
        from apps.tenant.accounting.tax_settlement import eta_documents_by_type
        log = self.send(make_invoice(self.w, lines=[(self.w.product, 3, 3.33, 14)]))
        self.assertEqual(log.status, 'VALID')
        ids, by_type = eta_documents_by_type(datetime.date.today())
        self.assertNotIn(log.pk, ids)

    def test_leaving_the_simulation_sends_its_documents_back_to_the_queue(self):
        valid = self.send(make_invoice(self.w, lines=[(self.w.product, 1, 10, 14)]))
        signed = self.approve(make_invoice(self.w, lines=[(self.w.product, 2, 10, 14)]))
        data = {'mode': 'PREPROD', 'enable_einvoicing': 'on', 'client_id': 'cid', 'client_secret': '',
                'taxpayer_activity_code': '4711', 'company_id': '123456789', 'branch_code': '0',
                'governate': 'القاهرة', 'region_city': 'المعادي', 'street': 'شارع 9', 'building_number': '12',
                'wht_subtype': 'W010', 'receiver_id_threshold': '50000', 'max_submission_days': '1'}
        r = self.client.post(reverse('einvoicing:tax_settings'), data, follow=True)
        self.assertContains(r, 'فيه 2 مستند')                    # asked first, with the count
        self.assertTrue(TaxIntegrationSettings.objects.get(id=1).is_simulation)
        self.client.post(reverse('einvoicing:tax_settings'), dict(data, confirm_leave_simulation='on'), follow=True)
        self.assertEqual(TaxIntegrationSettings.objects.get(id=1).mode, 'PREPROD')
        for log in (valid, signed):
            log.refresh_from_db()
            self.assertEqual(log.status, 'WAITING_APPROVAL')
            self.assertFalse(log.simulated)
            self.assertIsNone(log.uuid)
            self.assertIsNone(log.submission_id)
            self.assertIsNone(log.signed_payload)
            self.assertIsNone(log.eta_response)

    def test_the_simulation_needs_no_credentials(self):
        TaxIntegrationSettings.objects.filter(id=1).update(client_id='', client_secret='')
        data = {'mode': 'SIMULATION', 'enable_einvoicing': 'on', 'client_id': '', 'client_secret': '',
                'taxpayer_activity_code': '4711', 'company_id': '123456789', 'branch_code': '0',
                'governate': 'القاهرة', 'region_city': 'المعادي', 'street': 'شارع 9', 'building_number': '12',
                'wht_subtype': 'W010', 'receiver_id_threshold': '50000', 'max_submission_days': '1'}
        r = self.client.post(reverse('einvoicing:tax_settings'), data, follow=True)
        self.assertContains(r, 'تم حفظ')
        r = self.client.post(reverse('einvoicing:tax_settings'), dict(data, mode='PREPROD'), follow=True)
        self.assertContains(r, 'معرف العميل مطلوب')
        self.assertTrue(TaxIntegrationSettings.objects.get(id=1).is_simulation)


class SimulatorRulesTests(ETATestBase):
    """The review on its own, document by document (no view)."""

    def doc(self, **changes):
        from apps.tenant.einvoicing.services import build_invoice_json
        inv = make_invoice(self.w, lines=[(self.w.product, 2, 10, 14)])
        d = build_invoice_json(inv.id)
        d.update(changes)
        return d

    def test_codes(self):
        d = self.doc()
        d['invoiceLines'][0]['taxableItems'][0]['subType'] = 'W001'      # a T4 code on T1
        d['invoiceLines'][0]['unitType'] = 'XYZ'
        d['invoiceLines'][0]['unitValue']['currencySold'] = 'USD'
        d['invoiceLines'][0]['itemCode'] = 'EG-999999999-X'
        errors = ' '.join(e['message'] for e in simulator.check_codes(d))
        for part in ('W001', 'XYZ', 'USD', 'برقم الشركة'):
            self.assertIn(part, errors)

    def test_taxpayer_and_structure(self):
        d = self.doc(receiver={'type': 'B', 'id': '12345', 'name': 'شركة', 'address': {'country': 'EG'}})
        self.assertTrue(simulator.check_taxpayer(d, TaxIntegrationSettings.objects.first()))
        bad = self.doc()
        del bad['totalAmount']
        bad['invoiceLines'][0]['quantity'] = '2'
        targets = [e['target'] for e in simulator.check_structure(bad)]
        self.assertIn('totalAmount', targets)
        self.assertIn('invoiceLines[0].quantity', targets)
        result = simulator.simulate_submission(bad)
        self.assertTrue(result['response']['rejectedDocuments'])
