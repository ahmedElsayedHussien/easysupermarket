"""«نقل البيانات من برنامج تاني»: the templates read back; customers / suppliers with their opening balances (the same
entry as a card typed by hand), expense types under a group, the old invoices as an archive that touches no
balance; a file with a wrong row saves nothing; every import is undone (and refused once the data is used)."""
import datetime
import io
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.tenant.accounting.models import Account, JournalEntry, JournalItem
from apps.tenant.core.tests.factories import (account, add_perms, assertInventoryMatchesLedger, build_world, login,
                                              make_user)
from apps.tenant.partners import legacy_import as svc
from apps.tenant.partners.models import DataImport, LegacyInvoice, Partner

DAY = datetime.date(2026, 1, 1)


def workbook(kind, rows, lines=()):
    import openpyxl
    wb = svc.build_template(kind)
    for r in rows:
        wb.worksheets[0].append(list(r))
    for r in lines:
        wb[svc.LINES_SHEET].append(list(r))
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def save(kind, rows, lines=(), user=None, day=DAY):
    plan = svc.make_plan(kind, workbook(kind, rows, lines), day if kind in (DataImport.CUSTOMERS, DataImport.SUPPLIERS) else None)
    return plan, (svc.save_plan(plan, 'x.xlsx', 'a' * 64, user=user) if plan['ok'] else None)


def net(code_or_account):
    acc = code_or_account if isinstance(code_or_account, Account) else account(code_or_account)
    items = JournalItem.objects.filter(account=acc, entry__status=JournalEntry.POSTED)
    return sum((i.debit - i.credit for i in items), D('0'))


class LegacyImportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_the_templates_read_back_and_carry_the_instructions(self):
        for kind in svc.KINDS:
            wb = svc.build_template(kind)
            self.assertIn('طريقة الملء', wb.sheetnames)
            headers = [c.value for c in wb.worksheets[0][1]]
            self.assertEqual(headers, [c[1] for c in svc.columns_of(kind)])
            with self.assertRaisesMessage(svc.ImportFileError, 'فاضي'):
                svc.make_plan(kind, workbook(kind, []), DAY)
        self.assertIn(svc.LINES_SHEET, svc.build_template(DataImport.INVOICES).sheetnames)

    def test_customers_come_in_with_their_opening_balances(self):
        before = net('3999')
        plan, imp = save(DataImport.CUSTOMERS, [
            ['محمد أحمد للتجارة', '022', '0100', 'طنطا', '123456789', 'نعم', 50000, 30, '12,500', 'كود 105'],
            ['سوبر ماركت الأمل', '', '0111', '', '', 'لا', '', 0, -800, ''],
            ['عميل من غير رصيد', '', '', '', '', '', '', '', '', ''],
        ])
        self.assertEqual(plan['counts'][svc.NEW], 3)
        self.assertEqual((plan['opening_debit'], plan['opening_credit']), (D('12500'), D('800')))
        a = Partner.objects.get(name='محمد أحمد للتجارة')
        self.assertEqual((a.partner_type, a.tax_id, a.credit_limit, a.payment_terms_days, a.is_taxable),
                         (Partner.CUSTOMER, '123456789', D('50000'), 30, True))
        self.assertEqual((a.opening_balance, a.opening_balance_type, a.opening_balance_date),
                         (D('12500'), Partner.OPENING_DEBIT, DAY))
        self.assertEqual(a.customer_balance, D('12500'))
        b = Partner.objects.get(name='سوبر ماركت الأمل')
        self.assertEqual((b.opening_balance_type, b.customer_balance, b.is_taxable), (Partner.OPENING_CREDIT, D('-800'), False))
        self.assertEqual(b.opening_journal_entry.date, DAY)
        self.assertEqual(net('3999') - before, D('-11700'))           # Cr 12,500 / Dr 800 against أرصدة افتتاحية
        self.assertEqual((imp.created_count, imp.kind), (3, DataImport.CUSTOMERS))
        assertInventoryMatchesLedger(self)

    def test_suppliers_positive_is_what_we_owe(self):
        save(DataImport.SUPPLIERS, [['شركة النور', '', '', '', '', '', 45, 30000, ''],
                                    ['مخازن الحرمين', '', '', '', '', '', 0, -1500, '']])
        n = Partner.objects.get(name='شركة النور')
        self.assertEqual((n.partner_type, n.opening_balance_type, n.supplier_balance, n.payment_terms_days),
                         (Partner.SUPPLIER, Partner.OPENING_CREDIT, D('30000'), 45))
        self.assertEqual(Partner.objects.get(name='مخازن الحرمين').supplier_balance, D('-1500'))

    def test_wrong_rows_save_nothing(self):
        plan, imp = save(DataImport.CUSTOMERS, [
            ['عميل سليم', '', '', '', '', '', '', '', 100, ''],
            ['عميل سليم', '', '', '', '', '', '', '', '', ''],             # repeated
            ['', '0100', '', '', '', '', '', '', '', ''],                  # no name
            ['ضريبي غلط', '', '', '', '12345', '', '', '', '', ''],
            ['مدة غلط', '', '', '', '', '', '', 17, '', ''],
            ['رصيد غلط', '', '', '', '', '', '', '', 'كتير', ''],
            ['مورد الأرز', '', '', '', '', '', '', '', '', ''],            # a supplier, not a customer
        ])
        self.assertIsNone(imp)
        self.assertFalse(plan['ok'])
        self.assertEqual(plan['counts'][svc.ERROR], 6)
        errors = ' '.join(e for r in plan['rows'] for e in r['errors'])
        for text in ('متكرر', 'الاسم فاضي', '9 أرقام', 'مدة السداد', 'لازم يكون رقم', 'مش عميل'):
            self.assertIn(text, errors)
        self.assertFalse(Partner.objects.filter(name='عميل سليم').exists())
        with self.assertRaises(ValidationError):
            svc.save_plan(plan, 'x.xlsx', 'a' * 64)

    def test_an_existing_customer_only_gets_its_empty_fields_and_keeps_its_balance(self):
        c = self.w.customer
        Partner.objects.filter(pk=c.pk).update(phone='', address='قديم')
        plan, imp = save(DataImport.CUSTOMERS, [[c.name, '0225', '', 'جديد', '', '', '', '', 999, '']])
        row = plan['rows'][0]
        self.assertEqual(row['action'], svc.UPDATE)
        self.assertIn('مش هيتغيّر', ' '.join(row['notes']))
        c.refresh_from_db()
        self.assertEqual((c.phone, c.address, c.opening_balance), ('0225', 'قديم', D('0')))
        svc.undo_import(imp)
        c.refresh_from_db()
        self.assertEqual(c.phone, '')

    def test_undo_takes_the_customers_and_their_entries_back(self):
        before = net('3999')
        _, imp = save(DataImport.CUSTOMERS, [['عميل للتراجع', '', '', '', '', '', '', '', 700, '']])
        p = Partner.objects.get(name='عميل للتراجع')
        acc = p.receivable_account
        svc.undo_import(imp)
        self.assertFalse(Partner.objects.filter(name='عميل للتراجع').exists())
        self.assertEqual(net(acc), D('0'))
        self.assertEqual(net('3999'), before)
        acc.refresh_from_db()
        self.assertFalse(acc.is_active)
        imp.refresh_from_db()
        self.assertIsNotNone(imp.reverted_at)
        with self.assertRaisesMessage(ValidationError, 'اتلغى قبل كده'):
            svc.undo_import(imp)
        _, again = save(DataImport.CUSTOMERS, [['عميل للتراجع', '', '', '', '', '', '', '', 700, '']])
        self.assertEqual(Partner.objects.get(name='عميل للتراجع').customer_balance, D('700'))
        assertInventoryMatchesLedger(self)

    def test_undo_is_refused_once_a_customer_has_a_movement(self):
        _, imp = save(DataImport.CUSTOMERS, [['عميل اشتغل', '', '', '', '', '', '', '', 100, '']])
        p = Partner.objects.get(name='عميل اشتغل')
        entry = JournalEntry.objects.create(date=DAY, reference='T-MOVE', description='تحصيل', status=JournalEntry.DRAFT)
        JournalItem.objects.create(entry=entry, account=self.w.treasury.account, debit=D('40'), credit=D('0'))
        JournalItem.objects.create(entry=entry, account=p.receivable_account, debit=D('0'), credit=D('40'))
        entry.post()
        with self.assertRaisesMessage(ValidationError, 'عميل اشتغل'):
            svc.undo_import(imp)
        self.assertTrue(Partner.objects.filter(pk=p.pk).exists())
        assertInventoryMatchesLedger(self)

    def test_expense_types_become_accounts_under_their_group(self):
        plan, imp = save(DataImport.EXPENSE_TYPES, [['إيجار المحل', ''], ['نقل وشحن', '5300'],
                                                    ['مصروف كهرباء', ''], ['غلط', 'مجموعة مش موجودة']])
        self.assertFalse(plan['ok'])
        plan, imp = save(DataImport.EXPENSE_TYPES, [['إيجار المحل', ''], ['نقل وشحن', 5300], ['مصروف كهرباء', '']])
        self.assertEqual([r['action'] for r in plan['rows']], [svc.NEW, svc.NEW, svc.SKIP])
        rent = Account.objects.get(name='إيجار المحل')
        self.assertEqual((rent.parent.code, rent.code, rent.account_type, rent.allow_direct_payment),
                         ('5200', '5200-1', Account.EXPENSE, True))
        self.assertEqual(Account.objects.get(name='نقل وشحن').parent.code, '5300')
        from apps.tenant.accounting.custody_services import expense_accounts
        self.assertIn(rent, expense_accounts())
        svc.undo_import(imp)
        self.assertFalse(Account.objects.filter(name__in=['إيجار المحل', 'نقل وشحن']).exists())

    def test_a_group_with_entries_is_refused(self):
        plan, _ = save(DataImport.EXPENSE_TYPES, [['تبع الرواتب', '5210']])
        self.assertIn('مش موجودة', plan['rows'][0]['errors'][0])

    def test_the_invoices_archive_touches_no_balance(self):
        save(DataImport.CUSTOMERS, [['محمد أحمد', '', '', '', '', '', '', '', 3000, '']])
        save(DataImport.SUPPLIERS, [['شركة النور', '', '', '', '', '', '', 5000, '']])
        totals_before = (JournalItem.objects.count(), net('3999'))
        plan, imp = save(DataImport.INVOICES, [
            ['بيع', 'S-1', '2026-01-05', 'محمد أحمد', '', 3420, 420, ''],
            ['مرتجع مبيعات', 'R-1', '07/01/2026', 'محمد أحمد', '', 100, 0, ''],
            ['شراء', 1001, datetime.datetime(2026, 1, 7), 'شركة النور', '2026-02-01', 15000, 10000, 'باقي'],
            ['بيع', 'S-2', '2026-01-08', '', '', 50, 50, ''],
        ], lines=[['بيع', 'S-1', 'أرز', 20, 36, ''], ['بيع', 'S-1', 'سكر', 100, 27, 2700],
                  ['شراء', '1001', 'زيت', 10, 1500, '']])
        self.assertTrue(plan['ok'], plan['rows'])
        self.assertEqual(LegacyInvoice.objects.filter(data_import=imp).count(), 4)
        s1 = LegacyInvoice.objects.get(number='S-1')
        self.assertEqual((s1.kind, s1.partner.name, s1.total, s1.remaining, s1.lines.count()),
                         (LegacyInvoice.SALE, 'محمد أحمد', D('3420'), D('3000'), 2))
        self.assertEqual(s1.lines.get(product_name='أرز').total, D('720'))
        self.assertEqual(LegacyInvoice.objects.get(number='1001').kind, LegacyInvoice.PURCHASE)
        self.assertEqual(LegacyInvoice.objects.get(number='1001').due(), datetime.date(2026, 2, 1))
        self.assertEqual(s1.due(), datetime.date(2026, 2, 4))          # the customer's 30 days
        self.assertEqual(LegacyInvoice.objects.get(number='R-1').date, datetime.date(2026, 1, 7))
        self.assertEqual((JournalItem.objects.count(), net('3999')), totals_before)
        self.assertEqual(Partner.objects.get(name='محمد أحمد').customer_balance, D('3000'))
        # a second time: what is there already is left
        plan, again = save(DataImport.INVOICES, [['بيع', 'S-1', '2026-01-05', 'محمد أحمد', '', 3420, 420, '']])
        self.assertEqual(plan['rows'][0]['action'], svc.SKIP)
        # the customers can't be undone under the archive; the archive can
        cust_imp = DataImport.objects.get(kind=DataImport.CUSTOMERS)
        with self.assertRaisesMessage(ValidationError, 'الغي نقل أرشيف الفواتير الأول'):
            svc.undo_import(cust_imp)
        svc.undo_import(imp)
        self.assertFalse(LegacyInvoice.objects.filter(data_import=imp).exists())
        svc.undo_import(cust_imp)
        assertInventoryMatchesLedger(self)

    def test_excel_numbers_keep_their_zeros_and_the_template_types_them_as_text(self):
        # Excel hands a phone typed as a number over as a float: no «.0», and the template keeps the column as text
        plan, imp = save(DataImport.CUSTOMERS, [['عميل رقمي', 1001234567.0, 1112223334.0, '', 123456789.0, '', '', 30.0, 100.0, '']])
        self.assertTrue(plan['ok'], plan['rows'][0]['errors'])
        p = Partner.objects.get(name='عميل رقمي')
        self.assertEqual((p.phone, p.mobile, p.tax_id, p.payment_terms_days), ('1001234567', '1112223334', '123456789', 30))
        wb = svc.build_template(DataImport.CUSTOMERS)
        ws = wb.worksheets[0]
        phone_col = [c[0] for c in svc.columns_of(DataImport.CUSTOMERS)].index('phone') + 1
        self.assertEqual(ws.cell(row=2, column=phone_col).number_format, '@')
        self.assertEqual(ws.cell(row=2, column=1).number_format, 'General')
        self.assertEqual(svc.build_template(DataImport.INVOICES)[svc.LINES_SHEET].cell(row=2, column=2).number_format, '@')

    def test_an_archived_invoice_is_known_whatever_its_case_and_a_cash_one_with_a_rest_is_flagged(self):
        save(DataImport.INVOICES, [['بيع', 'ab-1', '2026-01-05', '', '', 100, 100, '']])
        plan, imp = save(DataImport.INVOICES, [['بيع', 'AB-1', '2026-01-05', '', '', 100, 100, ''],
                                               ['بيع', 'AB-2', '2026-01-05', '', '', 100, 40, '']])
        self.assertEqual([r['action'] for r in plan['rows']], [svc.SKIP, svc.NEW])
        self.assertIn('فاتورة نقدي عليها باقي', ' '.join(plan['rows'][1]['notes']))

    def test_invoice_rows_with_unknown_partners_or_lines_are_refused(self):
        plan, imp = save(DataImport.INVOICES, [['بيع', 'S-9', '2026-01-05', 'حد مش موجود', '', 10, 0, ''],
                                               ['تحويل', 'X-1', 'امبارح', '', '', '', 0, ''],
                                               ['بيع', 'S-8', '2026-01-05', '', '2026-01-01', 10, 0, '']],
                         lines=[['بيع', 'S-404', 'أرز', 1, 1, '']])
        self.assertIsNone(imp)
        errors = ' '.join(e for r in plan['rows'] for e in r['errors'])
        for text in ('مش موجود كعميل', 'مش مفهوم', 'التاريخ', 'الإجمالي فاضي', 'الاستحقاق قبل'):
            self.assertIn(text, errors)
        self.assertIn('S-404', plan['line_errors'][0]['errors'][0])


class LegacyImportScreenTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        login(self.client, self.w.admin)

    def test_upload_preview_confirm_and_undo_from_the_screen(self):
        url = reverse('partners:data_import')
        page = self.client.get(url)
        self.assertContains(page, 'نقل البيانات من برنامج تاني')
        r = self.client.get(reverse('partners:data_import_template', args=['CUSTOMERS']))
        self.assertEqual(r.status_code, 200)
        from django.core.files.uploadedfile import SimpleUploadedFile
        data = workbook(DataImport.CUSTOMERS, [['عميل الشاشة', '', '', '', '', '', '', '', 250, '']])
        r = self.client.post(url, {'kind': 'CUSTOMERS', 'action': 'upload', 'opening_date': '2026-01-01',
                                   'file': SimpleUploadedFile('c.xlsx', data)})
        self.assertContains(r, 'عميل الشاشة')
        self.assertContains(r, 'انقل 1 صف')
        self.assertFalse(Partner.objects.filter(name='عميل الشاشة').exists())
        token = r.context['token']
        r = self.client.post(url, {'kind': 'CUSTOMERS', 'action': 'confirm', 'opening_date': '2026-01-01',
                                   'token': token, 'file_name': 'c.xlsx'})
        self.assertRedirects(r, url)
        p = Partner.objects.get(name='عميل الشاشة')
        self.assertEqual(p.customer_balance, D('250'))
        ledger = self.client.get(reverse('partners:partner_ledger', args=[p.pk]))
        self.assertEqual(ledger.status_code, 200)
        imp = DataImport.objects.get()
        import os
        from apps.tenant.partners import legacy_views
        self.assertFalse(os.path.exists(os.path.join(legacy_views._folder(), token)))     # discarded once saved
        # the same file again: told so
        r = self.client.post(url, {'kind': 'CUSTOMERS', 'action': 'upload', 'opening_date': '2026-01-01',
                                   'file': SimpleUploadedFile('c.xlsx', data)})
        self.assertContains(r, 'الملف ده نفسه اتنقل قبل كده')
        self.client.post(reverse('partners:data_import_undo', args=[imp.pk]))
        self.assertFalse(Partner.objects.filter(name='عميل الشاشة').exists())

    def test_a_future_opening_date_is_refused(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        data = workbook(DataImport.CUSTOMERS, [['عميل بكرة', '', '', '', '', '', '', '', 10, '']])
        r = self.client.post(reverse('partners:data_import'), {'kind': 'CUSTOMERS', 'action': 'upload',
                                                                'opening_date': '2099-01-01',
                                                                'file': SimpleUploadedFile('c.xlsx', data)}, follow=True)
        self.assertContains(r, 'في المستقبل')
        self.assertFalse(DataImport.objects.exists())

    def test_archive_screens(self):
        save(DataImport.CUSTOMERS, [['عميل أرشيف', '', '', '', '', '', '', '', '', '']])
        _, imp = save(DataImport.INVOICES, [['بيع', 'S-77', '2026-01-05', 'عميل أرشيف', '', 500, 100, '']],
                      lines=[['بيع', 'S-77', 'أرز', 10, 50, '']])
        inv = LegacyInvoice.objects.get()
        r = self.client.get(reverse('partners:legacy_invoice_list') + f'?partner={inv.partner_id}')
        self.assertContains(r, 'S-77')
        self.assertContains(r, '400.00')
        self.assertContains(self.client.get(reverse('partners:legacy_invoice_detail', args=[inv.pk])), 'أرز')
        self.assertContains(self.client.get(reverse('partners:partner_ledger', args=[inv.partner_id])),
                            'فواتيره في البرنامج القديم (1)')
        self.assertContains(self.client.get(reverse('partners:dashboard')), 'فواتير البرنامج القديم')

    def test_the_screen_needs_its_permission(self):
        user = make_user(role='MANAGER', branch=self.w.branch, perms=('partners.view_partner',))
        login(self.client, user)
        self.assertEqual(self.client.get(reverse('partners:data_import')).status_code, 302)
        add_perms(user, 'partners.import_legacy_data')
        self.assertEqual(self.client.get(reverse('partners:data_import')).status_code, 200)


class LegacyAgingTests(TestCase):
    """The old invoices still owed are in «أعمار الديون»: the opening balance laid on them newest first, the unsettled
    receipts paying them oldest first; the balance never changes."""
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def aging_of(self, name, kind='SALE', as_of=datetime.date(2026, 3, 1)):
        from apps.tenant.accounting.allocation_services import aging
        return next(r for r in aging(Partner.objects.filter(name=name), kind, as_of=as_of))

    def test_the_opening_balance_is_laid_on_the_newest_old_invoices(self):
        save(DataImport.CUSTOMERS, [['عميل قديم', '', '', '', '', '', '', 30, 3000, '']], day=datetime.date(2026, 1, 1))
        _, imp = save(DataImport.INVOICES, [
            ['بيع', 'A-1', '2025-10-01', 'عميل قديم', '', 2000, 0, ''],                 # older: half of it paid
            ['بيع', 'A-2', '2025-12-01', 'عميل قديم', '2025-12-31', 1800, 300, ''],
            ['بيع', 'A-0', '2025-08-01', 'عميل قديم', '', 900, 900, ''],                # paid: not there
            ['مرتجع بيع', 'A-3', '2025-12-05', 'عميل قديم', '', 100, 0, ''],
        ])
        r = self.aging_of('عميل قديم')
        rows = {x['number']: x for x in r['rows']}
        self.assertEqual(list(rows), ['A-1', 'A-2'])
        self.assertEqual((rows['A-2']['outstanding'], rows['A-1']['outstanding']), (D('1500'), D('1500')))
        self.assertEqual(rows['A-2']['days_overdue'], 60)                              # due 31/12 -> 1/3
        self.assertEqual(rows['A-1']['due'], datetime.date(2025, 10, 31))             # his 30 days
        self.assertEqual(r['buckets'], [D('0'), D('1500'), D('0'), D('1500')])
        self.assertEqual((r['open_total'], r['not_on_invoices'], r['on_account'], r['balance']),
                         (D('3000'), D('0'), D('0'), D('3000')))
        # a receipt settled on no invoice pays the oldest first
        from apps.tenant.invoicing.tests.test_rep_credit_limit import receipt
        receipt(self.w, Partner.objects.get(name='عميل قديم'), 2000)
        r = self.aging_of('عميل قديم', as_of=None)
        self.assertEqual([(x['number'], x['outstanding']) for x in r['rows']], [('A-2', D('1000'))])
        self.assertEqual((r['open_total'], r['on_account'], r['balance'], r['net']),
                         (D('1000'), D('0'), D('1000'), D('1000')))
        # the archive undone: back to «رصيد مش على فواتير»
        svc.undo_import(imp)
        r = self.aging_of('عميل قديم', as_of=None)
        self.assertEqual((r['rows'], r['not_on_invoices'], r['on_account']), ([], D('3000'), D('2000')))
        assertInventoryMatchesLedger(self)

    def test_more_on_the_old_invoices_than_the_balance_and_a_supplier(self):
        save(DataImport.SUPPLIERS, [['مورد قديم', '', '', '', '', '', 0, 5000, '']])
        save(DataImport.INVOICES, [['شراء', 'P-1', '2025-11-01', 'مورد قديم', '', 4000, 0, ''],
                                   ['شراء', 'P-2', '2025-12-20', 'مورد قديم', '', 1000, 0, '']])
        r = self.aging_of('مورد قديم', 'PURCHASE')
        self.assertEqual([(x['number'], x['outstanding']) for x in r['rows']], [('P-1', D('4000')), ('P-2', D('1000'))])
        self.assertEqual((r['open_total'], r['not_on_invoices']), (D('5000'), D('0')))
        # a balance bigger than the old invoices: the rest stays «مش على فواتير»
        save(DataImport.CUSTOMERS, [['عميل رصيده أكبر', '', '', '', '', '', '', '', 1000, '']])
        save(DataImport.INVOICES, [['بيع', 'C-1', '2025-12-01', 'عميل رصيده أكبر', '', 400, 0, '']])
        r = self.aging_of('عميل رصيده أكبر')
        self.assertEqual((r['open_total'], r['not_on_invoices'], r['balance']), (D('400'), D('600'), D('1000')))

    def test_the_aging_screen_shows_them(self):
        save(DataImport.CUSTOMERS, [['عميل الشاشة', '', '', '', '', '', '', '', 700, '']])
        save(DataImport.INVOICES, [['بيع', 'OLD-5', '2025-12-01', 'عميل الشاشة', '', 700, 0, '']])
        p = Partner.objects.get(name='عميل الشاشة')
        login(self.client, self.w.admin)
        r = self.client.get(reverse('partners:aging_report') + f'?partner={p.pk}')
        self.assertContains(r, 'OLD-5')
        self.assertContains(r, 'البرنامج القديم')
        self.assertContains(r, reverse('partners:legacy_invoice_detail', args=[LegacyInvoice.objects.get().pk]))
