"""فاتورة الخدمة: تذكرة الصيانة وعقد الإيجار المحمّلين ضريبة بيطلعوا مستند للفاتورة الإلكترونية (SERVICE / RETURN_SERVICE)
— من غير قيد ولا مخزون، ومش بيتلغوا من شاشة الفواتير."""
from decimal import Decimal as D

from django.core.exceptions import ValidationError

from apps.tenant.core.models import SystemSetting
from apps.tenant.einvoicing.models import EInvoiceLog, TaxIntegrationSettings
from apps.tenant.einvoicing.service_documents import service_product
from apps.tenant.einvoicing.services import ETAValidationError, build_invoice_json
from apps.tenant.einvoicing.tests import ETATestBase
from apps.tenant.invoicing.models import Invoice
from apps.tenant.maintenance.models import MaintenanceTicket, TicketPart
from apps.tenant.rentals.models import Equipment, Rental


def stock_gap():
    """Batches value − ledger 1140 (the base's stock_in books no entry: a document must leave the gap as it is)."""
    from django.db.models import DecimalField, F, Sum
    from apps.tenant.accounting.models import Account
    from apps.tenant.inventory.models import InventoryBatch
    batches = InventoryBatch.objects.aggregate(v=Sum(F('quantity_remaining') * F('unit_cost'),
                                                     output_field=DecimalField(max_digits=20, decimal_places=4)))['v']
    return (batches or D('0')) - Account.objects.get(code='1140').current_balance


class ServiceDocumentBase(ETATestBase):

    def setUp(self):
        super().setUp()
        self.gap = stock_gap()
        for key, code in (('MAINT_LABOR', 'EG-123456789-LABOR'), ('RENT', 'EG-123456789-RENT'),
                          ('RENT_PENALTY', 'EG-123456789-PEN')):
            p = service_product(key)
            p.egs_code = code
            p.save()

    def ticket(self):
        t = MaintenanceTicket.objects.create(branch=self.w.branch, customer=self.w.customer, device_model='موبايل',
                                             issue_description='شاشة', labor_cost=D('100'))
        TicketPart(ticket=t, product=self.w.product, warehouse=self.w.warehouse, quantity=D('2'),
                   selling_price=D('50')).save()
        return MaintenanceTicket.objects.get(pk=t.pk)


