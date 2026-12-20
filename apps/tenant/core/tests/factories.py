"""
Shared test fixtures for the EasySupermarket test suite.

Everything here builds plain model rows (no django_tenants): the test settings
(config.settings.test) run on an in-memory SQLite database.

Typical use::

    class MyTest(TestCase):
        @classmethod
        def setUpTestData(cls):
            cls.w = build_world()

``build_world()`` returns a ``World`` namespace with a seeded chart of
accounts, a branch + warehouse + treasury, the SystemSetting row, an admin and a
cashier (each with an Employee profile), two stocked-ready products and a
customer / supplier.
"""
import datetime
from decimal import Decimal
from types import SimpleNamespace

from django.contrib.auth.models import Permission, User

D = Decimal

ADMIN_PASSWORD = 'admin-pass-123'
CASHIER_PASSWORD = 'cashier-pass-123'

_counter = {'n': 0}


# a token per test process: rows a TransactionTestCase leaves in the tenant schema (its flush clears the PUBLIC schema
# only) — and every row kept by --keepdb — never clash with the names of a later run
_RUN = __import__('uuid').uuid4().hex[:5]


def _uid(prefix):
    _counter['n'] += 1
    return f'{prefix}{_RUN}{_counter["n"]}'


# ---------------------------------------------------------------------------
# Chart of accounts / settings
# ---------------------------------------------------------------------------

def seed_chart_of_accounts():
    from apps.tenant.core.management.commands.setup_chart_of_accounts import setup_chart_of_accounts_data
    setup_chart_of_accounts_data()


def account(code):
    from apps.tenant.accounting.models import Account
    return Account.objects.get(code=code)


def company_modules(*closed, activity='custom'):
    """The company's activity chosen (no wizard) and every module on but ``closed``."""
    from apps.tenant.core.models import CompanySetup
    from apps.tenant.core.modules import OPTIONAL_KEYS
    assert set(closed) <= set(OPTIONAL_KEYS), closed
    CompanySetup.objects.update_or_create(pk=1, defaults={
        'activity': activity, 'enabled_modules': [k for k in OPTIONAL_KEYS if k not in closed]})


def system_settings(**overrides):
    from apps.tenant.core.models import SystemSetting
    s = SystemSetting.get_settings()
    for k, v in overrides.items():
        setattr(s, k, v)
    if overrides:
        s.save()
    return s


# ---------------------------------------------------------------------------
# Organisation
# ---------------------------------------------------------------------------

def make_branch(name=None, **kw):
    from apps.tenant.core.models import Branch
    code = kw.pop('code', None) or _uid('BR')
    return Branch.objects.create(name=name or f'فرع {code}', code=code, **kw)


def make_warehouse(branch, name=None, **kw):
    from apps.tenant.inventory.models import Warehouse
    code = kw.pop('code', None) or _uid('WH')
    return Warehouse.objects.create(branch=branch, name=name or f'مخزن {code}', code=code, **kw)


def make_treasury(branch, name=None, opening_balance=D('0'), **kw):
    from apps.tenant.accounting.models import Treasury
    t = Treasury.objects.create(
        branch=branch, name=name or _uid('خزينة '), opening_balance=opening_balance, **kw
    )
    t.refresh_from_db()
    return t


def make_bank_account(name=None, opening_balance=D('0')):
    from apps.tenant.accounting.models import BankAccount
    b = BankAccount.objects.create(name=name or _uid('Bank '), opening_balance=opening_balance)
    b.refresh_from_db()
    return b


def make_ewallet(name=None, opening_balance=D('0')):
    from apps.tenant.accounting.models import EWallet
    e = EWallet.objects.create(name=name or _uid('Wallet '), opening_balance=opening_balance)
    e.refresh_from_db()
    return e


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

def make_user(username=None, password='pass-123', role='CASHIER', branch=None, perms=(), employee=True, **user_kw):
    from apps.tenant.core.models import Employee
    user = User.objects.create_user(username=username or _uid('user'), password=password, **user_kw)
    if employee:
        Employee.objects.create(user=user, role=role, branch=branch)
    if perms:
        add_perms(user, *perms)
    return User.objects.get(pk=user.pk)  # fresh instance (no stale perm/profile cache)


def add_perms(user, *perms):
    for p in perms:
        app_label, codename = p.split('.')
        user.user_permissions.add(
            Permission.objects.get(content_type__app_label=app_label, codename=codename)
        )


def login(client, user):
    """Log ``user`` in on the test client without going through django-axes."""
    client.force_login(user, backend='django.contrib.auth.backends.ModelBackend')
    return client


# ---------------------------------------------------------------------------
# Catalogue / partners
# ---------------------------------------------------------------------------

def close_file(response):
    """Close the file a FileResponse serves. Never response.close() in a TestCase: it ends the database connection."""
    for close in response._resource_closers:
        close()


def make_category(name='بقالة'):
    from apps.tenant.inventory.models import Category
    return Category.objects.create(name=name)


