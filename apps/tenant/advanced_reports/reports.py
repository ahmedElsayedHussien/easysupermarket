"""The registered sources and the ready-made reports — each a selection of its source's dimensions and measures,
opened on the one report screen with its choices set (the user may change any of them)."""
from .engine.definition import Preset, Selection
from .engine.registry import register_dataset, register_preset
from .sources.purchase_lines import PurchaseLines
from .sources.sales_lines import SalesLines
from .sources.cheques import OPEN, Cheques
from .sources.ledger import AccountBalances, CashMovements, JournalLines
from .sources.stock import StockBalance, StockMovements
from .sources.vouchers import Vouchers
from .sources.open_invoices import OpenInvoices
from .sources.settlements import Settlements

# the section's page shows them in this order: المبيعات / المشتريات / المخزون / الحسابات / الخزن والشيكات
register_dataset(SalesLines())
register_dataset(PurchaseLines())
register_dataset(StockMovements())
register_dataset(StockBalance())
register_dataset(JournalLines())
register_dataset(AccountBalances())
register_dataset(CashMovements())
register_dataset(Vouchers())
register_dataset(Cheques())

SALES = 'المبيعات'
TIME = 'الوقت'
PEOPLE = 'العملاء والموظفين'

MAIN = ['qty', 'net_sales', 'cost', 'profit', 'margin_pct', 'invoices']
BY_PRODUCT = ['qty', 'net_sales', 'avg_unit_price', 'cost', 'profit', 'margin_pct', 'invoices']


def S(d1, measures, **kw):
    return Selection('sales_lines', d1=d1, measures=list(measures), **kw)


for p in (
    # the average sale price of a base unit next to the product's list price («سعر البيع»)
    Preset('sales_by_product', 'المبيعات حسب الصنف',
           S('product', BY_PRODUCT, sort='net_sales', view='bar', attrs={'product': ['sale_price']},
             columns=['d:product', 'm:qty', 'm:net_sales', 'm:avg_unit_price', 'a:product.sale_price',
                      *[f'm:{m}' for m in BY_PRODUCT if m not in ('qty', 'net_sales', 'avg_unit_price')]]), SALES,
           'الكمية بالوحدة الأساسية، الصافي، متوسط سعر بيع الوحدة جنب سعر البيع، التكلفة والربح لكل صنف'),
    Preset('sales_price_by_month', 'متوسط سعر البيع للصنف شهر بشهر',
           S('product', ['avg_unit_price', 'qty', 'net_sales'], d2='month', period='this_year', view='pivot',
             pivot_measure='avg_unit_price'), SALES, 'متوسط سعر بيع الوحدة الأساسية لكل صنف في كل شهر'),
    Preset('sales_by_category', 'المبيعات حسب الفئة', S('category', MAIN, sort='net_sales', view='pie',
                                                         drill=['product']), SALES,
           'كل فئة، وانزل منها للأصناف ثم الفواتير'),
    Preset('invoice_detail', 'كشف الفواتير التفصيلي',
           S('invoice', ['qty', 'net_sales', 'discount', 'tax'], d2='product',
             attrs={'invoice': ['date', 'customer', 'cashier', 'payment_type']}), SALES,
           'كل فاتورة بتاريخها وعميلها وكاشيرها وطريقة دفعها، وأصنافها تحتها بإجمالي لكل فاتورة'),
    Preset('sales_by_source_payment', 'المبيعات حسب مصدر البيع ونوع الدفع',
           S('source', ['net_sales', 'invoices', 'avg_invoice'], d2='payment_type', view='pivot'), SALES,
           'نقطة البيع / المكتب / المندوب × نقدي / فيزا / آجل'),
    Preset('sales_by_customer', 'المبيعات حسب العميل',
           S('customer', ['net_sales', 'returns_value', 'invoices', 'avg_invoice', 'profit', 'margin_pct'],
             sort='net_sales', drill=['product']), PEOPLE, 'صافي مبيعات كل عميل ومرتجعاته'),
    Preset('sales_by_cashier', 'المبيعات حسب الكاشير',
           S('cashier', ['net_sales', 'invoices', 'avg_invoice', 'discount'], sort='net_sales'), PEOPLE),
    Preset('returns_by_reason', 'المرتجعات حسب السبب',
           S('reason', ['returns_value', 'return_invoices'], sort='returns_value',
             filters={'invoice_type': ['RETURN_SALE']}, drill=['product']), PEOPLE,
           'قيمة المرتجعات وعددها لكل سبب'),
    Preset('discounts_by_reason_user', 'الخصومات حسب السبب والمستخدم',
           S('reason', ['discount', 'discounted_invoices', 'lines'], d2='cashier',
             filters={'invoice_type': ['SALE']}), PEOPLE, 'كل سبب وتحته اللي عمل الخصم'),
    Preset('below_list_by_user', 'البيع بأقل من سعر القايمة حسب المستخدم',
           S('cashier', ['below_list', 'below_list_pct', 'list_value', 'invoices'], sort='below_list',
             drill=['invoice']), PEOPLE, 'الكاشير أو المندوب اللي عمل الفاتورة، وانزل منه لفواتيره'),
    Preset('sales_by_rep', 'المبيعات حسب المندوب',
           S('sales_rep', ['net_sales', 'invoices', 'avg_invoice', 'profit', 'margin_pct'], sort='net_sales',
             drill=['customer']), PEOPLE, 'الفواتير اللي مالهاش مندوب تحت «بدون مندوب»'),
    Preset('discounts_by_user', 'الخصومات حسب المستخدم',
           S('cashier', ['discount', 'discount_pct', 'discounted_invoices', 'gross_sales'], sort='discount'), PEOPLE),
    Preset('sales_by_day', 'المبيعات حسب اليوم',
           S('day', ['net_sales', 'invoices', 'avg_invoice', 'profit'], compare='previous', view='line'), TIME),
    Preset('sales_by_month', 'المبيعات حسب الشهر',
           S('month', ['net_sales', 'invoices', 'avg_invoice', 'profit', 'margin_pct'], period='this_year',
             compare='last_year', view='bar', drill=['day']), TIME),
    Preset('sales_by_hour_weekday', 'المبيعات حسب الساعة ويوم الأسبوع',
           S('weekday', ['net_sales', 'invoices'], d2='hour', view='heatmap'), TIME,
           'الأيام صفوف والساعات أعمدة — أوقات الزحمة'),
):
    register_preset(p)


