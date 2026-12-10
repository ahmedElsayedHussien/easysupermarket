"""التقارير المتقدمة — مصدر «السندات» (قراية بس): السند المقسّم على طرق دفعه، المتوزع والباقي تحت الحساب، المسودات
والملغية بالاختيار بس، المطابقة مع سطور القيود على الخزن، الصلاحية ونطاق الفرع، وعدد استعلامات ثابت."""
import datetime
from decimal import Decimal as D

from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.tenant.advanced_reports.engine.definition import Selection
from apps.tenant.advanced_reports.engine.query import run
from apps.tenant.advanced_reports.engine.registry import DATASETS, PRESETS
from apps.tenant.advanced_reports.views import screen_url
from apps.tenant.core.tests.factories import (account, assertInventoryMatchesLedger, build_world, login,
                                              make_bank_account, make_branch, make_invoice, make_user)

TODAY = datetime.date.today()
EVER = {'period': 'custom', 'date_from': '2000-01-01', 'date_to': TODAY.isoformat()}
LEGS = ['paid_cash', 'paid_card', 'paid_ewallet', 'paid_bank']


def by_key(result, measure):
    return {r['keys'][0][1]: r['values'][measure] for r in result.rows}


class VouchersSourceTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        from apps.tenant.accounting.allocation_services import save_allocations
        from apps.tenant.accounting.models import Voucher
        w = cls.w = build_world()
        cls.bank = make_bank_account()
        make_invoice(w, 'PURCHASE', lines=[(w.product, 50, 5)], payment_type='CREDIT')
        cls.sale = make_invoice(w, lines=[(w.product, 10, 100)], payment_type='CREDIT')        # 1000 on credit

        def voucher(kind, amount, method='CASH', confirm=True, **kw):
            kw.setdefault('partner', w.customer if kind == Voucher.RECEIPT else None)
            kw.setdefault('account', w.customer.receivable_account if kw['partner'] else account('5210'))
            v = Voucher.objects.create(voucher_type=kind, amount=D(amount), payment_method=method,
                                       treasury=w.treasury, created_by=w.admin, **kw)
            if confirm:
                v.confirm_voucher()
            return Voucher.objects.get(pk=v.pk)

        cls.receipt = voucher(Voucher.RECEIPT, '1000')
        save_allocations(cls.receipt, {cls.sale.pk: D('600')})
        cls.split = voucher(Voucher.RECEIPT, '300', 'SPLIT', bank_account=cls.bank, paid_cash=D('100'),
                            paid_card=D('200'))
        cls.payment = voucher(Voucher.PAYMENT, '50')
        cls.draft = voucher(Voucher.RECEIPT, '40', confirm=False, date=TODAY - datetime.timedelta(days=5))
        cls.cancelled = voucher(Voucher.RECEIPT, '70')
        cls.cancelled.cancel_voucher(user=w.admin)

    def setUp(self):
        login(self.client, self.w.admin)

    def engine(self, d1, measures, user=None, **choices):
        request = RequestFactory().get('/')
        request.user = user or self.w.admin
        return run(Selection('vouchers', d1=d1, measures=list(measures), **{**EVER, **choices}), request)

    def test_a_split_voucher_is_on_its_payment_methods(self):
        legs = self.engine('voucher_type', [*LEGS, 'amount'])
        receipts = next(r['values'] for r in legs.rows if r['keys'][0][1] == 'RECEIPT')
        self.assertEqual((receipts['paid_cash'], receipts['paid_card'], receipts['amount']),
                         (D('1100'), D('200'), D('1300')))
        self.assertEqual(by_key(self.engine('payment_method', ['amount']), 'amount'),
                         {'CASH': D('1050'), 'SPLIT': D('300')})
        for row in self.engine('voucher', [*LEGS, 'amount']).rows:                 # the legs add up to the amount
            self.assertEqual(sum(row['values'][k] for k in LEGS), row['values']['amount'], row['keys'])
        boxes = by_key(self.engine('box', ['amount']), 'amount')
        self.assertEqual(boxes, {self.w.treasury.account_id: D('1050'), None: D('300')})

    def test_what_is_not_allocated_to_invoices(self):
        result = self.engine('voucher', ['amount', 'allocated', 'unallocated'],
                             filters={'voucher': [str(self.receipt.pk)]})
        self.assertEqual([(r['values']['allocated'], r['values']['unallocated']) for r in result.rows],
                         [(D('600'), D('400'))])
        states = by_key(self.engine('allocation', ['amount']), 'amount')
        self.assertEqual(states, {'PARTIAL': D('1000'), 'NONE': D('300'), None: D('50')})
        r = self.client.get(reverse('advanced_reports:preset', args=['unallocated_receipts']), follow=True)
        rows = r.context['result'].rows
        self.assertEqual([(row['keys'][0][1], row['values']['unallocated']) for row in rows],
                         [(self.w.customer.pk, D('700'))])               # 400 of the receipt + the split 300
        payment = self.engine('voucher', ['unallocated'], filters={'voucher': [str(self.payment.pk)]})
        self.assertEqual(payment.rows[0]['values']['unallocated'], D('0'))      # not on a partner

    def test_drafts_and_cancelled_only_when_asked(self):
        self.assertEqual(set(by_key(self.engine('status', ['amount']), 'amount')), {'POSTED'})
        every = by_key(self.engine('status', ['amount'], options=['all_statuses']), 'amount')
        self.assertEqual(every, {'POSTED': D('1350'), 'DRAFT': D('40'), 'CANCELLED': D('70')})
        r = self.client.get(reverse('advanced_reports:preset', args=['stale_draft_vouchers']), follow=True)
        self.assertEqual([(row['keys'][0][1], row['values']['amount']) for row in r.context['result'].rows],
                         [(self.w.admin.pk, D('40'))])
        r = self.client.get(reverse('advanced_reports:preset', args=['cancelled_vouchers_by_user']), follow=True)
        self.assertEqual([row['values']['amount'] for row in r.context['result'].rows], [D('70')])

    def test_the_posted_vouchers_are_the_voucher_lines_on_the_money_boxes(self):
        vouchers = by_key(self.engine('voucher_type', ['amount']), 'amount')
        request = RequestFactory().get('/')
        request.user = self.w.admin
        lines = run(Selection('cash_movements', d1='document_type', measures=['received', 'paid'], **EVER,
                              filters={'document_type': ['VCH_RECEIPT', 'VCH_PAYMENT']}), request)
        moved = {r['keys'][0][1]: r['values'] for r in lines.rows}
        received = moved['VCH_RECEIPT']['received'] - moved['VCH_RECEIPT']['paid']     # the cancelled one nets out
        paid = moved['VCH_PAYMENT']['paid'] - moved['VCH_PAYMENT']['received']
        self.assertEqual((vouchers['RECEIPT'], vouchers['PAYMENT']), (received, paid))
        self.assertEqual((received, paid), (D('1300'), D('50')))
        assertInventoryMatchesLedger(self)

    def test_permission_and_branch_scope(self):
        from apps.tenant.accounting.models import Voucher
        nobody = make_user(role='ACCOUNTANT', branch=self.w.branch)
        self.assertEqual(self.engine('voucher_type', ['amount'], user=nobody).rows, [])
        self.assertEqual(self.client.get(reverse('advanced_reports:source', args=['vouchers'])).status_code, 200)
        other = make_branch()
        Voucher.objects.filter(pk=self.payment.pk).update(branch=other)
        clerk = make_user(role='ACCOUNTANT', branch=self.w.branch, perms=('accounting.view_voucher',))
        mine = self.engine('voucher', ['amount'], user=clerk)
        self.assertNotIn(self.payment.pk, [r['keys'][0][1] for r in mine.rows])
        self.assertIn(self.receipt.pk, [r['keys'][0][1] for r in mine.rows])
        theirs = make_user(role='ACCOUNTANT', branch=other, perms=('accounting.view_voucher',))
        self.assertEqual([r['keys'][0][1] for r in self.engine('voucher', ['amount'], user=theirs).rows],
                         [self.payment.pk])

    def test_the_queries_do_not_grow_with_the_vouchers(self):
        sel = PRESETS['voucher_detail'].selection
        counts = []
        self.client.get(screen_url(sel))                                  # warm the per-request caches
        sizes = []
        for day in (TODAY, TODAY - datetime.timedelta(days=5)):          # four vouchers / five (the old draft too)
            choices = {'period': 'custom', 'date_from': day.isoformat(), 'date_to': TODAY.isoformat()}
            with CaptureQueriesContext(connection) as ctx:
                r = self.client.get(screen_url(sel.replace(**choices, options=['all_statuses'])))
            self.assertEqual(r.status_code, 200)
            counts.append(len(ctx.captured_queries))
            sizes.append(len(r.context['result'].rows))
        self.assertEqual(sizes, [4, 5])
        self.assertEqual(counts[0], counts[1])

    def test_every_dimension_and_preset_runs(self):
        ds = DATASETS['vouchers']
        for key, dim in ds.dimensions.items():
            result = self.engine(key, [*ds.measures, 'avg_amount'], attrs={key: list(dim.attributes)},
                                 options=['all_statuses'])
            self.assertEqual(sum(r['values']['amount'] for r in result.rows), result.totals['amount'], key)
            if dim.filter_ui:
                request = RequestFactory().get('/')
                request.user = self.w.admin
                self.assertIsInstance(dim.options(request), list)
        for key, p in PRESETS.items():
            if p.selection.dataset == 'vouchers':
                r = self.client.get(reverse('advanced_reports:preset', args=[key]), follow=True)
                self.assertEqual(r.status_code, 200, key)
                self.assertIsNotNone(r.context['result'], key)
        detail = self.engine('voucher', ['amount'], attrs={'voucher': ['number', 'date', 'partner', 'status']})
        self.assertEqual([row['keys'][0][1] for row in detail.rows],
                         [self.receipt.pk, self.split.pk, self.payment.pk])        # by date, then id

    def test_the_expenses_report_and_the_counter_account_type(self):
        from apps.tenant.accounting.models import Voucher
        supplier = Voucher.objects.create(voucher_type=Voucher.PAYMENT, amount=D('25'), partner=self.w.supplier,
                                          account=self.w.supplier.payable_account, payment_method=Voucher.CASH,
                                          treasury=self.w.treasury, created_by=self.w.admin)
        supplier.confirm_voucher()
        types = by_key(self.engine('account_type', ['amount'], filters={'voucher_type': ['PAYMENT']}), 'amount')
        self.assertEqual(types, {'EXPENSE': D('50'), 'LIABILITY': D('25')})
        sel = PRESETS['payments_account_month'].selection
        self.assertEqual(PRESETS['payments_account_month'].title, 'المصروفات المدفوعة بسندات (حساب × شهر)')
        r = self.client.get(screen_url(sel), follow=True)
        self.assertEqual({row['keys'][0][1] for row in r.context['result'].rows}, {account('5210').pk})
        everything = dict(sel.filters)
        everything.pop('account_type')                                   # the user takes the filter off
        r = self.client.get(screen_url(sel.replace(filters=everything)), follow=True)
        self.assertEqual({row['keys'][0][1] for row in r.context['result'].rows},
                         {account('5210').pk, self.w.supplier.payable_account.pk})
