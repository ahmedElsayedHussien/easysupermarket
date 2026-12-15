"""فواتير الخدمة (الصيانة والإيجار) في التسويات زي فواتير البيع — والمرتجع بيقفل على فاتورته والزيادة تحت الحساب؛ وفرع شيك
الدفع = فرع حساب البنك المسحوب منه. دايمًا: المفتوح − تحت الحساب + خارج الفواتير = رصيد الكشف."""
import datetime
import importlib
from decimal import Decimal as D

from django.apps import apps as django_apps
from django.core.exceptions import ValidationError
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from apps.tenant.accounting.allocation_services import (aging, allocate, annotate_settlement, invoice_state,
                                                       unallocate, unallocated_sources)
from apps.tenant.accounting.models import Cheque, ChequeType, DocumentAllocation, JournalEntry
from apps.tenant.core.tests.factories import (assertInventoryMatchesLedger, login, make_bank_account, make_branch,
                                              make_partner, make_user)
from apps.tenant.invoicing.models import Invoice
from apps.tenant.maintenance.models import MaintenanceTicket
from apps.tenant.rentals.models import Equipment, Rental

from .test_settlements import Base

TODAY = timezone.localdate()


class ServiceBase(Base):
    def setUp(self):
        self.c = make_partner('عميل الخدمات', is_taxable=True, payment_terms_days=30)

    def ticket(self, labor='438.60', method=MaintenanceTicket.PAYMENT_CREDIT, **kw):
        """438.60 + 14% = 500"""
        t = MaintenanceTicket.objects.create(branch=self.w.branch, customer=self.c, device_model='موبايل',
                                             issue_description='شاشة', labor_cost=D(labor))
        t = MaintenanceTicket.objects.get(pk=t.pk)
        t.deliver(self.w.admin, payment_method=method, **kw)
        return MaintenanceTicket.objects.get(pk=t.pk)

    def rental(self, rate='263.16', method=Rental.PAYMENT_CREDIT, **kw):
        """263.16 + 14% = 300"""
        eq = Equipment.objects.create(name='خلاطة', code=f'EQV-{Equipment.objects.count() + 1}', daily_rate=D(rate))
        r = Rental.objects.create(equipment=eq, customer=self.c, days_rented=1, payment_method=method,
                                  created_by=self.w.admin, **kw)
        r.post_rental(user=self.w.admin)
        return Rental.objects.get(pk=r.pk)

    def report(self, d1, *measures, dataset='open_invoices', **kw):
        from apps.tenant.advanced_reports.engine.definition import Selection
        from apps.tenant.advanced_reports.engine.query import run
        request = RequestFactory().get('/')
        request.user, request.session = self.w.admin, {}
        return run(Selection(dataset, d1=d1, measures=list(measures), period='today',
                             filters={'partner': [str(self.c.pk)]}, **kw), request).rows


