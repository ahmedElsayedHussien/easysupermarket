"""The registered sources and the ready-made reports — each a selection of its source's dimensions and measures,
opened on the one report screen with its choices set (the user may change any of them)."""
from .engine.definition import Preset, Selection
from .engine.registry import register_dataset, register_preset
from .sources.purchase_lines import PurchaseLines
from .sources.sales_lines import SalesLines
from .sources.stock import StockBalance, StockMovements

register_dataset(SalesLines())
register_dataset(PurchaseLines())
register_dataset(StockMovements())
register_dataset(StockBalance())

SALES = 'المبيعات'
TIME = 'الوقت'
PEOPLE = 'العملاء والموظفين'

MAIN = ['qty', 'net_sales', 'cost', 'profit', 'margin_pct', 'invoices']


def S(d1, measures, **kw):
    return Selection('sales_lines', d1=d1, measures=list(measures), **kw)


for p in (
    Preset('sales_by_product', 'المبيعات حسب الصنف', S('product', MAIN, sort='net_sales', view='bar'), SALES,
           'الكمية بالوحدة الأساسية، الصافي، التكلفة والربح لكل صنف'),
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
    Preset('shortage_by_warehouse', 'تسويات العجز حسب المخزن',
           M('warehouse', ['qty_out', 'value_out', 'movements'], period='this_year',
             filters={'movement_type': ['ADJUSTMENT_OUT']}, drill=['product']), STOCK,
           'كمية وقيمة تسويات العجز في كل مخزن (لحد ما أسباب الحركات تتضاف)'),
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
