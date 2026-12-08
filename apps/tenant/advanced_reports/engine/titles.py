"""The words of «عدد الصفوف»: «أعلى 10 عملاء في صافي المبيعات» — the screen's heading, the printout and the Excel
say the same, from the order the rows really have (query.effective_order)."""

# the dimension's label (singular, definite) -> its plural, for 2–10 («أعلى 5 عملاء»); 1 and 11+ take the
# singular without «ال» («أعلى 20 عميل»), as it is said
PLURALS = {
    'الصنف': 'أصناف', 'العميل': 'عملاء', 'الفئة': 'فئات', 'الفئة الرئيسية': 'فئات رئيسية', 'الفاتورة': 'فواتير',
    'الفرع': 'فروع', 'المخزن': 'مخازن', 'المندوب': 'مناديب', 'المورد': 'موردين', 'النوع': 'أنواع',
    'طريقة الدفع': 'طرق دفع', 'مصدر البيع': 'مصادر بيع', 'نوع الحركة': 'أنواع حركة', 'نوع المخزن': 'أنواع مخازن',
    'اليوم': 'أيام', 'الأسبوع': 'أسابيع', 'الشهر': 'شهور', 'الربع': 'أرباع', 'السنة': 'سنين', 'الساعة': 'ساعات',
    'يوم الأسبوع': 'أيام الأسبوع', 'المستخدم': 'مستخدمين',
}


def _indefinite(label):
    return ' '.join(w[2:] if w.startswith('ال') and len(w) > 3 else w for w in label.split())


def counted(label, n):
    """«N <noun>» with the noun as Arabic counts it."""
    if 2 <= n <= 10 and label in PLURALS:
        return f'{n} {PLURALS[label]}'
    return f'{n} {_indefinite(label)}'


def order_hint(measure_label, descending):
    """The small line beside «عدد الصفوف»: which rows the count keeps."""
    return f'{"الأعلى" if descending else "الأقل"} في {measure_label}'


def top_title(result):
    """«أعلى 10 عملاء في صافي المبيعات» — '' when every row is shown."""
    sel = result.selection
    if not sel.top or not result.sort:
        return ''
    measure = next((c.label for c in result.columns if c.key == result.sort), '')
    dim = result.dataset.dimensions[result.dims[0]].label
    return f'{"أعلى" if result.descending else "أقل"} {counted(dim, sel.top)} في {measure}'
