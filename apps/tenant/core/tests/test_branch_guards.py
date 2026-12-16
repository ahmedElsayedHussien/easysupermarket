"""Guard: a branch-limited user never reaches another branch's document by its number.

A user of branch B holding EVERY permission (a branch manager, not an admin) requests every URL of the tenant site that
carries an id, GET and POST, with a document of branch A. The only right answers:

* 404 or 403, or
* a redirect that tells him nothing about the document: the same one he gets for a number that does not exist, or one
  whose message says it is the branch.

A 200, a redirect that differs from the missing number's (the view found the document and refused for another reason:
it never looked at the branch), or a single INSERT / UPDATE / DELETE on the company's tables = a failure.

A new URL with an id must be added to TARGETS (its branch-A document) or to COMPANY_WIDE with the reason it has no
branch — an unlisted one fails. The documents come from the demo company (core.demo_data: three months of real work in
«الفرع الرئيسي» and «فرع المعادي»), plus the kinds the demo does not make."""
import datetime
import re
from decimal import Decimal as D

from django.contrib.auth.models import Permission
from django.db import connection, transaction
from django.test import TestCase
from django.urls import URLPattern, URLResolver, get_resolver, reverse

from apps.tenant.core.tests.factories import login, make_user

MISSING = 987654321                 # a number no table reaches

_PARTNER = 'العملاء والموردين على مستوى الشركة: رصيد الطرف واحد في كل الفروع'
_PRICES = 'قوايم الأسعار والعروض والقطاعات على مستوى الشركة'
_REPORT = 'تقرير محفوظ = إعدادات عرض بس، والداتا بتتفلتر بفرع اللي فاتحه'
# URLs whose record belongs to the whole company, each with its reason
COMPANY_WIDE = {
    'inventory:product_update': 'المنتج على مستوى الشركة (الأرصدة بس هي اللي بالفرع)',
    'inventory:product_opening_stock': 'الرقم رقم منتج، والمنتج على مستوى الشركة',
    'inventory:api_product_opening_stock': 'الرقم رقم منتج، والمنتج على مستوى الشركة',
    'inventory:category_update': 'الأقسام على مستوى الشركة',
    'inventory:uom_update': 'وحدات القياس على مستوى الشركة',
    'partners:partner_edit': _PARTNER, 'partners:partner_suspension': _PARTNER, 'partners:partner_ledger': _PARTNER,
    'partners:partner_invoices_statement': _PARTNER, 'partners:partner_ledger_export_excel': _PARTNER,
    'advanced_reports:saved': _REPORT, 'advanced_reports:saved_update': _REPORT, 'advanced_reports:saved_delete': _REPORT,
    'pricing:sector_edit': _PRICES, 'pricing:sector_delete': _PRICES, 'pricing:pricelist_detail': _PRICES,
    'pricing:pricelist_edit': _PRICES, 'pricing:pricelist_delete': _PRICES, 'pricing:pricelist_item_add': _PRICES,
    'pricing:pricelist_item_delete': _PRICES, 'pricing:promotion_edit': _PRICES, 'pricing:promotion_toggle': _PRICES,
    'pricing:promotion_delete': _PRICES,
    'accounting:account_update': 'شجرة الحسابات على مستوى الشركة',
    'accounting:payment_method_update': 'طرق الدفع على مستوى الشركة',
    'accounting:eservice_rule_update': 'قواعد عمولة الخدمات على مستوى الشركة',
    'accounting:eservice_rule_delete': 'قواعد عمولة الخدمات على مستوى الشركة',
    'einvoicing:api_signed': 'واجهة برنامج التوقيع: بتوكن الشركة مش بمستخدم (test_tenant_isolation)',
    'rentals:equipment_edit': 'المعدات على مستوى الشركة (عقد الإيجار هو اللي له فرع)',
    'invoicing:rep_app_customer': 'العملاء على مستوى الشركة، والصفحة بتعرض فواتير وتحصيلات المندوب نفسه بس',
    'maintenance:commission_rule_delete': 'قواعد عمولات الفنيين على مستوى الشركة',
}


