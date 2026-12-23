"""Guard: a branch-limited user never reaches another branch's document by its number.

A user of branch B holding EVERY permission (a branch manager, not an admin) requests every URL of the tenant site that
carries an id, GET and POST, with a document of branch A. The only right answers:

* 404 or 403, or
* a redirect that tells him nothing about the document: the same one he gets for a number that does not exist, or one
  whose message says it is the branch.

A 200, a redirect that differs from the missing number's (the view found the document and refused for another reason:
it never looked at the branch), or a single INSERT / UPDATE / DELETE on the company's tables = a failure.

The lists are guarded the same way (ListTests): every page without an id is in LISTS (with branch-A documents the admin
does see in it and the user of B does not, on the page and in its Excel) or in NOT_LISTS with the reason it lists no
document of a branch; an unlisted one fails.

A new URL with an id must be added to TARGETS (its branch-A document) or to COMPANY_WIDE with the reason it has no
branch — an unlisted one fails. The documents come from the demo company (core.demo_data: three months of real work in
«الفرع الرئيسي» and «فرع المعادي»), plus the kinds the demo does not make."""
import datetime
import io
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
    'partners:legacy_invoice_detail': 'أرشيف فواتير البرنامج القديم على مستوى الشركة (من غير فرع)',
    'partners:data_import_undo': 'نقل البيانات (العملاء / الموردين / الحسابات) على مستوى الشركة — للمدير بس',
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


