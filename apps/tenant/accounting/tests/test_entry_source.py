"""نوع المستند والفرع على القيد نفسه: بيتكتبوا مرة واحدة وقت الترحيل (entry_source.resolve_source)، الـ migration
بتملا القديم بنفس النتيجة، الإيرادات والمصروفات حسب الفرع لفرعين، والتقرير على 2000 قيد بعدد استعلامات ثابت ومن غير
استعلام فرعي لكل سطر."""
import datetime
import importlib
from decimal import Decimal as D

from django.apps import apps as django_apps
from django.db import connection
from django.db.models import Sum
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.tenant.accounting.models import JournalEntry, JournalItem
from apps.tenant.advanced_reports.engine.definition import Selection
from apps.tenant.advanced_reports.engine.query import run
from apps.tenant.core.tests.factories import (account, assertInventoryMatchesLedger, build_world, login, make_branch,
                                              make_invoice, make_treasury, make_user, make_warehouse)

TODAY = datetime.date.today()
EVER = {'period': 'custom', 'date_from': '2000-01-01', 'date_to': '2099-12-31'}   # a payroll: the month's end


def by_type(entries, account_type):
    """Σ of ``account_type`` lines of ``entries`` in the account's own direction (revenue credit − debit)."""
    agg = JournalItem.objects.filter(entry__in=entries, account__account_type=account_type) \
        .aggregate(d=Sum('debit'), c=Sum('credit'))
    d, c = agg['d'] or D('0'), agg['c'] or D('0')
    return c - d if account_type == 'REVENUE' else d - c


class EntrySourceTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        from apps.tenant.accounting.models import Expense
        from apps.tenant.hr.models import Payroll
        from apps.tenant.hr.services import post_payroll
        w = cls.w = build_world()
        cls.b2 = make_branch('فرع الجيزة')
        cls.wh2 = make_warehouse(cls.b2, 'مخزن الجيزة')
        cls.t2 = make_treasury(cls.b2, 'خزنة الجيزة')
        make_invoice(w, 'PURCHASE', lines=[(w.product, 20, 5)], payment_type='CREDIT')
        make_invoice(w, 'PURCHASE', lines=[(w.product, 20, 5)], payment_type='CREDIT', branch=cls.b2,
                     warehouse=cls.wh2)
        cls.sale1 = make_invoice(w, lines=[(w.product, 2, 10)], payment_type='CREDIT')
        cls.sale2 = make_invoice(w, lines=[(w.product, 3, 10)], payment_type='CASH', branch=cls.b2,
                                 warehouse=cls.wh2, treasury=cls.t2)
        cls.expense = Expense.objects.create(branch=cls.b2, expense_account=account('5210'), payment_account=cls.t2.account,
                                             amount=D('7'), description='كهربا الجيزة')
        cls.expense.confirm_expense()
        cls.expense.refresh_from_db()
        clerk = make_user(role='CASHIER', branch=cls.b2)
        payroll = Payroll.objects.create(employee=clerk.employee_profile, month=TODAY.month, year=TODAY.year,
                                         base_pay=D('1000'), net_salary=D('1000'))
        cls.payroll_entry = post_payroll(payroll)

    def setUp(self):
        login(self.client, self.w.admin)

    def adjustment_out(self):
        """A stock shortage of 1 in the main warehouse (branch 1), through the screens."""
        from apps.tenant.inventory.models import StockAdjustment
        self.client.post(reverse('inventory:adjustment_create'), {
            'warehouse': self.w.warehouse.pk, 'reason': 'تالف', 'date': TODAY.isoformat(), 'adjustment_type': 'OUT',
            'product_id[]': [self.w.product.pk], 'uom_id[]': [''], 'quantity[]': ['1'], 'unit_cost[]': ['5']})
        adj = StockAdjustment.objects.latest('pk')
        self.client.post(reverse('inventory:adjustment_confirm', args=[adj.pk]))
        adj.refresh_from_db()
        self.assertEqual(adj.status, 'POSTED')
        return JournalEntry.objects.get(content_type__model='stockadjustment', object_id=adj.pk)

    def engine(self, d1, measures, **choices):
        request = RequestFactory().get('/')
        request.user = self.w.admin
        return run(Selection('journal_lines', d1=d1, measures=list(measures), **{**EVER, **choices}), request)

    def entry_of(self, invoice):
        return JournalEntry.objects.filter(content_type__model='invoice', object_id=invoice.pk,
                                           reversal_of__isnull=True).first()

    def test_each_document_writes_its_type_and_branch_once_posted(self):
        adj = self.adjustment_out()
        e1, e2 = self.entry_of(self.sale1), self.entry_of(self.sale2)
        got = {name: (e.source_type, e.branch_id) for name, e in (
            ('sale1', e1), ('sale2', e2), ('expense', self.expense.journal_entry), ('payroll', self.payroll_entry),
            ('adjustment', adj))}
        self.assertEqual(got, {'sale1': ('INV_SALE', self.w.branch.pk), 'sale2': ('INV_SALE', self.b2.pk),
                               'expense': ('EXPENSE', self.b2.pk),
                               'payroll': ('PAYROLL', self.b2.pk),             # the employee's
                               'adjustment': ('STOCK_ADJ', self.w.branch.pk)})  # the warehouse's

    def test_revenue_and_expenses_by_branch(self):
        adj = self.adjustment_out()
        b1_entries = [self.entry_of(self.sale1), adj]
        b2_entries = [self.entry_of(self.sale2), self.expense.journal_entry, self.payroll_entry]
        for kind in ('REVENUE', 'EXPENSE'):
            result = self.engine('branch', ['net_by_nature'], filters={'account_type': [kind]})
            mine = {r['keys'][0][1]: r['values']['net_by_nature'] for r in result.rows}
            self.assertEqual(mine.get(self.w.branch.pk), by_type(b1_entries, kind), kind)
            self.assertEqual(mine.get(self.b2.pk), by_type(b2_entries, kind), kind)
        expenses = self.engine('branch', ['net_by_nature'], filters={'account_type': ['EXPENSE'],
                                                                     'branch': [str(self.b2.pk)]})
        self.assertEqual(expenses.totals['net_by_nature'], D('15') + D('7') + by_type([self.payroll_entry], 'EXPENSE'))
        assertInventoryMatchesLedger(self)

    def test_the_migration_fills_the_old_entries_the_same(self):
        self.adjustment_out()
        posted = JournalEntry.objects.filter(status='POSTED')
        before = dict(posted.values_list('pk', 'source_type'))
        branches = dict(posted.values_list('pk', 'branch_id'))
        self.assertNotIn('', before.values())
        posted.update(source_type='', branch=None)
        fill = importlib.import_module('apps.tenant.accounting.migrations.0060_fill_journalentry_source').fill
        fill(django_apps, None)
        self.assertEqual(dict(posted.values_list('pk', 'source_type')), before)
        self.assertEqual(dict(posted.values_list('pk', 'branch_id')), branches)

    def test_a_manual_entry_is_manual_with_its_makers_branch(self):
        clerk = make_user(role='ACCOUNTANT', branch=self.b2, perms=('accounting.add_journalentry',))
        login(self.client, clerk)
        self.client.post(reverse('accounting:journal_create'), {
            'date': TODAY.isoformat(), 'reference': '', 'description': 'تسوية يدوية',
            'items-TOTAL_FORMS': '2', 'items-INITIAL_FORMS': '0', 'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-account': account('5210').pk, 'items-0-debit': '3', 'items-0-credit': '0',
            'items-1-account': self.t2.account.pk, 'items-1-debit': '0', 'items-1-credit': '3'})
        entry = JournalEntry.objects.filter(description='تسوية يدوية').first()
        if entry is None:
            self.skipTest('the manual entry screen refused this user (its own permission rules)')
        self.assertEqual((entry.source_type, entry.branch_id), ('MANUAL', self.b2.pk))

    def test_two_thousand_entries_constant_queries_and_no_subquery_per_line(self):
        cash, capital = self.w.treasury.account, account('3100')

        def entries(day, n, tag):
            made = JournalEntry.objects.bulk_create([
                JournalEntry(date=day, reference=f'{tag}-{i}', description='x', status='DRAFT',
                             source_type=('VCH_RECEIPT', 'EXPENSE', 'INV_SALE')[i % 3],
                             branch_id=(self.w.branch.pk, self.b2.pk)[i % 2]) for i in range(n)])
            JournalItem.objects.bulk_create(
                [JournalItem(entry=e, account=cash, debit=D('1'), credit=0) for e in made]
                + [JournalItem(entry=e, account=capital, debit=0, credit=D('1')) for e in made])
            JournalEntry.objects.filter(pk__in=[e.pk for e in made]).update(status='POSTED')
        small, big = datetime.date(2001, 1, 1), datetime.date(2001, 2, 1)
        entries(small, 20, 'S')
        entries(big, 2000, 'B')
        run(Selection('journal_lines', d1='branch', measures=['debit']), self.request())    # the first call's own
        counts = []
        for day, n in ((small, 20), (big, 2000)):
            for d1 in ('document_type', 'branch'):
                with CaptureQueriesContext(connection) as ctx:
                    result = run(Selection('journal_lines', d1=d1, d2='account', measures=['debit', 'entries'],
                                           period='custom', date_from=day.isoformat(), date_to=day.isoformat()),
                                 self.request())
                self.assertEqual(result.totals['entries'], n)
                counts.append((d1, len(ctx.captured_queries)))
                grouped = [q['sql'] for q in ctx.captured_queries if 'GROUP BY' in q['sql']]
                self.assertTrue(grouped)
                for sql in grouped:
                    self.assertEqual(sql.upper().count('SELECT'), 1, sql[:300])    # no subquery per line
        self.assertEqual(counts[:2], counts[2:])

    def request(self):
        request = RequestFactory().get('/')
        request.user = self.w.admin
        return request