# --- purchases ---------------------------------------------------------------------------------------------------
def P(d1, measures, **kw):
    return Selection('purchase_lines', d1=d1, measures=list(measures), **kw)


BUY = ['qty', 'net_purchases', 'tax', 'invoices', 'return_invoices']
PURCHASES = 'المشتريات'
for p in (
    Preset('purchases_by_supplier', 'المشتريات حسب المورد', P('supplier', BUY + ['returns_value'], sort='net_purchases',
                                                                drill=['product']), PURCHASES,
           'صافي مشتريات كل مورد ومرتجعاته'),
    Preset('purchases_by_product', 'المشتريات حسب الصنف', P('product', ['qty', 'net_purchases', 'avg_unit_cost',
                                                                     'invoices'], sort='net_purchases'), PURCHASES,
           'الكمية بالوحدة الأساسية ومتوسط سعر الوحدة'),
    Preset('purchases_by_category', 'المشتريات حسب الفئة', P('category', BUY, sort='net_purchases', view='pie',
                                                                drill=['product']), PURCHASES),
    Preset('purchases_by_month', 'المشتريات حسب الشهر', P('month', BUY, period='this_year', compare='last_year',
                                                             view='bar', drill=['day']), PURCHASES),
    Preset('purchases_supplier_month', 'المورد × الشهر', P('supplier', ['net_purchases', 'invoices'], d2='month',
                                                          period='this_year', view='pivot'), PURCHASES,
           'الموردين صفوف والشهور أعمدة'),
    Preset('purchase_price_by_month', 'متوسط سعر الشراء للصنف حسب الشهر',
           P('product', ['avg_unit_cost', 'qty', 'net_purchases'], d2='month', period='this_year', view='pivot',
             pivot_measure='avg_unit_cost'), PURCHASES, 'سعر الوحدة الأساسية لكل صنف في كل شهر'),
):
    register_preset(p)


# --- stock ---------------------------------------------------------------------------------------------------------
def M(d1, measures, **kw):
    return Selection('stock_movements', d1=d1, measures=list(measures), **kw)