def make_product(category=None, name=None, sale_price=D('10'), is_taxable=True, uom_name='قطعة', **kw):
    from apps.tenant.inventory.models import Product, ProductUoM, UnitOfMeasure
    category = category or make_category()
    p = Product.objects.create(
        name=name or _uid('منتج '), category=category, sale_price=sale_price, is_taxable=is_taxable, **kw
    )
    uom, _ = UnitOfMeasure.objects.get_or_create(name=uom_name)
    ProductUoM.objects.create(product=p, uom=uom, is_base=True, conversion_factor=D('1'))
    return p


def make_partner(name=None, partner_type='CUSTOMER', **kw):
    from apps.tenant.partners.models import Partner
    p = Partner.objects.create(name=name or _uid('شريك '), partner_type=partner_type, **kw)
    p.refresh_from_db()
    return p


def stock_in(product, warehouse, qty, cost):
    from apps.tenant.services.fifo_engine import add_inventory_batch
    return add_inventory_batch(product, warehouse, D(str(qty)), D(str(cost)))


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------

# أسباب الحركات: every service asks for a reason — a test that is not about the reason gives the default one
TEST_REASON_CODES = {'RETURN': 'RET_DEFECT', 'CANCEL': 'CAN_ENTRY_ERROR', 'STOCK_ADJ': 'ADJ_DAMAGED',
                     'DISCOUNT': 'DIS_OTHER'}


def test_reason(kind):
    """The default reason of ``kind`` (core.reasons) — created when the database has none."""
    from apps.tenant.core import reasons
    return reasons.system(TEST_REASON_CODES[kind])


def cancel_invoice(invoice_id, user=None, reason=None):
    """invoice_service.cancel_invoice with the default cancellation reason (a test about the reason calls the service
    itself)."""
    from apps.tenant.services.invoice_service import cancel_invoice as cancel
    return cancel(invoice_id, user=user, reason=reason or test_reason('CANCEL'))


def give_discount_reasons(invoice):
    """The default discount reason on the sale lines that need one (a test that sets discounts by hand)."""
    from apps.tenant.core import reasons
    above = reasons.discount_threshold()
    for line in invoice.lines.filter(is_bonus=False, discount_reason__isnull=True):
        if reasons.discount_needs_reason(reasons.line_discount_pct(line), above):
            line.discount_reason = test_reason('DISCOUNT')
            line.save(update_fields=['discount_reason'])


def make_invoice(w, invoice_type='SALE', lines=(), payment_type='CASH', partner=None, treasury='default',
                 confirm=True, fund_cash=True, **kw):
    """
    Create an invoice with ``lines`` = [(product, qty, unit_price[, tax_rate]), ...].
    CASH invoices get the world's treasury unless treasury=None is passed. A CASH purchase tops the treasury up
    first with what it lacks (fund_cash=False to test the refusal).
    Returns the (refreshed) invoice; confirmed (POSTED) unless confirm=False.
    """
    from apps.tenant.invoicing.models import Invoice, InvoiceLine
    from apps.tenant.services.invoice_service import confirm_invoice

    if partner is None:
        partner = w.supplier if invoice_type in ('PURCHASE', 'RETURN_PURCHASE') else w.customer
    if treasury == 'default':
        treasury = w.treasury if payment_type == 'CASH' else None
    # a real source like every application path (a POS shift -> POS, else the office), unless the test says
    kw.setdefault('source', Invoice.SOURCE_POS if kw.get('pos_session') else Invoice.SOURCE_OFFICE)
    if invoice_type == 'RETURN_SALE':                       # a sale return says why (أسباب الحركات)
        kw.setdefault('return_reason', test_reason('RETURN'))
    inv = Invoice.objects.create(
        invoice_type=invoice_type, partner=partner, branch=kw.pop('branch', w.branch),
        warehouse=kw.pop('warehouse', w.warehouse), date=kw.pop('date', datetime.date.today()),
        payment_type=payment_type, treasury=treasury, status=Invoice.DRAFT,
        cashier=kw.pop('cashier', w.admin), **kw
    )
    for line in lines:
        product, qty, price = line[0], line[1], line[2]
        tax = line[3] if len(line) > 3 else D('0')
        created = InvoiceLine.objects.create(
            invoice=inv, product=product, quantity=D(str(qty)), unit_price=D(str(price)),
        )
        _line_tax_as_given(created, D(str(tax)))
    inv.recalculate_totals()
    total = inv.total_amount
    field = {'CASH': 'paid_cash', 'CARD': 'paid_card', 'EWALLET': 'paid_ewallet',
             'BANK_TRANSFER': 'paid_bank', 'CREDIT': 'paid_credit'}.get(payment_type)
    if field:
        setattr(inv, field, total)
        inv.save(update_fields=[field])
    if confirm:
        if invoice_type == 'PURCHASE' and payment_type == 'CASH' and treasury is not None and fund_cash:
            _fund_for(treasury, total)          # a cash purchase never takes the treasury below zero
        confirm_invoice(inv.id)
    return Invoice.objects.get(pk=inv.pk)