class ServiceInvoicesSettle(ServiceBase):

    def test_a_ticket_and_a_rental_are_settled_by_one_voucher(self):
        t, r = self.ticket(), self.rental()
        a, b = t.service_invoice, r.service_invoice
        self.assertEqual((a.total_amount, b.total_amount), (D('500'), D('300')))
        due = TODAY + datetime.timedelta(days=30)                       # the customer's terms, filled at issue
        self.assertEqual((a.due_date, b.due_date), (due, due))
        self.assertEqual(self.open_map(), {a.pk: D('500'), b.pk: D('300')})
        self.assertEqual((self.data()['on_account'], self.data()['not_on_invoices']), (D('0'), D('0')))
        self.assertBalanced()
        # every reading: the report, the due schedule, the aging, the customer's invoices page
        rows = self.report('invoice', 'outstanding')
        self.assertEqual({x['keys'][0][1]: x['values']['outstanding'] for x in rows}, {a.pk: D('500'), b.pk: D('300')})
        from apps.tenant.advanced_reports.engine.query import run
        from apps.tenant.advanced_reports.engine.registry import PRESETS
        request = RequestFactory().get('/')
        request.user, request.session = self.w.admin, {}
        sel = PRESETS['due_schedule_customers'].selection.replace(year=due.year)
        cells = [(x['keys'][1][1], x['values']['outstanding']) for x in run(sel, request).rows
                 if x['keys'][0][1] == self.c.pk]
        self.assertEqual(cells, [(due.month, D('800'))])
        self.assertEqual([x['open_total'] for x in aging([self.c], 'SALE')], [D('800')])
        login(self.client, self.w.admin)
        page = self.client.get(reverse('partners:partner_invoices_statement', args=[self.c.pk]))
        self.assertContains(page, a.invoice_number)
        self.assertContains(page, b.invoice_number)

        v = self.receipt(800)
        self.assertEqual(self.data()['on_account'], D('800'))
        self.assertBalanced()
        self.client.post(reverse('accounting:settle', args=['voucher', v.pk]),
                         {f'alloc_{a.pk}': '500', f'alloc_{b.pk}': '300'})
        self.assertEqual((self.open_map(), self.data()['on_account']), ({}, D('0')))
        self.assertEqual(annotate_settlement(Invoice.objects.filter(pk=a.pk)).get().s_status, 'FULL')
        self.assertBalanced()
        self.assertContains(self.client.get(reverse('invoicing:invoice_detail', args=[a.pk])), v.voucher_number)
        rows = self.report('side', 'amount', dataset='settlements')
        self.assertEqual([(x['keys'][0][1], x['values']['amount']) for x in rows], [('SALE', D('800'))])

        # cancelling the delivery is refused until its settlement is undone — and nothing moved
        entries = JournalEntry.objects.count()
        with self.assertRaisesMessage(ValidationError, f'الفاتورة عليها تسويات: سند {v.voucher_number} بـ 500'):
            t.revert_delivery(self.w.admin, 'غلط')
        self.assertEqual(JournalEntry.objects.count(), entries)
        self.assertEqual(MaintenanceTicket.objects.get(pk=t.pk).status, MaintenanceTicket.STATUS_DELIVERED)
        unallocate(v, a, None, self.w.admin, reason='التذكرة هتتلغي')
        MaintenanceTicket.objects.get(pk=t.pk).revert_delivery(self.w.admin, 'غلط')
        self.assertEqual(Invoice.objects.get(pk=a.pk).status, Invoice.CANCELLED)
        self.assertEqual((self.open_map(), self.data()['on_account']), ({}, D('500')))
        self.assertBalanced()
        # the contract's document is guarded by the same cancel path
        from apps.tenant.einvoicing.service_documents import cancel
        with self.assertRaisesMessage(ValidationError, 'الفاتورة عليها تسويات'):
            cancel(Invoice.objects.get(pk=b.pk))
        assertInventoryMatchesLedger(self)

    def test_a_split_ticket_owes_its_credit_part_only(self):
        t = self.ticket(method=MaintenanceTicket.PAYMENT_SPLIT, paid_amount='200', treasury=self.w.treasury)
        inv = t.service_invoice
        self.assertEqual((inv.payment_type, inv.paid_cash, inv.paid_credit), ('SPLIT', D('200'), D('300')))
        self.assertEqual(inv.due_date, TODAY + datetime.timedelta(days=30))
        self.assertEqual(self.open_map(), {inv.pk: D('300')})
        self.assertBalanced()
        cash = self.ticket(method=MaintenanceTicket.PAYMENT_CASH, treasury=self.w.treasury).service_invoice
        self.assertIsNone(cash.due_date)                                # nothing on account: no due date
        self.assertIsNone(invoice_state(cash))
        self.assertBalanced()
        assertInventoryMatchesLedger(self)

    def test_a_refund_closes_on_its_contract_and_the_excess_is_on_account(self):
        r = self.rental()
        inv = r.service_invoice
        v = self.receipt(250)
        allocate(v, {inv.pk: D('250')}, self.w.admin)                   # 50 left
        r.return_equipment(refund_amount='100', refund_method='account_balance', user=self.w.admin)
        credit = Rental.objects.get(pk=r.pk).refund_invoice
        self.assertEqual((credit.total_amount, credit.closed_on_parent), (D('114'), D('50')))
        self.assertEqual((self.open_map(), self.data()['on_account']), ({}, D('64')))
        self.assertEqual([(d['type'], d['source'].pk, d['unallocated']) for d in unallocated_sources('SALE')],
                         [('return', credit.pk, D('64'))])
        self.assertBalanced()
        t = self.ticket().service_invoice
        login(self.client, self.w.admin)
        self.assertContains(self.client.get(reverse('invoicing:invoice_detail', args=[credit.pk])), 'id="settleBox"')
        self.client.post(reverse('accounting:settle', args=['return', credit.pk]), {f'alloc_{t.pk}': '64'})
        self.assertEqual(DocumentAllocation.objects.get(source_invoice=credit).amount, D('64'))
        self.assertEqual((self.open_map(), self.data()['on_account']), ({t.pk: D('436')}, D('0')))
        self.assertBalanced()
        rows = self.report('source_type', 'amount', dataset='settlements')
        self.assertIn('مرتجع خدمة', [x['keys'][0][2] for x in rows])
        assertInventoryMatchesLedger(self)

    def test_a_cash_contract_leaves_nothing_false_on_the_account(self):
        # refunded on account: all of it is «تحت الحساب»
        r = self.rental(method=Rental.PAYMENT_CASH, treasury=self.w.treasury)
        r.return_equipment(refund_amount='100', refund_method='account_balance', user=self.w.admin)
        self.assertEqual((self.open_map(), self.data()['on_account']), ({}, D('114')))
        self.assertBalanced()
        # refunded in cash with a penalty: both documents are paid, only the net moved
        r = self.rental(method=Rental.PAYMENT_CASH, treasury=self.w.treasury)
        r.return_equipment(refund_amount='100', penalty_amount='30', refund_method='cash', treasury=self.w.treasury,
                           user=self.w.admin)
        r = Rental.objects.get(pk=r.pk)
        self.assertEqual((r.refund_invoice.payment_type, r.penalty_invoice.payment_type), ('CASH', 'CASH'))
        self.assertEqual((self.open_map(), self.data()['on_account'], self.data()['not_on_invoices']),
                         ({}, D('114'), D('0')))
        self.assertBalanced()
        # a penalty left on the account is an open invoice with its due date
        r = self.rental(method=Rental.PAYMENT_CASH, treasury=self.w.treasury)
        r.return_equipment(penalty_amount='30', refund_method='none', user=self.w.admin)
        penalty = Rental.objects.get(pk=r.pk).penalty_invoice
        self.assertEqual(self.open_map(), {penalty.pk: D('34.20')})
        self.assertEqual(penalty.due_date, TODAY + datetime.timedelta(days=30))
        self.assertBalanced()
        assertInventoryMatchesLedger(self)

    def test_the_migration_completes_the_old_documents(self):
        split = self.ticket(method=MaintenanceTicket.PAYMENT_SPLIT, paid_amount='200', treasury=self.w.treasury)
        r = self.rental()
        r.return_equipment(refund_amount='100', refund_method='none', user=self.w.admin)
        cash = self.rental(method=Rental.PAYMENT_CASH, treasury=self.w.treasury)
        cash.return_equipment(refund_amount='100', refund_method='cash', treasury=self.w.treasury, user=self.w.admin)
        r, cash = Rental.objects.get(pk=r.pk), Rental.objects.get(pk=cash.pk)
        mine = Invoice.objects.filter(partner=self.c)
        fields = ('pk', 'payment_type', 'paid_cash', 'paid_credit', 'due_date', 'closed_on_parent')
        want = list(mine.order_by('pk').values_list(*fields))
        mine.update(paid_cash=0, paid_credit=0, due_date=None, closed_on_parent=0)        # as they were written before
        Invoice.objects.filter(pk=cash.refund_invoice_id).update(payment_type='CREDIT')
        module = importlib.import_module('apps.tenant.invoicing.migrations.0068_settle_service_invoices')
        module.fill(django_apps, None)
        self.assertEqual(list(mine.order_by('pk').values_list(*fields)), want)
        self.assertEqual(self.open_map(), {split.service_invoice_id: D('300'), r.service_invoice_id: D('186')})
        self.assertBalanced()
        assertInventoryMatchesLedger(self)