def plain_urls():
    """The names of every URL of config.urls whose view is in apps/tenant and whose path carries no argument."""
    out = set()

    def walk(patterns, prefix, ns):
        for p in patterns:
            path = prefix + str(p.pattern)
            if isinstance(p, URLResolver):
                walk(p.url_patterns, path, f'{p.namespace}:' if p.namespace else ns)
            elif isinstance(p, URLPattern) and '<' not in path:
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
        for user, name in ((self.clerk_user, 'GUARD-CLERK'), (self.rep.employee.user, 'GUARD-REP')):
            user.first_name, user.last_name = name, ''
            user.save()
        self.money()
        self.assets()
        self.others()
        self.from_the_demo()

    def money(self):
        from apps.tenant.accounting.models import (
            Account, BankAccount, BankReconciliation, Cheque, ChequeBook, Custody, EServiceTransaction, EWallet, Expense,
            InternalTransfer, JournalEntry, JournalItem, POSMachine, Voucher)
        a, today, acc = self.a, self.today, lambda code: Account.objects.get(code=code)
        self.bank = BankAccount.objects.create(name='بنك الفرع الرئيسي', branch=a)
        self.ewallet = EWallet.objects.create(name='محفظة الفرع الرئيسي', branch=a)
        self.voucher = Voucher.objects.create(
            voucher_type=Voucher.RECEIPT, amount=D('10'), partner=self.customer, treasury=self.box, branch=a,
            account=self.customer.receivable_account, payment_method=Voucher.CASH, description='مسودة')
        self.payment = Voucher.objects.create(
            voucher_type=Voucher.PAYMENT, amount=D('10'), partner=self.supplier, treasury=self.box, branch=a,
            account=self.supplier.payable_account, payment_method=Voucher.CASH, description='مسودة')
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
        self.cheque_in = Cheque.objects.create(cheque_number='GUARD-CHQ-1', **received)
        self.cheque_in.action_receive()
        self.cheque_bounced = Cheque.objects.create(cheque_number='GUARD-CHQ-2', **received)
        self.cheque_bounced.action_receive()
        Cheque.objects.get(pk=self.cheque_bounced.pk).action_bounce(bounce_reason='رصيد', bounce_date=today)
        self.cheque_out = Cheque.objects.create(
            cheque_type='PAYABLE', cheque_number='GUARD-CHQ-3', amount=D('50'), received_date=today, due_date=today,
            partner=self.supplier, bank_account=self.bank)
        self.cheque_out.action_issue()
        self.reconciliation = BankReconciliation.objects.create(bank_account=self.bank, statement_date=today,
                                                                statement_balance=D('0'))
        self.machine = POSMachine.objects.filter(branch=a).first()
        self.eservice = EServiceTransaction.objects.create(
            transaction_type='CASH_IN', pos_machine=self.machine, treasury=self.box, principal_amount=D('10'))
        self.custody = Custody.objects.create(employee=self.clerk, treasury=self.box, amount=D('10'), purpose='عهدة')
        self.cheque_book = ChequeBook.objects.create(bank_account=self.bank, book_number='GUARD-BOOK', start_number=1,
                                                     end_number=9, current_number=1)

    def assets(self):
        from apps.tenant.accounting.models import Account, FixedAsset, Loan, LoanInstallment
        acc = lambda code: Account.objects.get(code=code)
        self.asset = FixedAsset.objects.create(
            code='GUARD-ASSET', name='أصل', branch=self.a, purchase_date=self.today, purchase_cost=D('100'),
            asset_account=acc('1215'), accumulated_depreciation_account=acc('1220'),
            depreciation_expense_account=acc('5220'))
        self.loan = Loan.objects.create(
            code='GUARD-LOAN', name='قرض', lender_name='بنك', branch=self.a, principal_amount=D('100'),
            total_amount=D('100'), start_date=self.today, first_due_date=self.today, loan_account=acc('2110'),
            interest_expense_account=acc('5241'))
        self.installment = LoanInstallment.objects.create(
            loan=self.loan, installment_number=99, due_date=self.today, principal_amount=D('100'), total_amount=D('100'))

    def others(self):
        from apps.tenant.accounting.models import StockValueAlert
        from apps.tenant.hr.models import AttendanceImport, EmployeeLoan, LeaveRequest, LeaveType, LoanRequest
        from apps.tenant.inventory.models import StockAdjustment
        from apps.tenant.invoicing.models import LoadingOrder, PurchaseOrder, Quotation, UnloadingOrder, VanConditionChange
        from apps.tenant.maintenance.models import MaintenanceTicket, TicketPart
        from apps.tenant.rentals.models import Equipment, Rental
        a, today = self.a, self.today
        self.quotation = Quotation.objects.create(partner=self.customer, branch=a, warehouse=self.wh)
        self.po = PurchaseOrder.objects.create(number='PO-GUARD', supplier=self.supplier, branch=a, warehouse=self.wh)
        self.alert = StockValueAlert.objects.create(date=today, gap=D('1'), warehouse=self.wh, product=self.product,
                                                    reference='GUARD-ALERT')
        self.loan_request = LoanRequest.objects.create(employee=self.clerk, amount=D('100'))
        self.leave = LeaveRequest.objects.create(
            employee=self.clerk, leave_type=LeaveType.objects.create(name='GUARD'), start_date=today, end_date=today,
            reason='GUARD-LEAVE')
        self.employee_loan = EmployeeLoan.objects.create(
            employee=self.clerk, amount=D('100'), monthly_installment=D('100'), start_year=today.year,
            start_month=today.month, treasury=self.box)
        self.attendance_import = AttendanceImport.objects.create(
            file_name='guard-a.xlsx', file_hash='g' * 10, date_from=today, date_to=today, created_by=self.clerk_user)
        self.adjustment = StockAdjustment.objects.create(adjustment_type='OUT', warehouse=self.wh, reason='GUARD-ADJ')
        from apps.tenant.core.tests.factories import test_reason
        from apps.tenant.inventory.models import DamagedDisposal, Warehouse
        self.damaged_wh = Warehouse.objects.create(name='GUARD-DMG-A', code='GUARD-DMG-A', branch=self.a, is_damaged=True)
        self.disposal = DamagedDisposal.objects.create(warehouse=self.damaged_wh, reason=test_reason('STOCK_ADJ'))
        self.ticket = MaintenanceTicket.objects.create(branch=a, customer=self.customer, device_model='GUARD-DEVICE',
                                                       issue_description='عطل')
        self.part = TicketPart.objects.create(ticket=self.ticket, product=self.product, warehouse=self.wh,
                                              quantity=D('1'), selling_price=D('5'), actual_cost=D('2'))
        equipment = Equipment.objects.create(name='GUARD-MIXER', code='EQ-G', daily_rate=D('10'))
        self.rental = Rental.objects.create(equipment=equipment, customer=self.customer, days_rented=1,
                                            start_date=today - datetime.timedelta(days=5),
                                            payment_method='CASH', treasury=self.box)
        self.van_change = VanConditionChange.objects.create(
            rep=self.rep, kind=VanConditionChange.RESTORE_SOUND, product=self.product, quantity=D('1'),
            reason='GUARD-VAN')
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
        from apps.tenant.invoicing.rep_shortage import create_shortage_invoice, stock_rows
        row = stock_rows(self.rep, 'VAN')[0]
        self.shortage = create_shortage_invoice(self.rep, 'VAN', [{'product_id': row['product'].pk, 'qty': 1}])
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

    def marks(self):
        """{attribute: what a page shows of that branch-A document} — numbers and names found nowhere else."""
        fields = {
            'invoice_number': 'sale purchase service sale_return pos_sale rep_sale shortage',
            'voucher_number': 'voucher payment', 'expense_number': 'expense', 'transfer_number': 'transfer',
            'reference': 'entry sale_entry alert', 'cheque_number': 'cheque_in cheque_bounced cheque_out',
            'book_number': 'cheque_book', 'transaction_number': 'eservice', 'code': 'asset loan',
            'number': 'custody po loading unloading stock_transfer disposal', 'quotation_number': 'quotation',
            'reason': 'adjustment leave van_change', 'device_model': 'ticket', 'file_name': 'attendance_import'}
        out = {attr: str(getattr(getattr(self, attr), field)) for field, attrs in fields.items() for attr in attrs.split()}
        return {**out, 'clerk': 'GUARD-CLERK', 'rep': 'GUARD-REP'}

    def own_side(self, user):
        """The user of B's own things (the forms' positive control) and A's (``their``)."""
        from types import SimpleNamespace
        from apps.tenant.accounting.models import BankAccount, EWallet, Treasury
        from apps.tenant.core.tests.factories import make_product, test_reason
        from apps.tenant.inventory.models import Warehouse
        from apps.tenant.invoicing.models import SalesRep
        from apps.tenant.maintenance.models import MaintenanceTicket
        from apps.tenant.rentals.models import Equipment
        b = self.b
        self.their = Side(self.a, self.wh, self.box, self.bank, self.ewallet)
        self.own = Side(b, Warehouse.objects.get(code='WH-MAADI'), Treasury.objects.get(branch=b, name='خزنة المعادي'),
                        BankAccount.objects.create(name='بنك المعادي', branch=b),
                        EWallet.objects.create(name='محفظة المعادي', branch=b))
        extra = SimpleNamespace(
            employee=user.employee_profile, rep=SalesRep.objects.get(employee__branch=b, employee__user__username__contains='rep_b'),
            equipment=Equipment.objects.create(name='GUARD-EQ-B', code='EQ-GB', daily_rate=D('10')),
            return_reason=test_reason('RETURN'), adjustment_reason=test_reason('STOCK_ADJ'),
            new_product=make_product(name='GUARD-NEW'),
            ticket=MaintenanceTicket.objects.create(branch=b, customer=self.customer, device_model='GUARD-B',
                                                    issue_description='عطل'))
        for k, v in vars(extra).items():
            setattr(self.own, k, v)

    def names(self):
        """Names other branches may rightly meet elsewhere (the chart of accounts, a transfer's other side, the
        company's equipment): looked for only on the pages that list them."""
        return {'box': self.box.name, 'bank': self.bank.name, 'ewallet': self.ewallet.name, 'machine': self.machine.name,
                'wh': self.wh.name, 'rental': 'GUARD-MIXER'}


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
    **urls('invoicing', 'rep_shortage_correct', pk('shortage')),
    **urls('invoicing', 'rep_credit_pay', pk('rep')),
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
    **urls('inventory', 'disposal_detail disposal_cancel', pk('disposal')),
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