class MaintenanceDocumentTests(ServiceDocumentBase):

    def test_delivery_issues_a_service_document_without_entry_or_stock(self):
        sales_before = Invoice.objects.filter(invoice_type=Invoice.SALE).count()
        t = self.ticket()
        t.deliver(self.w.admin, treasury=self.w.treasury)
        t = MaintenanceTicket.objects.get(pk=t.pk)
        inv = t.service_invoice
        self.assertEqual((inv.invoice_type, inv.status, inv.journal_entry_id), (Invoice.SERVICE, Invoice.POSTED, None))
        self.assertEqual((inv.subtotal, inv.tax_amount, inv.total_amount), (D('200'), t.vat_amount, t.grand_total))
        self.assertEqual(Invoice.objects.filter(invoice_type=Invoice.SALE).count(), sales_before)   # not a sale
        self.assertTrue(inv.invoice_number.startswith('SRV-'))
        self.assertTrue(EInvoiceLog.objects.filter(invoice=inv).exists())
        doc = build_invoice_json(inv.id)
        self.assertEqual(doc['documentType'], 'I')
        self.assertEqual([ln['itemCode'] for ln in doc['invoiceLines']],
                         ['EG-123456789-LABOR', self.w.product.egs_code])
        self.check_identities(doc)
        self.assertAlmostEqual(doc['totalAmount'], float(t.grand_total), places=2)
        self.assertEqual(stock_gap(), self.gap)                         # stock and ledger moved together

    def test_the_ticket_links_its_document_and_the_invoice_page_opens(self):
        from django.urls import reverse
        from apps.tenant.core.tests.factories import login
        t = self.ticket()
        t.deliver(self.w.admin, treasury=self.w.treasury)
        inv = MaintenanceTicket.objects.get(pk=t.pk).service_invoice
        login(self.client, self.w.admin)
        resp = self.client.get(reverse('invoicing:invoice_detail', args=[inv.pk]))
        self.assertContains(resp, inv.invoice_number)
        self.assertContains(self.client.get(reverse('maintenance:ticket_detail', args=[t.pk])), inv.invoice_number)

    def test_a_service_without_an_egs_code_is_named(self):
        p = service_product('MAINT_LABOR')
        p.egs_code = ''
        p.save()
        t = self.ticket()
        t.deliver(self.w.admin, treasury=self.w.treasury)
        with self.assertRaises(ETAValidationError) as e:
            build_invoice_json(MaintenanceTicket.objects.get(pk=t.pk).service_invoice_id)
        self.assertIn('مصنعية صيانة', str(e.exception.args))

    def test_revert_cancels_the_document_and_drops_it_from_the_queue(self):
        t = self.ticket()
        t.deliver(self.w.admin, treasury=self.w.treasury)
        inv = MaintenanceTicket.objects.get(pk=t.pk).service_invoice
        MaintenanceTicket.objects.get(pk=t.pk).revert_delivery(self.w.admin, 'غلط')
        inv.refresh_from_db()
        self.assertEqual(inv.status, Invoice.CANCELLED)
        self.assertFalse(EInvoiceLog.objects.filter(invoice=inv).exists())     # never sent: just leaves the queue
        self.assertIsNone(MaintenanceTicket.objects.get(pk=t.pk).service_invoice_id)
        self.assertEqual(stock_gap(), self.gap)

    def test_a_sent_document_blocks_the_revert(self):
        t = self.ticket()
        t.deliver(self.w.admin, treasury=self.w.treasury)
        inv = MaintenanceTicket.objects.get(pk=t.pk).service_invoice
        EInvoiceLog.objects.filter(invoice=inv).update(status='VALID', uuid='U-1')
        with self.assertRaisesMessage(ValidationError, EInvoiceLog.HELD_MESSAGE):
            MaintenanceTicket.objects.get(pk=t.pk).revert_delivery(self.w.admin, 'غلط')
        self.assertEqual(EInvoiceLog.objects.get(invoice=inv).status, 'VALID')
        self.assertEqual(Invoice.objects.get(pk=inv.pk).status, Invoice.POSTED)

    def test_the_invoices_screens_never_cancel_or_repay_it(self):
        from apps.tenant.services.invoice_service import update_invoice_payment_method
        from apps.tenant.core.tests.factories import cancel_invoice
        t = self.ticket()
        t.deliver(self.w.admin, treasury=self.w.treasury)
        inv = MaintenanceTicket.objects.get(pk=t.pk).service_invoice
        with self.assertRaisesMessage(ValueError, 'إلغاء التسليم'):
            cancel_invoice(inv.pk, user=self.w.admin)
        with self.assertRaisesMessage(ValueError, 'إلغاء التسليم'):
            update_invoice_payment_method(inv.pk, 'CASH', treasury_id=self.w.treasury.pk, user=self.w.admin)
        self.assertEqual(Invoice.objects.get(pk=inv.pk).status, Invoice.POSTED)

    def test_with_the_system_off_the_document_is_issued_but_not_queued_nor_one_without_vat(self):
        TaxIntegrationSettings.objects.filter(id=1).update(enable_einvoicing=False)
        t = self.ticket()
        t.deliver(self.w.admin, treasury=self.w.treasury)
        inv = MaintenanceTicket.objects.get(pk=t.pk).service_invoice
        self.assertEqual(inv.status, Invoice.POSTED)                         # the tax document of the VAT charged
        self.assertFalse(EInvoiceLog.objects.filter(invoice=inv).exists())
        TaxIntegrationSettings.objects.filter(id=1).update(enable_einvoicing=True)
        type(self.w.customer).objects.filter(pk=self.w.customer.pk).update(is_taxable=False)   # not taxable: no VAT
        self.w.customer.is_taxable = False
        t = self.ticket()
        t.deliver(self.w.admin, treasury=self.w.treasury)
        inv = MaintenanceTicket.objects.get(pk=t.pk).service_invoice
        self.assertEqual((inv.status, inv.tax_amount, inv.total_amount), (Invoice.POSTED, D('0'), D('200')))
        self.assertFalse(EInvoiceLog.objects.filter(invoice=inv).exists())     # like a sale without tax: never sent
        self.assertEqual(stock_gap(), self.gap)