class EveryCustomerGetsAServiceInvoice(ServiceBase):
    """فاتورة خدمة لأي عميل — خاضع أو لأ، بضريبة أو من غير؛ ورقة بس: القيد من التذكرة أو العقد."""

    def setUp(self):
        self.c = make_partner('عميل مش خاضع', is_taxable=False, payment_terms_days=30)
        from apps.tenant.einvoicing.models import TaxIntegrationSettings
        TaxIntegrationSettings.objects.update_or_create(id=1, defaults=dict(
            client_id='cid', client_secret='sec', company_id='123456789', taxpayer_activity_code='4711',
            enable_einvoicing=True))

    def trial(self):
        from django.db.models import Sum
        from apps.tenant.accounting.models import JournalItem
        return {r['account__code']: (r['d'], r['c']) for r in
                JournalItem.objects.filter(entry__status='POSTED').order_by().values('account__code')
                .annotate(d=Sum('debit'), c=Sum('credit'))}

    def part_ticket(self):
        """a ticket of one exempt part only (the customer may be «خاضع»)"""
        from apps.tenant.core.tests.factories import make_invoice, make_product
        from apps.tenant.maintenance.models import TicketPart
        p = make_product(self.w.product.category,
                         'قطعة معفاة', is_taxable=False)
        make_invoice(self.w, invoice_type='PURCHASE', lines=[(p, 5, 10)], payment_type='CREDIT')
        t = MaintenanceTicket.objects.create(branch=self.w.branch, customer=self.c, device_model='موبايل',
                                             issue_description='شاشة', labor_cost=D('0'))
        TicketPart(ticket=t, product=p, warehouse=self.w.warehouse, quantity=D('2'), selling_price=D('50')).save()
        t = MaintenanceTicket.objects.get(pk=t.pk)
        t.deliver(self.w.admin, payment_method=MaintenanceTicket.PAYMENT_CREDIT)
        return MaintenanceTicket.objects.get(pk=t.pk)

    def schedule(self):
        from apps.tenant.advanced_reports.engine.query import run
        from apps.tenant.advanced_reports.engine.registry import PRESETS
        request = RequestFactory().get('/')
        request.user, request.session = self.w.admin, {}
        due = TODAY + datetime.timedelta(days=30)
        sel = PRESETS['due_schedule_customers'].selection.replace(year=due.year)
        return [(x['keys'][1][1], x['values']['outstanding']) for x in run(sel, request).rows
                if x['keys'][0][1] == self.c.pk], due

    def test_a_customer_not_taxable_is_settled_too(self):
        from apps.tenant.einvoicing.models import EInvoiceLog
        t, r = self.ticket('400'), self.rental('200')
        a, b = t.service_invoice, r.service_invoice
        self.assertEqual([(i.tax_amount, i.total_amount, i.journal_entry_id) for i in (a, b)],
                         [(D('0'), D('400'), None), (D('0'), D('200'), None)])
        cells, due = self.schedule()
        self.assertEqual((a.due_date, b.due_date, cells), (due, due, [(due.month, D('600'))]))
        self.assertFalse(EInvoiceLog.objects.filter(invoice__in=[a, b]).exists())     # no tax: like a sale to him
        self.assertEqual((self.data()['on_account'], self.data()['not_on_invoices']), (D('0'), D('0')))
        self.assertBalanced()
        v = self.receipt(600)
        allocate(v, {a.pk: D('400'), b.pk: D('200')}, self.w.admin)
        self.assertEqual((self.open_map(), self.data()['on_account']), ({}, D('0')))
        self.assertBalanced()
        with self.assertRaisesMessage(ValidationError, 'الفاتورة عليها تسويات'):
            t.revert_delivery(self.w.admin, 'غلط')
        r.return_equipment(refund_amount='50', refund_method='account_balance', user=self.w.admin)
        self.assertEqual(self.data()['on_account'], D('50'))            # the contract is settled: all on account
        self.assertBalanced()
        assertInventoryMatchesLedger(self)

    def test_a_taxable_customer_s_exempt_service(self):
        from apps.tenant.einvoicing.models import EInvoiceLog
        self.c = make_partner('عميل خاضع', is_taxable=True, payment_terms_days=30)
        inv = self.part_ticket().service_invoice
        self.assertEqual((inv.tax_amount, inv.total_amount), (D('0'), D('100')))
        self.assertFalse(EInvoiceLog.objects.filter(invoice=inv).exists())
        self.assertEqual(self.open_map(), {inv.pk: D('100')})
        self.assertEqual(self.data()['not_on_invoices'], D('0'))
        self.assertBalanced()
        taxed = self.ticket().service_invoice                           # with tax: queued like a sale
        self.assertTrue(EInvoiceLog.objects.filter(invoice=taxed).exists())
        assertInventoryMatchesLedger(self)

    def test_the_document_never_moves_the_trial_balance(self):
        from apps.tenant.maintenance.models import issue_ticket_document
        t = self.ticket('400')
        items = {(i.account_id, i.debit, i.credit) for i in t.journal_entry.items.all()}
        from apps.tenant.core.tests.factories import account
        self.assertEqual(items, {(self.c.receivable_account_id, D('400'), D('0')), (account('4300').pk, D('0'), D('400'))})
        before, entries = self.trial(), JournalEntry.objects.count()
        doc = issue_ticket_document(t)                                  # the paper alone
        self.assertEqual((doc.total_amount, doc.journal_entry_id), (D('400'), None))
        self.assertEqual((self.trial(), JournalEntry.objects.count()), (before, entries))
        free = self.ticket('0')
        self.assertIsNone(free.service_invoice_id)                      # nothing charged: no paper
        assertInventoryMatchesLedger(self)

    def test_the_old_ones_get_theirs_at_their_own_dates(self):
        from apps.tenant.einvoicing.models import EInvoiceLog
        taxable = make_partner('عميل خاضع قديم', is_taxable=True)
        mine, self.c = self.c, taxable
        taxed = self.ticket()                                           # booked with VAT, its paper lost below
        self.c = mine
        split = self.ticket('400', MaintenanceTicket.PAYMENT_SPLIT, paid_amount='150', treasury=self.w.treasury)
        part = self.part_ticket()
        back = self.rental('200')
        back.return_equipment(refund_amount='50', penalty_amount='20', refund_method='none', user=self.w.admin)
        cash = self.rental('300', Rental.PAYMENT_CASH, treasury=self.w.treasury)
        cash.return_equipment(refund_amount='100', refund_method='cash', treasury=self.w.treasury, user=self.w.admin)
        docs = Invoice.objects.filter(partner__in=[mine, taxable], invoice_type__in=Invoice.SERVICE_TYPES)
        fields = ('partner_id', 'invoice_type', 'payment_type', 'date', 'due_date', 'subtotal', 'tax_amount',
                  'total_amount', 'paid_cash', 'paid_credit', 'closed_on_parent', 'branch_id', 'warehouse_id', 'notes')
        want = sorted(docs.values_list(*fields), key=str)
        want_map = sorted(self.open_map().values())
        self.assertEqual(len(want), 8)
        # as it was before: no papers at all
        EInvoiceLog.objects.filter(invoice__in=docs).delete()
        MaintenanceTicket.objects.update(service_invoice=None)
        Rental.objects.update(service_invoice=None, refund_invoice=None, penalty_invoice=None)
        from apps.tenant.inventory.models import Category, Product
        from apps.tenant.invoicing.models import InvoiceLine
        InvoiceLine.objects.filter(invoice__in=docs).update(original_line=None)
        for doc_type in ('RETURN_SERVICE', 'SERVICE'):
            docs.filter(invoice_type=doc_type).delete()
        Product.objects.filter(sku__startswith='SRV-').delete()         # nor the service products
        Category.objects.filter(name='خدمات').delete()
        self.assertEqual(self.open_map(), {})
        old = datetime.timedelta(days=40)                               # delivered 40 days ago
        MaintenanceTicket.objects.filter(pk=split.pk).update(delivered_at=split.delivered_at - old)
        before, entries = self.trial(), JournalEntry.objects.count()
        module = importlib.import_module('apps.tenant.invoicing.migrations.0069_old_service_invoices')
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        then = (MigrationExecutor(connection).loader                    # the migration's own models
                .project_state([('invoicing', '0069_old_service_invoices')]).apps)
        module.fill(then, None)
        made = MaintenanceTicket.objects.get(pk=split.pk).service_invoice
        day = TODAY - old
        self.assertEqual((made.date, made.due_date), (day, day + datetime.timedelta(days=30)))
        self.assertTrue(made.invoice_number.startswith(f'SRV-{day.year}-'))
        Invoice.objects.filter(pk=made.pk).update(date=TODAY, due_date=TODAY + datetime.timedelta(days=30))
        self.assertEqual(sorted(docs.values_list(*fields), key=str), want)
        self.assertEqual(sorted(self.open_map().values()), want_map)
        self.assertEqual((self.trial(), JournalEntry.objects.count()), (before, entries))
        self.assertFalse(EInvoiceLog.objects.filter(invoice__in=docs).exists())       # never sent
        self.assertBalanced()
        again = MaintenanceTicket.objects.get(pk=taxed.pk)
        self.assertEqual([(x['rate'], x['amount']) for x in again.service_invoice.tax_rows], [(D('14'), D('61.40'))])
        self.assertIsNotNone(MaintenanceTicket.objects.get(pk=part.pk).service_invoice_id)
        module.fill(then, None)                                         # run again: nothing new
        self.assertEqual(docs.count(), 8)
        MaintenanceTicket.objects.get(pk=taxed.pk).revert_delivery(self.w.admin, 'غلط')     # they work like the others
        assertInventoryMatchesLedger(self)