# --- the lists: {url: the branch-A documents the admin finds in it and the user of B must not} -------------------------
LISTS = {
    # sales, purchases, shifts
    'invoicing:sales_invoice_list': 'sale pos_sale shortage rep',
    'invoicing:purchase_invoice_list': 'purchase', 'invoicing:purchase_order_list': 'po',
    'invoicing:quotation_list': 'quotation', 'invoicing:recent_transactions_api': 'shortage',
    'core:report_sales_detailed': 'sale pos_sale shortage sale_return', 'core:report_sales_returns': 'sale_return',
    'core:report_detailed_purchases': 'purchase', 'core:report_sales_users': 'clerk rep', 'core:report_shifts': 'clerk',
    'core:admin_dashboard': 'shortage',          # its users: the 5 last logged in, not a list of them
    'einvoicing:invoice_approval_list': 'shortage', 'einvoicing:invoice_history': 'service',
    'core:report_einvoicing': 'service',
    # the sales reps
    'invoicing:rep_list': 'rep', 'invoicing:rep_days': 'rep', 'invoicing:rep_dashboard': 'rep',
    'invoicing:rep_dashboard_data': 'rep', 'invoicing:rep_aging': 'rep', 'invoicing:rep_visits_report': 'rep',
    'invoicing:rep_shortage_report': 'rep', 'invoicing:rep_shortage_invoice': 'rep', 'invoicing:handover_list': 'rep',
    'invoicing:loading_list': 'loading', 'invoicing:unloading_list': 'unloading',
    'invoicing:van_condition_changes': 'van_change', 'core:rep_credit_limits': 'rep',
    # money
    'accounting:receipt_list': 'voucher', 'accounting:payment_list': 'payment', 'accounting:expense_list': 'expense',
    'accounting:transfer_list': 'transfer', 'accounting:cheque_list': 'cheque_in cheque_bounced cheque_out',
    'accounting:cheque_book_list': 'cheque_book', 'accounting:cheque_payable_create': 'cheque_book',
    'accounting:custody_list': 'custody', 'accounting:journal_list': 'entry sale_entry',
    'accounting:accounting_dashboard': 'cheque_out', 'accounting:liquidity_dashboard': 'shortage',
    'accounting:pending_settlements': 'cheque_in cheque_out rep', 'accounting:eservice_dashboard': 'eservice',
    'accounting:eservice_history': 'eservice', 'accounting:stock_value_alerts': 'alert',
    'accounting:treasury_list': 'box', 'accounting:bank_list': 'bank', 'accounting:ewallet_list': 'ewallet',
    'accounting:pos_machine_list': 'machine', 'accounting:bank_reconciliation_list': 'bank',
    'accounting:fixed_asset_list': 'asset', 'accounting:fixed_asset_depreciation_run': 'asset',
    'accounting:loan_list': 'loan', 'core:report_fixed_assets': 'asset', 'core:report_loans': 'loan',
    'core:report_cash_vouchers': 'voucher payment', 'core:report_liquidity_transfers': 'transfer',
    'core:report_liquidity_position': 'box bank ewallet',
    # stock
    'inventory:adjustment_list': 'adjustment', 'inventory:stock_transfer_list': 'stock_transfer',
    'inventory:disposal_list': 'disposal',
    'inventory:dashboard': 'adjustment', 'inventory:warehouse_list': 'wh', 'inventory:opening_stock_list': 'wh',
    'inventory:stock_list': 'wh', 'core:report_item_movement': 'stock_transfer shortage',
    'core:report_warehouse_stock': 'wh',
    # people, maintenance, rentals, the log
    'hr:employee_list': 'clerk rep', 'hr:attendance_manage': 'clerk rep',
    'hr:attendance_import': 'attendance_import', 'hr:leave_list': 'leave', 'hr:loan_list': 'clerk',
    'hr:payroll_list': 'clerk rep', 'core:user_list': 'clerk rep',
    'core:audit_log': 'voucher expense asset loan adjustment clerk',
    'maintenance:ticket_list': 'ticket', 'maintenance:wip_report': 'ticket',
    'rentals:rental_list': 'rental', 'rentals:rental_reports': 'rental', 'rentals:report_overdue_rentals': 'rental',
    'rentals:report_detailed_rentals': 'rental', 'rentals:report_detailed_rentals_excel': 'rental',
}