def id_urls():
    """The names of every URL of config.urls whose view is in apps/tenant and whose path carries an int."""
    out = set()

    def walk(patterns, prefix, ns):
        for p in patterns:
            if isinstance(p, URLResolver):
                walk(p.url_patterns, prefix + str(p.pattern), f'{p.namespace}:' if p.namespace else ns)
            elif isinstance(p, URLPattern) and '<int:' in prefix + str(p.pattern):
                view = getattr(p.callback, 'view_class', p.callback)
                if view.__module__.startswith('apps.tenant'):
                    out.add(ns + (p.name or ''))
    walk(get_resolver('config.urls').url_patterns, '', '')
    return out


class Documents:
    """The branch-A documents the URLs are tried with (A = the demo's main branch)."""

    def __init__(self):
        from apps.tenant.core.models import Branch, Employee
        from apps.tenant.accounting.models import Treasury
        from apps.tenant.inventory.models import Product, Warehouse
        from apps.tenant.invoicing.models import SalesRep
        from apps.tenant.partners.models import Partner
        self.today = datetime.date.today()
        self.a = Branch.objects.get(code='MAIN')
        self.b = Branch.objects.get(code='MAADI')
        self.box = Treasury.objects.get(branch=self.a, name='خزنة الفرع الرئيسي')
        self.wh = Warehouse.objects.get(code='WH-MAIN')
        self.customer = Partner.objects.filter(partner_type='CUSTOMER').order_by('pk').first()
        self.supplier = Partner.objects.filter(partner_type='SUPPLIER').order_by('pk').first()
        self.product = Product.objects.filter(batches__warehouse=self.wh).first()
        self.clerk = Employee.objects.filter(branch=self.a, role='CASHIER').first()
        self.clerk_user = self.clerk.user
        self.rep = SalesRep.objects.get(employee__branch=self.a)
        self.money()
        self.assets()
        self.others()
        self.from_the_demo()

    def money(self):
        from apps.tenant.accounting.models import (
            Account, BankAccount, BankReconciliation, Cheque, Custody, EServiceTransaction, EWallet, Expense,
            InternalTransfer, JournalEntry, JournalItem, POSMachine, Voucher)
        a, today, acc = self.a, self.today, lambda code: Account.objects.get(code=code)
        self.bank = BankAccount.objects.create(name='بنك الفرع الرئيسي', branch=a)
        self.ewallet = EWallet.objects.create(name='محفظة الفرع الرئيسي', branch=a)
        self.voucher = Voucher.objects.create(
            voucher_type=Voucher.RECEIPT, amount=D('10'), partner=self.customer, treasury=self.box, branch=a,
            account=self.customer.receivable_account, payment_method=Voucher.CASH, description='مسودة')
        self.expense = Expense.objects.create(branch=a, expense_account=acc('5241'), payment_account=self.box.account,
                                              amount=D('5'), description='مسودة')
        self.transfer = InternalTransfer.objects.create(
            amount=D('5'), from_account_type='TREASURY', from_treasury=self.box, to_account_type='BANK',
            to_bank_account=self.bank, description='مسودة')
        self.entry = JournalEntry.objects.create(date=today, reference='GUARD-DRAFT', description='مسودة', branch=a)
        JournalItem.objects.create(entry=self.entry, account=self.box.account, debit=D('1'), credit=D('0'))
        JournalItem.objects.create(entry=self.entry, account=acc('3100'), debit=D('0'), credit=D('1'))
        received = dict(cheque_type='RECEIVABLE', amount=D('50'), received_date=today, due_date=today,
                        partner=self.customer, treasury=self.box, drawer_bank_name='بنك')
        self.cheque_in = Cheque.objects.create(cheque_number='G-1', **received)
        self.cheque_in.action_receive()
        self.cheque_bounced = Cheque.objects.create(cheque_number='G-2', **received)
        self.cheque_bounced.action_receive()
        Cheque.objects.get(pk=self.cheque_bounced.pk).action_bounce(bounce_reason='رصيد', bounce_date=today)
        self.cheque_out = Cheque.objects.create(
            cheque_type='PAYABLE', cheque_number='G-3', amount=D('50'), received_date=today, due_date=today,
            partner=self.supplier, bank_account=self.bank)
        self.cheque_out.action_issue()
        self.reconciliation = BankReconciliation.objects.create(bank_account=self.bank, statement_date=today,
                                                                statement_balance=D('0'))
        self.machine = POSMachine.objects.filter(branch=a).first()
        self.eservice = EServiceTransaction.objects.create(
            transaction_type='CASH_IN', pos_machine=self.machine, treasury=self.box, principal_amount=D('10'))
        self.custody = Custody.objects.create(employee=self.clerk, treasury=self.box, amount=D('10'), purpose='عهدة')

    def assets(self):
        from apps.tenant.accounting.models import Account, FixedAsset, Loan, LoanInstallment
        acc = lambda code: Account.objects.get(code=code)
        self.asset = FixedAsset.objects.create(
            code='FA-G', name='أصل', branch=self.a, purchase_date=self.today, purchase_cost=D('100'),
            asset_account=acc('1215'), accumulated_depreciation_account=acc('1220'),
            depreciation_expense_account=acc('5220'))
        self.loan = Loan.objects.create(
            code='LN-G', name='قرض', lender_name='بنك', branch=self.a, principal_amount=D('100'),
            total_amount=D('100'), start_date=self.today, first_due_date=self.today, loan_account=acc('2110'),
            interest_expense_account=acc('5241'))
        self.installment = LoanInstallment.objects.create(
            loan=self.loan, installment_number=99, due_date=self.today, principal_amount=D('100'), total_amount=D('100'))

    def others(self):
        from apps.tenant.accounting.models import StockValueAlert
        from apps.tenant.hr.models import AttendanceImport, EmployeeLoan, LoanRequest
        from apps.tenant.inventory.models import StockAdjustment
        from apps.tenant.invoicing.models import LoadingOrder, PurchaseOrder, Quotation, UnloadingOrder
        from apps.tenant.maintenance.models import MaintenanceTicket, TicketPart
        from apps.tenant.rentals.models import Equipment, Rental
        a, today = self.a, self.today
        self.quotation = Quotation.objects.create(partner=self.customer, branch=a, warehouse=self.wh)
        self.po = PurchaseOrder.objects.create(number='PO-GUARD', supplier=self.supplier, branch=a, warehouse=self.wh)
        self.alert = StockValueAlert.objects.create(date=today, gap=D('1'), warehouse=self.wh, product=self.product)
        self.loan_request = LoanRequest.objects.create(employee=self.clerk, amount=D('100'))
        self.employee_loan = EmployeeLoan.objects.create(
            employee=self.clerk, amount=D('100'), monthly_installment=D('100'), start_year=today.year,
            start_month=today.month, treasury=self.box)
        self.attendance_import = AttendanceImport.objects.create(
            file_name='a.xlsx', file_hash='g' * 10, date_from=today, date_to=today, created_by=self.clerk_user)
        self.adjustment = StockAdjustment.objects.create(adjustment_type='OUT', warehouse=self.wh, reason='مسودة')
        self.ticket = MaintenanceTicket.objects.create(branch=a, customer=self.customer, device_model='جهاز',
                                                       issue_description='عطل')
        self.part = TicketPart.objects.create(ticket=self.ticket, product=self.product, warehouse=self.wh,
                                              quantity=D('1'), selling_price=D('5'))
        equipment = Equipment.objects.create(name='خلاطة', code='EQ-G', daily_rate=D('10'))
        self.rental = Rental.objects.create(equipment=equipment, customer=self.customer, days_rented=1, start_date=today,
                                            payment_method='CASH', treasury=self.box)
        self.loading = LoadingOrder.objects.create(number='LO-GUARD', rep=self.rep, from_warehouse=self.wh,
                                                   to_warehouse=self.rep.van_warehouse)
        self.unloading = UnloadingOrder.objects.create(number='UO-GUARD', rep=self.rep, to_warehouse=self.wh,
                                                       from_warehouse=self.rep.van_warehouse)

    def from_the_demo(self):
        from apps.tenant.accounting.allocation_services import allocate
        from apps.tenant.accounting.models import Voucher
        from apps.tenant.einvoicing.models import EInvoiceLog
        from apps.tenant.hr.models import Payroll, PayrollPayment
        from apps.tenant.inventory.models import StockTransfer
        from apps.tenant.invoicing.models import POSSession
        self.sale = self.invoice(invoice_type='SALE')
        self.purchase = self.invoice(invoice_type='PURCHASE')
        self.service = self.invoice(invoice_type='SERVICE')
        self.sale_return = self.invoice(invoice_type='RETURN_SALE')
        self.pos_sale = self.invoice(invoice_type='SALE', pos_session__isnull=False)
        self.rep_sale = self.invoice(invoice_type='SALE', source='REP_APP')
        self.rep_day = self.rep.days.filter(status='CLOSED').first()
        self.sale_entry = self.sale.journal_entry
        self.log = EInvoiceLog.objects.filter(invoice__branch=self.a).order_by('-pk').first()
        self.shift = POSSession.objects.filter(branch=self.a).order_by('-pk').first()
        self.payroll = Payroll.objects.filter(employee__branch=self.a).first()
        self.salary_payment = PayrollPayment.objects.first()
        # inside branch A (the van loading): a transfer to B is rightly B's as well
        self.stock_transfer = StockTransfer.objects.filter(from_warehouse__branch=self.a,
                                                           to_warehouse__branch=self.a).first()
        receipt = Voucher.objects.filter(branch=self.a, voucher_type=Voucher.RECEIPT, status=Voucher.POSTED,
                                         description='تحصيل دفعة').first()
        credit_sale = self.invoice(invoice_type='SALE', partner=receipt.partner, payment_type='CREDIT')
        self.settlement = allocate(receipt, {credit_sale: D('1')})[0]

    def invoice(self, **kw):
        from apps.tenant.invoicing.models import Invoice
        return Invoice.objects.filter(branch=self.a, status='POSTED', **kw).order_by('-pk').first()