def B(d1, measures, **kw):
    return Selection('stock_balance', d1=d1, measures=list(measures), period='today', **kw)


STOCK = 'المخزون'
BALANCE = ['qty', 'value', 'avg_cost', 'products']
for p in (
    Preset('stock_value_by_category', 'قيمة المخزون حسب الفئة', B('category', BALANCE, sort='value', view='pie',
                                                                   drill=['product']), STOCK,
           'من الدفعات — نفس رصيد حساب المخزون 1140'),
    Preset('stock_value_by_warehouse', 'قيمة المخزون حسب المخزن', B('warehouse', BALANCE, sort='value',
                                                                     drill=['category', 'product']), STOCK),
    Preset('stock_warehouse_category', 'المخزن × الفئة', B('warehouse', ['value', 'qty'], d2='category',
                                                          view='pivot'), STOCK, 'قيمة كل فئة في كل مخزن'),
    Preset('stock_vs_last_month', 'الرصيد النهارده مقارنة بآخر الشهر اللي فات',
           B('category', ['qty', 'value'], compare='previous', drill=['product']), STOCK),
    Preset('shortage_by_warehouse', 'التالف حسب المخزن',
           M('warehouse', ['qty_out', 'value_out', 'movements'], period='this_year',
             filters={'reason': ['ADJ_DAMAGED']}, drill=['product']), STOCK,
           'كمية وقيمة اللي اتسوّى «تالف» في كل مخزن'),
    Preset('stocktake_results', 'نتايج الجرد (تسوية زيادة وعجز)',
           M('product', ['net_value', 'value_in', 'value_out', 'net_qty'], d2='month', period='this_year',
             filters={'movement_type': ['ADJUSTMENT_IN', 'ADJUSTMENT_OUT']}, view='pivot', pivot_measure='net_value'),
           STOCK, 'صافي قيمة التسويات لكل صنف في كل شهر'),
    Preset('transfers_between_warehouses', 'التحويلات بين المخازن',
           M('warehouse', ['qty_in', 'qty_out', 'value_in', 'value_out', 'movements'],
             filters={'movement_type': ['TRANSFER_IN', 'TRANSFER_OUT']}, drill=['product']), STOCK),
    Preset('movements_by_type', 'حركة الأصناف حسب النوع',
           M('movement_type', ['qty_in', 'qty_out', 'net_qty', 'net_value', 'movements'], drill=['product']), STOCK,
           'اختار صنف من الفلاتر علشان تشوف حركته'),
):
    register_preset(p)


# --- accounts ------------------------------------------------------------------------------------------------------
def J(d1, measures, **kw):
    return Selection('journal_lines', d1=d1, measures=list(measures), **kw)


ACCOUNTS = 'الحسابات'
for p in (
    Preset('expenses_account_month', 'المصروفات حسب الحساب × الشهر',
           J('account', ['net'], d2='month', period='this_year', view='pivot',
             filters={'account_type': ['EXPENSE']}), ACCOUNTS, 'الحسابات صفوف والشهور أعمدة'),
    Preset('revenue_branch_month', 'الإيرادات حسب الفرع × الشهر',
           J('branch', ['net_by_nature'], d2='month', period='this_year', view='pivot',
             filters={'account_type': ['REVENUE']}), ACCOUNTS, 'الفرع من المستند اللي عمل القيد'),
    Preset('account_by_document_type', 'حركة حساب حسب نوع المستند',
           J('document_type', ['debit', 'credit', 'net', 'entries'], drill=['entry']), ACCOUNTS,
           'اختار الحساب من الفلاتر'),
    Preset('account_balances_on_date', 'أرصدة الحسابات في تاريخ',
           Selection('account_balances', d1='parent_account', measures=['debit', 'credit', 'net_by_nature'],
                     period='today', drill=['account']), ACCOUNTS,
           'الحساب الرئيسي، وانزل منه للحسابات — نفس رصيد آخر المدة في ميزان المراجعة'),
):
    register_preset(p)


# --- money boxes and cheques ---------------------------------------------------------------------------------------
def C(d1, measures, **kw):
    return Selection('cash_movements', d1=d1, measures=list(measures), **kw)