_FORM = 'شاشة إدخال مش قايمة مستندات'
_COMPANY = 'بيانات على مستوى الشركة، ملهاش فرع'
_PARTNERS = 'العملاء والموردين على مستوى الشركة: رصيد الطرف واحد في كل الفروع'
_SUMS = 'أرقام مجمّعة (أصناف / حسابات)، مفيهاش أرقام مستندات'
_ADMIN = 'للإدارة بس: مستخدم الفرع بيتحوّل منها'
_ACTION = 'أمر أو خطوة: من غير بيانات بترد برسالة أو تحويل، مش بقايمة'
_LOOKUP = 'بحث للشاشات: أصناف وعملاء وأسعار، مش مستندات'
_OWN = 'شاشة الشخص نفسه: بياناته هو بس'
NOT_LISTS = {
    **urls('accounting', 'account_create bank_create cheque_book_create cheque_receivable_create eservice_rule_create '
                         'ewallet_create expense_create fixed_asset_create journal_create loan_create payment_create '
                         'payment_method_create pos_machine_create receipt_create transfer_create treasury_create', _FORM),
    **urls('accounting', 'account_mapping chart_of_accounts eservice_center eservice_rule_list fiscal_years intermediaries '
                         'payment_method_list tax_types', _COMPANY),
    **urls('accounting', 'fixed_asset_register_vs_ledger tax_settlement', _SUMS),
    **urls('accounting', 'account_reactivations_seen eservice_commission setup_default_accounts', _ACTION),
    **urls('accounting', 'partner_open_invoices', 'فواتير الطرف المفتوحة: من غير طرف بترجع فاضية (وبتتفلتر بالفرع)'),
    **urls('advanced_reports', 'index statements statements_ratios', _SUMS),
    **urls('advanced_reports', 'save statements_apply_defaults statements_save', _ACTION),
    **urls('core', 'branch_create reason_list', _COMPANY),
    **urls('inventory', 'disposal_create scrap_sale_create', _FORM),
    **urls('inventory', 'damaged_aging', _SUMS), **urls('core', 'branch_list', 'قايمة الفروع نفسها'),
    **urls('core', 'main_screen reports_index alerts_api', 'روابط وعدّادات، مفيهاش أرقام مستندات'),
    **urls('core', 'pwa_manifest pwa_sw', 'ملفات التطبيق'),
    **urls('core', 'activity_settings setup_wizard branch_status_api encryption_key settings_dashboard system_settings user_create '
                   'warehouses_by_branch_api report_balance_sheet report_cash_flow report_customer_debts report_expenses '
                   'report_general_ledger report_income_statement report_partners report_supplier_debts '
                   'report_trial_balance', _ADMIN),
    **urls('core', 'database_backup database_backup_create database_backup_restore database_backup_copy_dir',
           'النسخ الاحتياطي: لمدير النظام بس (test_backup_restore_safety)'),
    **urls('core', 'report_customer_balances report_supplier_balances', _PARTNERS),
    **urls('core', 'report_inventory_turnover report_inventory_valuation report_item_profitability report_low_stock '
                   'report_overstock report_period_purchases report_product_expiry report_product_purchases '
                   'report_purchase_price_variation report_sales_analysis report_sales_period '
                   'report_sales_product report_slow_moving report_taxes report_treasury report_user_purchases '
                   'report_wastage report_purchase_returns', _SUMS),
    **urls('core', 'report_batch_trace', 'من غير رقم تشغيلة بتفتح فاضية'),
    **urls('einvoicing', 'egs_codes tax_settings received_documents', 'بيانات ملف الشركة الضريبي، مش فرع'),
    **urls('einvoicing', 'api_pending', 'واجهة برنامج التوقيع: بتوكن الشركة مش بمستخدم (test_tenant_isolation)'),
    **urls('einvoicing', 'refresh_all_eta_status reject_received_document sync_eta_documents', _ACTION),
    **urls('hr', 'api_attendance_check payroll_pay payroll_process', _ACTION),
    **urls('hr', 'attendance_dashboard my_portal', _OWN),
    **urls('hr', 'attendance_report', 'أرقام حضور لكل موظف (الديمو مفيهوش أيام شغل في الشهر ده)، وموظفين الفرع متغطيين '
                                      'في hr:employee_list و hr:attendance_manage'), **urls('hr', 'payroll_tax_settings', _COMPANY),
    **urls('inventory', 'adjustment_create product_bulk_import product_create stocktake transfer_stock uom_create '
                        'warehouse_create category_create', _FORM),
    **urls('inventory', 'category_list product_list uom_list product_template_download', _COMPANY),
    **urls('inventory', 'stocktake_sheet', 'كشف جرد أصناف المخزن، مش مستندات'),
    **urls('inventory', 'api_products api_stock_level api_warehouse_stock', _LOOKUP),
    **urls('invoicing', 'office_sale_create purchase_invoice purchase_order_create purchase_order_suggest '
                        'quotation_create sales_return_no_invoice', _FORM),
    **urls('invoicing', 'get_available_serials get_product_last_prices office_sale_customer office_sale_customers '
                        'office_sale_products office_sale_quote office_sale_serials product_by_barcode', _LOOKUP),
    **urls('invoicing', 'complete_sale', _ACTION),
    **urls('invoicing', 'pos pos_close_shift pos_open_shift pos_shift_stats_api shift_report', _OWN),
    **urls('invoicing', 'rep_app_customers rep_app_day rep_app_due rep_app_end_day rep_app_home rep_app_loading '
                        'rep_app_sell rep_app_stock rep_app_unloading rep_app_visits', _OWN),
    **urls('invoicing', 'rep_customer_assignment', _PARTNERS),
    **urls('maintenance', 'commission_report', 'عمولة كل موظف مجمّعة، مفيهاش أرقام مستندات'),
    **urls('maintenance', 'commission_rules', _COMPANY), **urls('maintenance', 'ticket_create', _FORM),
    **urls('partners', 'aging_report customer_list dashboard partner_ledger_index supplier_list', _PARTNERS),
    **urls('partners', 'partner_create', _FORM),
    **urls('partners', 'data_import legacy_invoice_list', 'نقل البيانات وأرشيف البرنامج القديم على مستوى الشركة (من غير فرع)'),
    **urls('pricing', 'api_customer_prices api_resolve_price', _LOOKUP),
    **urls('pricing', 'pricelist_create promotion_create sector_create', _FORM),
    **urls('pricing', 'pricelist_list promotion_list promotion_report sector_list', _COMPANY),
    **urls('rentals', 'equipment_create rental_create', _FORM),
    **urls('rentals', 'equipment_list report_equipment_utilization', 'المعدات على مستوى الشركة (عقد الإيجار هو اللي له فرع)'),
}
# a name of branch A a page rightly shows to everybody, with its reason
SHOWN = {
    'invoicing:rep_customer_assignment': {'rep'},       # the customer is the company's, and his rep is on his card
    'maintenance:ticket_create': {'clerk', 'rep'},      # the technician may come from any branch
    'rentals:rental_reports': {'rental'},               # the company's equipment (its revenue is the branch's)
    'rentals:report_detailed_rentals': {'rental'},      # the equipment filter: the company's equipment
}
# an Excel with no row of the demo's documents (what the page shows is in its filters), with the reason
EMPTY_EXCEL = {'invoicing:rep_visits_report': 'المندوب ملوش خط سير في الديمو، فمفيش زيارات'}
NOT_OPENED = [n for n in NOT_LISTS if 'backup' in n]    # a backup is not something a test starts