# --- the documents of each URL: the path's arguments, by the names of the Documents' attributes -----------------------
def pk(*attrs, arg='pk'):
    return lambda d: [{arg: getattr(d, attr).pk} for attr in attrs]


def settling(d):
    return [{'source_type': 'voucher', 'source_id': d.voucher.pk}, {'source_type': 'cheque', 'source_id': d.cheque_in.pk},
            {'source_type': 'cheque', 'source_id': d.cheque_out.pk},
            {'source_type': 'return', 'source_id': d.sale_return.pk}]


def settled(d):
    return [{'source_type': 'voucher', 'source_id': d.settlement.voucher_id, 'invoice_id': d.settlement.invoice_id}]


def boxes(d):
    return [{'kind': 'treasury', 'pk': d.box.pk}, {'kind': 'bank', 'pk': d.bank.pk}, {'kind': 'ewallet', 'pk': d.ewallet.pk}]


def urls(prefix, names, target):
    return {f'{prefix}:{n}': target for n in names.split()}


TARGETS = {
    **urls('core', 'branch_update branch_delete', pk('a')),
    **urls('core', 'user_update', pk('clerk_user')),
    **urls('core', 'report_shift_detail report_shift_detail_excel report_shift_detail_api', pk('shift')),
    **urls('invoicing', 'pos_shift_charge_cashier', pk('shift')),
    **urls('invoicing', 'office_sale_edit', pk('sale')),
    **urls('invoicing', 'rep_detail rep_route', pk('rep')),
    **urls('invoicing', 'loading_detail loading_print rep_app_loading_order', pk('loading')),
    **urls('invoicing', 'unloading_detail rep_app_unloading_order', pk('unloading')),
    **urls('invoicing', 'rep_day_detail rep_day_print', pk('rep_day')),
    **urls('invoicing', 'rep_app_invoice', pk('rep_sale')),
    **urls('invoicing', 'purchase_order_detail', pk('po')),
    **urls('invoicing', 'confirm_invoice process_invoice_return invoice_detail update_invoice_payment_method '
                        'cancel_invoice closed_shift_payment_correction receipt',
           pk('sale', 'pos_sale', 'purchase', 'service', arg='invoice_id')),
    **urls('invoicing', 'quotation_detail quotation_edit quotation_delete quotation_confirm quotation_convert '
                        'quotation_print', pk('quotation', arg='quotation_id')),
    **urls('inventory', 'stock_transfer_detail', pk('stock_transfer')),
    **urls('inventory', 'warehouse_update warehouse_delete', pk('wh')),
    **urls('inventory', 'adjustment_detail adjustment_confirm adjustment_delete', pk('adjustment')),
    **urls('accounting', 'journal_detail journal_reverse journal_delete_draft', pk('entry', 'sale_entry')),
    **urls('accounting', 'treasury_update treasury_delete', pk('box')),
    **urls('accounting', 'money_box_adjust_opening', boxes),
    **urls('accounting', 'bank_update bank_delete', pk('bank')),
    **urls('accounting', 'ewallet_update ewallet_delete', pk('ewallet')),
    **urls('accounting', 'expense_detail expense_confirm expense_delete', pk('expense')),
    **urls('accounting', 'voucher_detail voucher_update voucher_confirm voucher_unlink_shift voucher_cancel',
           pk('voucher')),
    **urls('accounting', 'pos_machine_detail pos_machine_update', pk('machine')),
    **urls('accounting', 'eservice_detail eservice_post eservice_cancel', pk('eservice')),
    **urls('accounting', 'settle', settling),
    **urls('accounting', 'unsettle change_settlement', settled),
    **urls('accounting', 'bank_reconciliation_detail', pk('reconciliation')),
    **urls('accounting', 'stock_value_alert_review', pk('alert')),
    **urls('accounting', 'custody_detail', pk('custody')),
    **urls('accounting', 'transfer_detail transfer_confirm transfer_cancel transfer_receive transfer_reject',
           pk('transfer')),
    **urls('accounting', 'cheque_detail cheque_collect cheque_bounce cheque_clear_payable cheque_cancel_payable '
                         'cheque_revert cheque_cancel_receivable cheque_represent',
           pk('cheque_in', 'cheque_bounced', 'cheque_out')),
    **urls('accounting', 'fixed_asset_detail fixed_asset_update fixed_asset_dispose fixed_asset_revert_depreciation '
                         'fixed_asset_revert_disposal', pk('asset')),
    **urls('accounting', 'loan_detail loan_revert_installment', pk('loan')),
    **urls('accounting', 'loan_installment_pay', pk('installment')),
    **urls('einvoicing', 'approve_invoice confirm_eta_submission resend_invoice refresh_eta_status cancel_eta_document',
           pk('log', arg='log_id')),
    **urls('rentals', 'rental_detail rental_print rental_return', pk('rental')),
    **urls('maintenance', 'ticket_detail ticket_edit add_part deliver_ticket cancel_ticket revert_delivery',
           pk('ticket')),
    **urls('maintenance', 'delete_part', pk('part', arg='part_pk')),
    **urls('maintenance', 'get_warehouse_products', pk('wh', arg='warehouse_id')),
    **urls('hr', 'attendance_import_undo', pk('attendance_import')),
    **urls('hr', 'loan_request_decide', pk('loan_request')),
    **urls('hr', 'employee_file end_of_service', pk('clerk')),
    **urls('hr', 'loan_cancel', pk('employee_loan')),
    **urls('hr', 'payroll_confirm payroll_revert', pk('payroll')),
    **urls('hr', 'payroll_payment_revert', pk('salary_payment')),
}
# refused because of WHO did it, not the branch: the redirect's message says so
PERSONAL = {
    'hr:attendance_import_undo': 'التراجع عن الاستيراد للي عمله أو لمدير النظام بس',
}
# a page that reads its body before the document: a body that gets it there
BODIES = {
    'invoicing:process_invoice_return': {'items': [{'line_id': 1, 'quantity': '1'}], 'payment_type': 'CREDIT'},
}
REP_APP = [n for n in TARGETS if n.startswith('invoicing:rep_app_')]