class RentalDocumentTests(ServiceDocumentBase):

    def rent(self):
        eq = Equipment.objects.create(name='خلاطة', code=f'EQS-{Equipment.objects.count() + 1}', daily_rate=D('100'))
        r = Rental.objects.create(equipment=eq, customer=self.w.customer, days_rented=3,
                                  payment_method=Rental.PAYMENT_CREDIT, created_by=self.w.admin)
        r.post_rental(user=self.w.admin)
        return Rental.objects.get(pk=r.pk)

    def test_the_contract_issues_a_service_document(self):
        r = self.rent()
        inv = r.service_invoice
        self.assertEqual((inv.invoice_type, inv.subtotal, inv.tax_amount), (Invoice.SERVICE, D('300'), D('42')))
        self.assertEqual(inv.total_amount, r.total_with_vat)
        doc = build_invoice_json(inv.id)
        self.assertEqual(doc['invoiceLines'][0]['itemCode'], 'EG-123456789-RENT')
        self.check_identities(doc)

    def test_the_refund_is_a_credit_note_and_the_penalty_a_new_document(self):
        r = self.rent()
        EInvoiceLog.objects.filter(invoice=r.service_invoice).update(status='VALID', uuid='U-RENT')
        r.return_equipment(refund_amount='100', penalty_amount='30', refund_method='none', user=self.w.admin)
        r = Rental.objects.get(pk=r.pk)
        credit = r.refund_invoice
        self.assertEqual((credit.invoice_type, credit.parent_invoice_id, credit.total_amount),
                         (Invoice.RETURN_SERVICE, r.service_invoice_id, D('114')))
        doc = build_invoice_json(credit.id)
        self.assertEqual((doc['documentType'], doc['references']), ('C', ['U-RENT']))
        self.check_identities(doc)
        penalty = r.penalty_invoice
        self.assertEqual((penalty.invoice_type, penalty.total_amount), (Invoice.SERVICE, D('34.20')))
        self.assertTrue(EInvoiceLog.objects.filter(invoice=penalty).exists())

    def test_the_print_shows_the_vat(self):
        from apps.tenant.core.tests.factories import login
        from django.urls import reverse
        r = self.rent()
        login(self.client, self.w.admin)
        resp = self.client.get(reverse('rentals:rental_print', args=[r.pk]))
        self.assertContains(resp, 'الإجمالي شامل الضريبة')
        self.assertContains(resp, '342')
        resp = self.client.get(reverse('rentals:rental_detail', args=[r.pk]))
        self.assertContains(resp, r.service_invoice.invoice_number)


class ServiceVatDeclarationTests(ServiceDocumentBase):
    """The service documents in the VAT close (a credit note negative) and in the tax report."""

    def rent(self, rate='500', days=2):
        eq = Equipment.objects.create(name='مولد', code=f'EQT-{Equipment.objects.count() + 1}', daily_rate=D(rate))
        r = Rental.objects.create(equipment=eq, customer=self.w.customer, days_rented=days,
                                  payment_method=Rental.PAYMENT_CREDIT, created_by=self.w.admin)
        r.post_rental(user=self.w.admin)
        return Rental.objects.get(pk=r.pk)

    def accept(self, inv):
        log = EInvoiceLog.objects.get(invoice=inv)
        log.record_eta_totals(build_invoice_json(inv.id))
        EInvoiceLog.objects.filter(pk=log.pk).update(status='VALID', uuid=f'U-{inv.pk}')

    def test_the_close_declares_the_service_document_less_its_credit_note(self):
        import datetime
        from apps.tenant.accounting.tax_settlement import close_vat
        from apps.tenant.accounting.models import TaxType
        TaxType.objects.filter(code='VAT').update(rate=D('10'))               # the tax types' rate
        r = self.rent()                                                        # 1000 + 100 VAT
        self.accept(r.service_invoice)
        r.return_equipment(refund_amount='300', refund_method='none', user=self.w.admin)   # credit note: 30 VAT
        credit = Rental.objects.get(pk=r.pk).refund_invoice
        self.assertEqual((credit.invoice_type, credit.tax_amount), (Invoice.RETURN_SERVICE, D('30')))
        self.accept(credit)
        from django.urls import reverse
        from apps.tenant.core.tests.factories import login
        login(self.client, self.w.admin)
        ctx = self.client.get(reverse('core:report_einvoicing')).context       # the accepted documents, signed
        self.assertEqual(ctx['total_vat'], D('70'))
        t = close_vat(datetime.date.today())
        self.assertEqual((t.eta_output_vat, t.output_vat, t.rounding_adjustment), (D('70'), D('70'), D('0')))

    def test_the_report_output_vat_is_the_output_vat_account_movement(self):
        import datetime
        from django.db.models import Sum
        from django.urls import reverse
        from apps.tenant.accounting.models import JournalItem
        from apps.tenant.core.tests.factories import account, login, make_invoice
        today = datetime.date.today()
        make_invoice(self.w, lines=[(self.w.product, 2, D('10'), 14)])        # a sale: 2.80
        t = self.ticket()
        t.deliver(self.w.admin, treasury=self.w.treasury)                       # 28
        r = self.rent()                                                        # 140
        r.return_equipment(refund_amount='200', penalty_amount='50', refund_method='none', user=self.w.admin)
        login(self.client, self.w.admin)
        ctx = self.client.get(reverse('core:report_taxes'),
                              {'start_date': today.isoformat(), 'end_date': today.isoformat()}).context
        agg = JournalItem.objects.filter(account=account('2130'), entry__status='POSTED',
                                         entry__date=today).aggregate(c=Sum('credit'), d=Sum('debit'))
        self.assertEqual(ctx['net_output_tax'], (agg['c'] or D('0')) - (agg['d'] or D('0')))
        self.assertEqual(ctx['services_tax'], D('28') + D('140') - D('28') + D('7'))   # ticket + rent − refund + penalty
        self.assertContains(self.client.get(reverse('core:report_taxes')), 'ضريبة الخدمات (صيانة وإيجار)')