# --- the forms: a warehouse / money box of another branch is refused by the server --------------------------------------
class Side:
    """One branch's things a form names: the branch, its warehouse, treasury, bank and e-wallet."""

    def __init__(self, branch, wh, box, bank, wallet):
        self.branch, self.wh, self.box, self.bank, self.wallet = branch, wh, box, bank, wallet


def _day(d):
    return d.today.isoformat()


def _voucher(partner):
    return lambda d, s: {'date': _day(d), 'amount': '10', 'partner': partner(d).pk, 'payment_method': 'CASH',
                         'treasury': s.box.pk, 'paid_cash': '10', 'paid_card': '0', 'paid_ewallet': '0',
                         'paid_bank': '0', 'description': 'GUARD-FORM'}


def _quotation(d, s):
    from apps.tenant.invoicing.forms import QuotationLineFormSet
    p = QuotationLineFormSet().prefix
    return {'partner': d.customer.pk, 'branch': d.b.pk, 'warehouse': s.wh.pk, 'date': _day(d),
            'discount_percentage': '0', f'{p}-TOTAL_FORMS': '1', f'{p}-INITIAL_FORMS': '0',
            f'{p}-0-product': d.product.pk, f'{p}-0-quantity': '1', f'{p}-0-unit_price': '5', f'{p}-0-discount_pct': '0'}


def _items():
    from apps.tenant.accounting.forms import ExpenseItemFormSet
    p = ExpenseItemFormSet().prefix
    return {f'{p}-TOTAL_FORMS': '1', f'{p}-INITIAL_FORMS': '0', f'{p}-0-description': 'بند', f'{p}-0-amount': '5'}


def _acc(code):
    from apps.tenant.accounting.models import Account
    return Account.objects.get(code=code).pk