class PayableChequeBranch(Base):
    """فرع شيك الدفع = فرع البنك المسحوب منه؛ بنك من غير فرع = لمستخدمي كل الفروع بس."""

    def issue(self, number, branch):
        bank = make_bank_account()
        bank.branch = branch
        bank.save()
        c = Cheque.objects.create(cheque_type=ChequeType.PAYABLE, cheque_number=number, amount=D('300'),
                                  partner=self.w.supplier, received_date=TODAY, due_date=TODAY, bank_account=bank)
        c.action_issue(user=self.w.admin)
        return Cheque.objects.get(pk=c.pk)

    def test_the_cheque_follows_its_bank(self):
        other = make_branch('فرع تاني')
        mine, theirs, free = (self.issue('9001', self.w.branch), self.issue('9002', other), self.issue('9003', None))

        def seen(**kw):
            return {d['source'].pk: d['branch'] for d in unallocated_sources('PURCHASE', **kw) if d['type'] == 'cheque'}
        self.assertEqual(seen(), {mine.pk: self.w.branch, theirs.pk: other, free.pk: None})
        self.assertEqual(seen(branch_ids=[self.w.branch.pk]), {mine.pk: self.w.branch})

        def listed(client, **params):
            page = client.get(reverse('accounting:pending_settlements'), {'kind': 'PURCHASE', **params})
            return {d['source'].pk for d in page.context['rows'] if d['type'] == 'cheque'}
        login(self.client, self.w.admin)
        self.assertEqual(listed(self.client), {mine.pk, theirs.pk, free.pk})
        self.assertEqual(listed(self.client, branch=other.pk), {theirs.pk})
        clerk = make_user(role='ACCOUNTANT', branch=self.w.branch, perms=('accounting.change_voucher',))
        login(self.client, clerk)
        self.assertEqual(listed(self.client), {mine.pk})
        self.assertEqual(listed(self.client, branch=other.pk), {mine.pk})        # another branch: his own stays
        inv = Invoice.objects.filter(partner=self.w.supplier, invoice_type='PURCHASE', status='POSTED').first()
        for cheque, status in ((theirs, 404), (free, 404), (mine, 302)):
            r = self.client.post(reverse('accounting:settle', args=['cheque', cheque.pk]), {f'alloc_{inv.pk}': '100'})
            self.assertEqual(r.status_code, status)
        self.assertEqual(DocumentAllocation.objects.get().cheque_id, mine.pk)
        assertInventoryMatchesLedger(self)

    def test_the_bank_screen_sets_the_branch(self):
        bank = make_bank_account()
        login(self.client, self.w.admin)
        url = reverse('accounting:bank_update', args=[bank.pk])
        self.assertContains(self.client.get(url), 'name="branch"')
        self.client.post(url, {'name': bank.name, 'branch': self.w.branch.pk})
        bank.refresh_from_db()
        self.assertEqual(bank.branch_id, self.w.branch.pk)
        self.assertContains(self.client.get(reverse('accounting:bank_list')), self.w.branch.name)