def Q(d1, measures, **kw):
    return Selection('cheques', d1=d1, measures=list(measures), **kw)


MONEY = 'الخزن والشيكات'
for p in (
    Preset('cash_box_daily', 'حركة كل خزنة يوم بيوم', C('treasury', ['received', 'paid', 'net'], d2='day'), MONEY,
           'كل خزنة وتحتها أيامها، وإجمالي الخزنة تحتها'),
    Preset('collections_by_rep', 'التحصيلات حسب المندوب',
           C('sales_rep', ['received', 'movements'], sort='received',
             filters={'document_type': ['VCH_RECEIPT', 'INV_SALE']}, drill=['partner']), MONEY,
           'سندات القبض وفواتير البيع اللي دخلت خزن المناديب'),
    Preset('payments_by_supplier', 'المدفوعات حسب المورد',
           C('partner', ['paid', 'movements'], sort='paid',
             filters={'document_type': ['VCH_PAYMENT', 'INV_PURCHASE']}, drill=['entry']), MONEY),
    Preset('cash_by_document_type', 'المقبوض والمدفوع حسب نوع المستند',
           C('document_type', ['received', 'paid', 'net', 'movements'], drill=['entry']), MONEY),
    Preset('cheque_due_schedule', 'جدول استحقاق الشيكات (أسبوع × اتجاه)',
           Q('week', ['amount', 'count'], d2='direction', period='this_year', view='pivot', pivot_measure='amount',
             filters={'status': list(OPEN)}), MONEY, 'الشيكات اللي لسه ما اتحصلتش أو ما اتصرفتش'),
    Preset('bounced_cheques_by_customer', 'الشيكات المرتدة حسب العميل',
           Q('partner', ['amount', 'count'], period='this_year', sort='amount', drill=['cheque'],
             filters={'status': ['BOUNCED'], 'direction': ['RECEIVABLE']}), MONEY),
    Preset('cheques_by_bank', 'الشيكات حسب البنك',
           Q('bank', ['amount', 'count'], period='this_year', sort='amount', drill=['cheque']), MONEY),
):
    register_preset(p)


# --- vouchers ------------------------------------------------------------------------------------------------------
def V(d1, measures, **kw):
    return Selection('vouchers', d1=d1, measures=list(measures), **kw)


LEGS = ['paid_cash', 'paid_card', 'paid_ewallet', 'paid_bank']
VOUCHER_COLUMNS = ['number', 'date', 'description', 'partner', 'account', 'status']
for p in (
    Preset('receipts_by_customer', 'سندات القبض حسب العميل',
           V('partner', ['amount', 'count', 'avg_amount'], sort='amount', filters={'voucher_type': ['RECEIPT']},
             drill=['voucher']), MONEY, 'المقبوض من كل عميل بسندات قبض مرحّلة'),
    Preset('payments_account_month', 'المصروفات المدفوعة بسندات (حساب × شهر)',
           V('account', ['amount'], d2='month', period='this_year', view='pivot',
             filters={'voucher_type': ['PAYMENT'], 'account_type': ['EXPENSE']}), MONEY,
           'سندات الصرف على حسابات المصروفات — شيل فلتر «نوع الحساب المقابل» علشان تشوف كل سندات الصرف'),
    Preset('vouchers_by_payment_method', 'السندات حسب طريقة الدفع',
           V('voucher_type', [*LEGS, 'amount', 'count'], drill=['payment_method', 'voucher']), MONEY,
           'نقدي / فيزا / محفظة / تحويل — السند المقسّم متوزع على طرقه'),
    Preset('unallocated_receipts', 'قبض تحت الحساب لسه ما اتوزعش على فواتير',
           V('partner', ['unallocated', 'allocated', 'amount', 'count'], period='this_year', sort='unallocated',
             filters={'voucher_type': ['RECEIPT'], 'allocation': ['PARTIAL', 'NONE']}, drill=['voucher']), MONEY,
           'سندات قبض على عملاء جزء منها أو كلها مش مربوط بفواتير'),
    Preset('stale_draft_vouchers', 'مسودات سندات ما اترحّلتش (أقدم من يومين)',
           V('user', ['amount', 'count'], period='this_year', options=['all_statuses'],
             filters={'status': ['DRAFT'], 'age': ['OLD']}, drill=['voucher']), MONEY,
           'حسب المستخدم اللي سجّلها'),
    Preset('cancelled_vouchers_by_user', 'السندات الملغية حسب المستخدم',
           V('user', ['amount', 'count'], period='this_year', options=['all_statuses'],
             filters={'status': ['CANCELLED']}, drill=['voucher']), MONEY),
    Preset('voucher_detail', 'كشف السندات التفصيلي',
           V('voucher', ['amount', *LEGS], attrs={'voucher': VOUCHER_COLUMNS}), MONEY,
           'كل سند برقمه وتاريخه وبيانه وطرفه وحسابه وحالته، مرتب بالتاريخ'),
):
    register_preset(p)