# url name -> (its path's arguments, the body with a Side's things). The same body with the user's own branch's things
# must write (so the refusal is the branch, not a bad body).
FORMS = {
    'accounting:receipt_create': (None, _voucher(lambda d: d.customer)),
    'accounting:payment_create': (None, _voucher(lambda d: d.supplier)),
    'accounting:expense_create': (None, lambda d, s: {
        'date': _day(d), 'branch': d.b.pk, 'expense_account': _acc('5241'), 'payment_account': s.box.account_id,
        'amount': '5', 'vat_percent': '0', 'withholding_tax_percent': '0', 'description': 'GUARD-FORM',
        **_items()}),
    'accounting:transfer_create': (None, lambda d, s: {
        'date': _day(d), 'amount': '5', 'from_account_type': 'TREASURY', 'from_treasury': s.box.pk,
        'to_account_type': 'BANK', 'to_bank_account': d.own.bank.pk, 'description': 'GUARD-FORM'}),
    'accounting:cheque_receivable_create': (None, lambda d, s: {
        'partner': d.customer.pk, 'cheque_number': f'GUARD-F-{s.box.pk}', 'amount': '10', 'received_date': _day(d),
        'due_date': _day(d), 'drawer_bank_name': 'بنك', 'treasury': s.box.pk}),
    'accounting:fixed_asset_create': (None, lambda d, s: {
        'name': 'GUARD-FORM', 'category': 'OTHER', 'branch': d.b.pk, 'purchase_date': _day(d), 'purchase_cost': '10',
        'salvage_value': '0', 'opening_accumulated_depreciation': '0', 'useful_life_years': '5',
        'depreciation_rate': '20', 'asset_account': _acc('1215'), 'accumulated_depreciation_account': _acc('1220'),
        'depreciation_expense_account': _acc('5220'), 'payment_method_type': 'TREASURY', 'treasury': s.box.pk}),
    'accounting:loan_create': (None, lambda d, s: {
        'name': 'GUARD-FORM', 'loan_type': 'PARTNER_LOAN', 'lender_name': 'شريك', 'branch': d.b.pk,
        'principal_amount': '100', 'total_interest_amount': '0', 'start_date': _day(d), 'installments_count': '1',
        'first_due_date': _day(d), 'loan_account': _acc('2210'), 'interest_expense_account': _acc('5241'),
        'disbursement_destination': 'TREASURY', 'treasury': s.box.pk}),
    'accounting:custody_list': (None, lambda d, s: {
        'employee': d.own.employee.pk, 'treasury': s.box.pk, 'amount': '5', 'purpose': 'GUARD-FORM'}),
    'hr:loan_list': (None, lambda d, s: {
        'employee': d.own.employee.pk, 'amount': '10', 'installments': '1',
        'start': f'{d.today.year}-{d.today.month}', 'treasury': s.box.pk, 'reason': 'GUARD-FORM'}),
    'rentals:rental_create': (None, lambda d, s: {
        'equipment': d.own.equipment.pk, 'customer': d.customer.pk, 'start_date': _day(d), 'days_rented': '1',
        'payment_method': 'CASH', 'treasury': s.box.pk}),
    'invoicing:pos_open_shift': (None, lambda d, s: {'treasury_id': s.box.pk, 'opening_balance': '0'}),
    'invoicing:purchase_invoice': (None, lambda d, s: {
        'supplier_id': d.supplier.pk, 'warehouse_id': s.wh.pk, 'invoice_type': 'PURCHASE', 'payment_type': 'CASH', 'treasury_id': s.box.pk,
        'product_id[]': [d.product.pk], 'quantity[]': ['1'], 'price[]': ['1'], 'uom_id[]': ['']}),
    'invoicing:purchase_order_create': (None, lambda d, s: {
        'supplier': d.supplier.pk, 'warehouse': s.wh.pk, 'expected_date': _day(d), 'product[]': [d.product.pk],
        'qty[]': ['1'], 'price[]': ['5'], 'uom[]': ['']}),
    'invoicing:quotation_create': (None, _quotation),
    'invoicing:sales_return_no_invoice': (None, lambda d, s: {
        'partner_id': d.customer.pk, 'warehouse_id': s.wh.pk, 'payment_type': 'CREDIT',
        'product_ids[]': [d.product.pk], 'quantities[]': ['1'], 'prices[]': ['1'], 'uom_ids[]': [''],
        'reason_id': d.own.return_reason.pk}),
    'invoicing:rep_detail': (lambda d: {'pk': d.own.rep.pk}, lambda d, s: {
        'action': 'settings', 'source_warehouse': s.wh.pk, 'commission_rate': '0', 'monthly_target': '0',
        'is_active': 'on'}),
    'inventory:adjustment_create': (None, lambda d, s: {
        'adjustment_type': 'IN', 'date': _day(d), 'warehouse': s.wh.pk, 'reason': 'GUARD-FORM',
        'product_id[]': [d.product.pk], 'quantity[]': ['1'], 'unit_cost[]': ['5'], 'uom_id[]': [''],
        'reason_id[]': [d.own.adjustment_reason.pk]}),
    'inventory:stocktake': (None, lambda d, s: {
        'warehouse': s.wh.pk, 'reason': 'GUARD-FORM', 'date': _day(d), 'action': 'save',
        'product_id[]': [d.product.pk], 'physical_qty[]': ['1'], 'unit_cost[]': ['']}),
    'inventory:product_opening_stock': (lambda d: {'pk': d.own.new_product.pk}, lambda d, s: {
        'warehouse': s.wh.pk, 'quantity': '1', 'unit_cost': '5', 'reason': 'GUARD-FORM'}),
    'inventory:api_product_opening_stock': (lambda d: {'pk': d.own.new_product.pk}, lambda d, s: {
        'warehouse_id': s.wh.pk, 'quantity': '1', 'unit_cost': '5', 'reason': 'GUARD-FORM'}),
    'inventory:warehouse_create': (None, lambda d, s: {'branch': s.branch.pk, 'name': f'GUARD-WH-{s.branch.pk}',
                                                       'code': f'GW-{s.branch.pk}', 'is_active': 'on'}),
    'maintenance:add_part': (lambda d: {'pk': d.own.ticket.pk}, lambda d, s: {
        'product_id': d.product.pk, 'warehouse_id': s.wh.pk, 'quantity': '1', 'selling_price': '5'}),
}
# cash on these needs an open shift (the test opens one on the user's box)
CASH_IN_A_SHIFT = {'accounting:receipt_create', 'accounting:payment_create', 'rentals:rental_create'}
# forms that pick a warehouse / box whose other-branch refusal is guarded elsewhere, or allowed by design
FORMS_ELSEWHERE = {
    'accounting:cheque_payable_create': 'test_cheque_branches (دفتر شيكات بنك الفرع)',
    'accounting:cheque_collect': 'test_cheque_branches / test_money_access',
    'accounting:loan_installment_pay': 'test_money_access', 'accounting:fixed_asset_dispose': 'test_company_level_records',
    'invoicing:office_sale_create': 'test_office_sale', 'invoicing:complete_sale': 'test_working_branch',
    'invoicing:process_invoice_return': 'test_office_sale', 'invoicing:closed_shift_payment_correction':
        'test_closed_shift_correction', 'inventory:product_bulk_import': 'test_import_warehouse',
    'maintenance:deliver_ticket': 'test_branch_scoping', 'hr:payroll_pay': 'خزن الفرع من parse_source (test_branch_scope)',
    'invoicing:update_invoice_payment_method': 'test_branch_guards: test_payment_method_boxes',
    'inventory:product_create': 'نفس قاعدة product_opening_stock (opening_warehouses بفرع المستخدم)',
    'inventory:disposal_create': 'test_damaged_goods (مخازن التالف بفرع المستخدم: damaged_stores)',
    'inventory:scrap_sale_create': 'test_damaged_goods (scrap_warehouses بفرع المستخدم)',
    'inventory:product_update': 'نفس قاعدة product_opening_stock (opening_warehouses بفرع المستخدم)',
}
FORMS_BY_DESIGN = {
    'inventory:transfer_stock': 'المخزن المستلم ممكن يكون في فرع تاني (تحويل بين الفروع)',
    # accounting:transfer_create too: its destination treasury (cash in transit until the other branch confirms) —
    # its source is in FORMS
    'invoicing:pos_close_shift': 'توريد الدرج لخزنة فرع تاني = تحويل على خطوتين',
}