# what is written on every request, whatever the page: the session, the login time
HOUSEKEEPING = re.compile(r'django_session|"auth_user" SET "last_login"|axes_')


class BranchWallTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        from apps.tenant.core.demo_data import setup_demo_data
        from apps.tenant.invoicing.models import SalesRep
        setup_demo_data(with_transactions=True, log=lambda *a: None)
        cls.docs = Documents()
        cls.user = make_user('manager_b', role='MANAGER', branch=cls.docs.b)
        cls.rep_user = make_user('rep_b', role='SALES_REP', branch=cls.docs.b)
        for user in (cls.user, cls.rep_user):
            user.user_permissions.set(Permission.objects.all())
        SalesRep.objects.create(employee=cls.rep_user.employee_profile)

    def test_every_url_with_an_id_is_listed_once(self):
        names = id_urls()
        self.assertGreater(len(names), 120)                                   # really walking the site
        listed, both = set(TARGETS) | set(COMPANY_WIDE), set(TARGETS) & set(COMPANY_WIDE)
        self.assertEqual((sorted(names - listed), sorted(listed - names), sorted(both)), ([], [], []),
                         'رابط فيه رقم مش متسجّل (زوّده في TARGETS بمستند من فرع تاني، أو في COMPANY_WIDE بسبب) / متسجّل '
                         'ومش موجود / متسجّل في الاتنين')

    def ask(self, method, name, kwargs):
        """(status, where it redirects, its messages, what it wrote) — everything rolled back."""
        written = []

        def watch(execute, sql, params, many, context):
            if re.match(r'\s*(INSERT|UPDATE|DELETE)\b', sql, re.I) and not HOUSEKEEPING.search(sql):
                written.append(sql[:140])
            return execute(sql, params, many, context)
        with transaction.atomic():
            with connection.execute_wrapper(watch):
                body = {'data': BODIES[name], 'content_type': 'application/json'} if name in BODIES else {}
                r = getattr(self.client, method)(reverse(name, kwargs=kwargs), **(body if method == 'post' else {}))
            storage = getattr(r.wsgi_request, '_messages', None)
            said = [str(m) for m in getattr(storage, '_queued_messages', [])]
            transaction.set_rollback(True)
        return r.status_code, r.headers.get('Location', ''), said, written

    def verdict(self, method, name, kwargs):
        status, to, said, written = self.ask(method, name, kwargs)
        if written:
            return f'كتب في الداتا: {written[0]}'
        if status in (403, 404, 405):                     # 405: the page has no such method
            return 'ok'
        if status not in (301, 302, 303):
            return str(status)
        if any('فرع' in m or PERSONAL.get(name, 'فرع') in m for m in said):
            return 'ok'
        first = next(k for k, v in kwargs.items() if isinstance(v, int))
        missing = self.ask(method, name, {**kwargs, first: MISSING})
        if (missing[0], missing[1].replace(str(MISSING), str(kwargs[first])), missing[2]) == (status, to, said):
            return 'ok'
        return f'{status} → {to} {said}، ورقم مش موجود: {missing[0]} → {missing[1]} {missing[2]}'

    def sweep(self, user, names):
        login(self.client, user)
        self.client.raise_request_exception = False
        leaks = []
        for name in names:
            for kwargs in TARGETS[name](self.docs):
                for method in ('get', 'post'):
                    v = self.verdict(method, name, kwargs)
                    if v != 'ok':
                        leaks.append(f'{method.upper()} {name} {kwargs}: {v}')
        self.assertEqual(leaks, [], 'مستخدم فرع وصل لمستند فرع تاني:\n' + '\n'.join(leaks))

    def test_a_branch_manager_is_shut_out_of_another_branch(self):
        from apps.tenant.core.access import is_tenant_admin
        self.assertFalse(is_tenant_admin(self.user))
        self.assertTrue(self.user.has_perms(['accounting.view_cheque', 'accounting.revert_cheque', 'hr.view_payroll']))
        self.sweep(self.user, [n for n in TARGETS if n not in REP_APP])

    def test_a_rep_is_shut_out_of_another_branchs_rep_documents(self):
        self.sweep(self.rep_user, REP_APP)

    def test_his_own_branch_still_opens(self):
        """The same user, the same screens, his own branch's documents: the wall is the branch, not the user."""
        from apps.tenant.invoicing.models import Invoice, POSSession
        login(self.client, self.user)
        sale = Invoice.objects.filter(branch=self.docs.b, invoice_type='SALE', status='POSTED').first()
        shift = POSSession.objects.filter(branch=self.docs.b).first()
        for url in (reverse('invoicing:invoice_detail', args=[sale.pk]), reverse('core:report_shift_detail', args=[shift.pk]),
                    reverse('accounting:journal_detail', args=[sale.journal_entry_id])):
            self.assertEqual(self.client.get(url).status_code, 200, url)