# --- the debts: open invoices (a picture on a date) and the settlements ----------------------------------------
register_dataset(OpenInvoices())
register_dataset(Settlements())

DEBTS = 'الديون والتسويات'
SCHEDULE = ['outstanding', 'on_account', 'balance', 'overdue', 'not_due']


def O(d1, measures, **kw):
    return Selection('open_invoices', d1=d1, measures=list(measures), period='today', **kw)


def schedule(side):
    """«جدول الاستحقاقات»: each partner with his code, term and credit limit; what is left on his invoices due in
    the years before, in each month of the year, after it; «تحت الحساب» (−); the total, the due and the not due —
    the biggest debt first."""
    return O('partner', SCHEDULE, d2='due_bucket', view='fixed', pivot_measure='outstanding', sort='balance',
             filters={'side': [side]}, attrs={'partner': ['code', 'terms', 'credit_limit']})


def ST(d1, measures, **kw):
    return Selection('settlements', d1=d1, measures=list(measures), period='this_month', **kw)


SETTLED = ['amount', 'allocated', 'unallocated', 'count']
for p in (
    Preset('due_schedule_customers', 'جدول الاستحقاقات — العملاء', schedule('SALE'), DEBTS,
           'كل عميل: سنين سابقة، شهور السنة، بعد السنة، تحت الحساب، إجمالي المديونية والمستحق — دوس على رقم الشهر '
           'تشوف فواتيره'),
    Preset('due_schedule_suppliers', 'جدول الاستحقاقات — الموردين', schedule('PURCHASE'), DEBTS,
           'نفس الجدول للموردين: اللي علينا ومواعيد استحقاقه'),
    Preset('open_invoices_by_partner', 'الفواتير المفتوحة حسب العميل / المورد',
           O('partner', ['outstanding', 'overdue', 'not_due', 'invoices', 'on_account', 'balance'], sort='balance',
             drill=['invoice']), DEBTS, 'المتبقي والمستحق وغير المستحق وتحت الحساب لكل طرف، وانزل لفواتيره'),
    Preset('open_invoices_by_age', 'الفواتير المفتوحة حسب عمر الدين',
           O('age_bucket', ['outstanding', 'invoices'], drill=['partner', 'invoice']), DEBTS,
           'لسه ما استحقتش / 1-30 / 31-60 / 61-90 / أكتر من 90 يوم من الاستحقاق'),
    Preset('settlements_by_partner', 'التسويات حسب العميل',
           ST('partner', SETTLED, sort='amount', filters={'side': ['SALE']}, drill=['invoice', 'movement_row']),
           DEBTS, 'اللي اتسوّى على فواتير كل عميل في الفترة — التسويات والفك وصافيهم'),
    Preset('settlements_by_user', 'التسويات حسب المستخدم',
           ST('user', SETTLED, sort='count', drill=['movement_row']), DEBTS, 'مين سوّى ومين فك'),
    Preset('settlement_undos', 'فك التسويات',
           ST('user', ['unallocated', 'count'], sort='unallocated', filters={'movement': ['UNDO']},
              drill=['movement_row']), DEBTS, 'كل فك تسوية بسببه ومين عمله'),
    Preset('settlements_detail', 'كشف التسويات التفصيلي',
           ST('movement_row', ['amount'], attrs={'movement_row': ['when', 'source', 'invoice', 'reason', 'user']}),
           DEBTS, 'كل حركة تسوية / فك بوقتها ومستندها وفاتورتها وسببها ومين عملها'),
):
    register_preset(p)