# what is written on every request, whatever the page: the session, the login time
HOUSEKEEPING = re.compile(r'django_session|"auth_user" SET "last_login"|axes_')


class BranchWallTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        from apps.tenant.core.demo_data import setup_demo_data
        from apps.tenant.invoicing.models import SalesRep
        setup_demo_data(with_transactions=True, log=lambda *a: None, activity='custom')      # every module on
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

    # --- the lists --------------------------------------------------------------------------------------------------
    def test_every_page_without_an_id_is_listed_once(self):
        names = plain_urls()
        self.assertGreater(len(names), 200)                                   # really walking the site
        listed, both = set(LISTS) | set(NOT_LISTS), set(LISTS) & set(NOT_LISTS)
        self.assertEqual((sorted(names - listed), sorted(listed - names), sorted(both)), ([], [], []),
                         'صفحة مش متسجّلة (لو قايمة مستندات زوّدها في LISTS بمستند من فرع تاني، وإلا في NOT_LISTS بسبب) / '
                         'متسجّلة ومش موجودة / متسجّلة في الاتنين')

    def read(self, name):
        """(the page's text, its exports' text or None) as the logged-in user sees them since the demo began; a page
        that does not open (a refusal, a redirect) is ''."""
        since = self.docs.today - datetime.timedelta(days=200)
        period = {k: since.isoformat() for k in ('from', 'date_from', 'start_date')}
        page, exports = self.text(name, period), None
        for param in sorted(set(re.findall(r'\bexport=(\w+)', page)) | set(re.findall(
                r'name="export"[^>]*value="(\w+)"', page))):
            exports = (exports or '') + self.text(name, {**period, 'export': param})
        return page, exports

    def text(self, name, query):
        with transaction.atomic():
            r = self.client.get(reverse(name), query)
            transaction.set_rollback(True)
        self.assertLess(r.status_code, 500, f'{name} {query}')
        if r.status_code != 200:
            return ''
        body = b''.join(r.streaming_content) if r.streaming else r.content
        kind = r.headers.get('Content-Type', '')
        if 'sheet' in kind:
            import openpyxl
            book = openpyxl.load_workbook(io.BytesIO(body), read_only=True)
            return '\n'.join(str(c) for ws in book for row in ws.iter_rows(values_only=True) for c in row if c is not None)
        if 'json' in kind:
            return str(r.json())
        return body.decode('utf-8-sig', 'ignore')

    @staticmethod
    def found(marks, text):
        return {k for k, v in marks.items() if re.search(rf'(?<![\w-]){re.escape(v)}(?![\w-])', text)}

    def test_the_admin_finds_the_documents_in_the_lists(self):
        """The other half of the next test: what it looks for really is in those pages, and in their Excel."""
        login(self.client, make_user('boss', role='ADMIN', branch=self.docs.a))
        everything, missing = {**self.docs.marks(), **self.docs.names()}, []
        for name, marks in LISTS.items():
            page, exports = self.read(name)
            wanted = {m: everything[m] for m in marks.split()}
            lost = set(wanted) - self.found(wanted, page + '\n' + (exports or ''))
            excel_too = exports is not None and name not in EMPTY_EXCEL
            if lost or not self.found(wanted, page) or (excel_too and not self.found(wanted, exports)):
                missing.append(f'{name}: {sorted(lost) or "في الصفحة أو في الـ Excel بس"}')
        self.assertEqual(missing, [], 'مستندات مش ظاهرة للأدمن في قايمتها:\n' + '\n'.join(missing))

    def test_a_branch_manager_sees_no_document_of_another_branch(self):
        """Every page of the site and its Excel, not the lists only: nothing of branch A anywhere."""
        marks, names, leaks = self.docs.marks(), self.docs.names(), []
        for user, pages in ((self.user, [n for n in {**LISTS, **NOT_LISTS} if ':rep_app_' not in n and n not in NOT_OPENED]),
                            (self.rep_user, [n for n in NOT_LISTS if ':rep_app_' in n])):
            login(self.client, user)
            for name in pages:
                page, exports = self.read(name)
                own = {m: names[m] for m in LISTS.get(name, '').split() if m in names}
                for where, text in (('الصفحة', page), ('Excel', exports or '')):
                    leaks += [f'{name} ({where}): {mark}'
                              for mark in sorted(self.found({**marks, **own}, text) - SHOWN.get(name, set()))]
        self.assertEqual(leaks, [], 'مستخدم فرع شاف مستند فرع تاني:\n' + '\n'.join(leaks))

    # --- the forms --------------------------------------------------------------------------------------------------
    def post(self, name, kwargs, data):
        """What a POST wrote (everything rolled back)."""
        written = []

        def watch(execute, sql, params, many, context):
            if re.match(r'\s*(INSERT|UPDATE|DELETE)\b', sql, re.I) and not HOUSEKEEPING.search(sql):
                written.append(sql[:140])
            return execute(sql, params, many, context)
        with transaction.atomic():
            with connection.execute_wrapper(watch):
                r = self.client.post(reverse(name, kwargs=kwargs or {}), data)
            storage = getattr(r.wsgi_request, '_messages', None)
            self.said = [str(m) for m in getattr(storage, '_queued_messages', [])] + [
                str(f.errors) for f in (r.context or {}).get('form', None) and [r.context['form']] or [] if f.errors]
            if r.status_code >= 400 or r.headers.get('Content-Type', '').startswith('application/json'):
                self.said.append(f'{r.status_code} {r.content[:300].decode("utf-8", "ignore")}')
            transaction.set_rollback(True)
        return written

    def test_a_form_takes_no_warehouse_or_box_of_another_branch(self):
        from apps.tenant.invoicing.models import POSSession
        self.docs.own_side(self.user)
        login(self.client, self.user)
        self.client.raise_request_exception = False
        failures = []
        for name, (kwargs, body) in FORMS.items():
            args = kwargs(self.docs) if kwargs else None
            shift = None
            if name in CASH_IN_A_SHIFT:                   # cash: the user's open shift on his branch's box
                shift = POSSession.objects.create(branch=self.docs.b, treasury=self.docs.own.box, user=self.user)
            theirs = self.post(name, args, body(self.docs, self.docs.their))
            if theirs:
                failures.append(f'{name}: قبل حاجة من فرع تاني — {theirs[0]}')
            own = self.post(name, args, body(self.docs, self.docs.own))
            if shift is not None:
                shift.delete()
            if not own:
                failures.append(f'{name}: ما كتبش حاجة بحاجات فرعه هو كمان (الطلب ناقص، مش الفرع): {self.said}')
        self.assertEqual(failures, [], '\n'.join(failures))

    def test_the_forms_lists_do_not_overlap(self):
        both = (set(FORMS) & set(FORMS_ELSEWHERE)) | (set(FORMS) & set(FORMS_BY_DESIGN)) | (
            set(FORMS_ELSEWHERE) & set(FORMS_BY_DESIGN))
        self.assertEqual(both, set())
        names = plain_urls() | id_urls()
        self.assertEqual(sorted(set(FORMS) | set(FORMS_ELSEWHERE) | set(FORMS_BY_DESIGN)) and
                         sorted((set(FORMS) | set(FORMS_ELSEWHERE) | set(FORMS_BY_DESIGN)) - names), [])

    def test_payment_method_boxes(self):
        """Changing an invoice's payment method to another branch's treasury is refused, nothing rewritten; to his
        own branch's, it goes through."""
        from apps.tenant.invoicing.models import Invoice
        self.docs.own_side(self.user)
        bought = Invoice.objects.filter(branch=self.docs.b, invoice_type='PURCHASE', status='POSTED',
                                        pos_session__isnull=True).order_by('-pk').first()
        login(self.client, self.user)
        self.client.raise_request_exception = False
        for side, writes in ((self.docs.their, False), (self.docs.own, True)):
            written = self.post('invoicing:update_invoice_payment_method', {'invoice_id': bought.pk}, {
                'payment_type': 'CASH', 'treasury': side.box.pk, 'paid_cash': str(bought.total_amount)})
            self.assertEqual(bool(written), writes, self.said)
