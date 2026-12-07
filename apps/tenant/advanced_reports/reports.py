"""The registered sources and the ready-made reports — each a selection of its source's dimensions and measures,
opened on the one report screen with its choices set (the user may change any of them)."""
from .engine.definition import Preset, Selection
from .engine.registry import register_dataset, register_preset
from .sources.sales_lines import SalesLines

register_dataset(SalesLines())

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