def _line_tax_as_given(line, rate, kind='ADD'):
    """The test gives a line's tax rate itself: its InvoiceLineTax row at that rate (the first active type of
    ``kind``), the amount by the engine's own rounding (taxes.tax_at_rate) — so returns / postings / prints that
    read the tax lines see the figures the test asked for. The summary follows with recalculate_totals."""
    from apps.tenant.accounting.taxes import first_active, tax_at_rate
    from apps.tenant.invoicing.models import InvoiceLineTax
    t = first_active(kind)
    if not rate or t is None:
        return None
    purchase = line.invoice.invoice_type in ('PURCHASE', 'RETURN_PURCHASE')
    return InvoiceLineTax.objects.create(
        line=line, tax_type=t, kind=kind, rate=rate, base=line.subtotal, amount=tax_at_rate(line.subtotal, rate),
        eta_type=t.eta_type, eta_subtype=t.eta_subtype,
        account_code=t.purchase_account_code if purchase else t.sales_account_code)


def _fund_for(treasury, amount):
    """Capital into ``treasury`` for what a cash purchase needs beyond its balance (a test's stock setup)."""
    from apps.tenant.accounting.models import Account, JournalEntry, JournalItem
    acc = treasury.ensure_account()
    short = D(str(amount)) - Account.objects.get(pk=acc.pk).current_balance
    if short <= 0:
        return
    e = JournalEntry.objects.create(date=datetime.date(2026, 1, 1), reference=_uid('FUND-'), description='رأس مال')
    JournalItem.objects.create(entry=e, account=acc, debit=short, credit=0)
    JournalItem.objects.create(entry=e, account=account('3100'), debit=0, credit=short)
    e.post()


# ---------------------------------------------------------------------------
# Ledger helpers
# ---------------------------------------------------------------------------

def entry_totals(entry):
    return entry.get_total_debit(), entry.get_total_credit()


def account_net(entry, code):
    """Debit - credit posted on account ``code`` by ``entry`` (0 when absent)."""
    from django.db.models import Sum
    agg = entry.items.filter(account__code=code).aggregate(d=Sum('debit'), c=Sum('credit'))
    return (agg['d'] or D('0')) - (agg['c'] or D('0'))


def ledger_totals():
    """(sum debit, sum credit) over every POSTED journal item."""
    from django.db.models import Sum
    from apps.tenant.accounting.models import JournalItem
    agg = JournalItem.objects.filter(entry__status='POSTED').aggregate(d=Sum('debit'), c=Sum('credit'))
    return agg['d'] or D('0'), agg['c'] or D('0')


# ---------------------------------------------------------------------------
# The world
# ---------------------------------------------------------------------------


def assertInventoryMatchesLedger(test_case=None, max_diff=Decimal('0.01')):
    """
    P1-1 Helper: Asserts that the stock on hand — ALL active inventory batches (quantity_remaining * unit_cost)
    and the serial-numbered units in a warehouse (their own cost) — matches the posted ledger balance of account 1140 (including sub-accounts). Company-wide on purpose:
    1140 is one account for every warehouse, so comparing one warehouse with it would mean nothing.
    """
    from apps.tenant.inventory.stock_value import pool_gaps

    # each account against its own warehouses: 1140 the sound ones, 1141 the damaged ones
    bad = [(label, stock, ledger, diff) for label, stock, ledger, diff in pool_gaps() if abs(diff) > max_diff]
    if bad:
        msg = ' | '.join(
            f"فارق بين تقييم المخزون وحساب {label}: "
            f"قيمة الدفعات = {stock:.2f} ج.م، "
            f"رصيد الأستاذ = {ledger:.2f} ج.م، "
            f"الفارق = {diff:.2f} ج.م" for label, stock, ledger, diff in bad
        )
        if test_case is not None:
            test_case.fail(msg)
        else:
            raise AssertionError(msg)


def build_world():
    seed_chart_of_accounts()
    from apps.tenant.accounting.taxes import ensure_default_tax_types
    ensure_default_tax_types()          # never rely on the migration's seed (a TransactionTestCase truncates it)
    settings_obj = system_settings()
    company_modules()                   # «مخصص»: every module on, no first-login wizard
    branch = make_branch('الفرع الرئيسي', code='MAIN')
    warehouse = make_warehouse(branch, 'المخزن الرئيسي', code='WH-MAIN')
    treasury = make_treasury(branch, 'خزينة الفرع الرئيسي')
    admin = make_user('tenant_admin', ADMIN_PASSWORD, role='ADMIN', branch=branch)
    cashier = make_user('cashier1', CASHIER_PASSWORD, role='CASHIER', branch=branch,
                        perms=('invoicing.add_invoice', 'invoicing.view_invoice'))
    category = make_category()
    product = make_product(category, 'أرز 1 كجم', sale_price=D('10'), is_taxable=True)
    product2 = make_product(category, 'زيت 1 لتر', sale_price=D('50'), is_taxable=True)
    customer = make_partner('شركة السلام', 'CUSTOMER')
    supplier = make_partner('مورد الأرز', 'SUPPLIER')
    return SimpleNamespace(
        settings=settings_obj, branch=branch, warehouse=warehouse, treasury=treasury,
        admin=admin, cashier=cashier, category=category, product=product, product2=product2,
        customer=customer, supplier=supplier,
    )
