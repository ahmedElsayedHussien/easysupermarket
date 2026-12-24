"""
«نقل البيانات من برنامج تاني»: the user copies the old program's data into our Excel templates, uploads one,
sees every row (what will be added / updated / left, and why a row is wrong), then saves it as a DataImport that
can be undone.

* customers / suppliers: the card + the opening balance at the cut-over date (the partner's opening entry,
  Dr/Cr against 3999 — the same as a card typed by hand);
* expense types: expense accounts under a group of the chart of accounts (5200 by default);
* the year's invoices: a read-only archive (LegacyInvoice) — no stock, no entry, no balance: what was left on
  them is in the partner's opening balance, and the aging report shows it on them (allocation_services.aging).

Products are moved by the products import (inventory.product_bulk_import), which also books their opening stock.
A file with a wrong row is not saved at all: the user fixes the sheet and uploads it again.
"""
import datetime
import io
import re
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import ProtectedError
from django.utils import timezone

from apps.tenant.core.money import money

from .models import DataImport, LegacyInvoice, LegacyInvoiceLine, Partner
from .terms import PAYMENT_TERMS_CHOICES, clean_payment_terms

NEW, UPDATE, SKIP, ERROR = 'new', 'update', 'skip', 'error'
ACTION_LABELS = {NEW: 'جديد', UPDATE: 'هيتحدّث', SKIP: 'متساب', ERROR: 'غلط'}
ZERO = Decimal('0')
DEFAULT_EXPENSE_GROUP = '5200'
# expense accounts the program books by itself: never a group for imported types
SYSTEM_EXPENSE_CODES = ('5100', '5105', '5110', '5115', '5210', '5212', '5215', '5220', '5250', '5305', '5306',
                        '5370', '5400')


class ImportFileError(Exception):
    pass


# ---------------------------------------------------------------------------
# The templates: (key, header, required, note shown in the instructions sheet)
# ---------------------------------------------------------------------------
def _partner_columns(kind):
    customer = kind == DataImport.CUSTOMERS
    who = 'العميل' if customer else 'المورد'
    sign = ('موجب = عليه فلوس لينا، سالب = ليه فلوس عندنا' if customer
            else 'موجب = ليه فلوس علينا، سالب = عليه فلوس لينا')
    cols = [
        ('name', f'اسم {who} *', True, 'لازم، ومش متكرر.'),
        ('phone', 'التليفون', False, ''),
        ('mobile', 'الموبايل', False, ''),
        ('address', 'العنوان', False, ''),
        ('tax_id', 'الرقم الضريبي', False, '9 أرقام، أو سيبه فاضي.'),
        ('taxable', 'خاضع للضريبة', False, 'نعم / لا — فاضي = نعم.'),
    ]
    if customer:
        cols.append(('credit_limit', 'حد الائتمان', False, 'رقم، فاضي = من غير حد.'))
    cols += [
        ('terms', 'مدة السداد (أيام)', False,
         'واحدة من: ' + '، '.join(str(d) for d, _ in PAYMENT_TERMS_CHOICES) + ' — فاضي = 30.'),
        ('opening', 'الرصيد الافتتاحي', False, f'رصيده يوم بداية الشغل على البرنامج: {sign}.'),
        ('notes', 'ملاحظات', False, ''),
    ]
    return cols


EXPENSE_COLUMNS = [
    ('name', 'نوع المصروف *', True, 'زي: إيجار المحل، كهرباء، نقل وشحن…'),
    ('group', 'المجموعة', False, 'اسم أو كود مجموعة مصروفات من شجرة الحسابات — فاضي = 5200 مصاريف تشغيلية.'),
]
INVOICE_COLUMNS = [
    ('kind', 'النوع *', True, 'بيع / شراء / مرتجع بيع / مرتجع شراء.'),
    ('number', 'رقم الفاتورة *', True, 'رقمها في البرنامج القديم.'),
    ('date', 'التاريخ *', True, 'تاريخ إكسيل، أو 2026-01-31، أو 31/01/2026.'),
    ('partner', 'العميل / المورد', False, 'زي ما اسمه في البرنامج بالظبط (انقل العملاء والموردين الأول) — فاضي = نقدي.'),
    ('due_date', 'تاريخ الاستحقاق', False, 'فاضي = من مدة سداد العميل / المورد — بيحدد الفاتورة متأخرة قد إيه في أعمار الديون.'),
    ('total', 'الإجمالي *', True, 'صافي الفاتورة.'),
    ('paid', 'المدفوع', False, 'اللي اتدفع منها — فاضي = 0.'),
    ('notes', 'ملاحظات', False, ''),
]
LINE_COLUMNS = [
    ('kind', 'النوع *', True, 'نفس نوع الفاتورة.'),
    ('number', 'رقم الفاتورة *', True, 'نفس رقمها في شيت «الفواتير».'),
    ('product', 'الصنف *', True, ''),
    ('quantity', 'الكمية', False, ''),
    ('price', 'السعر', False, ''),
    ('total', 'الإجمالي', False, 'فاضي = الكمية × السعر.'),
]
INVOICES_SHEET, LINES_SHEET = 'الفواتير', 'الأصناف'
# columns typed as text in the template, so Excel keeps a leading zero (phones) and never turns a number into 1.0E+9
TEXT_KEYS = ('phone', 'mobile', 'tax_id', 'number')
TEXT_ROWS = 2000

KINDS = {
    DataImport.CUSTOMERS: {'title': 'العملاء', 'file': 'نقل-العملاء.xlsx', 'sheet': 'العملاء'},
    DataImport.SUPPLIERS: {'title': 'الموردين', 'file': 'نقل-الموردين.xlsx', 'sheet': 'الموردين'},
    DataImport.EXPENSE_TYPES: {'title': 'أنواع المصروفات', 'file': 'نقل-أنواع-المصروفات.xlsx', 'sheet': 'أنواع المصروفات'},
    DataImport.INVOICES: {'title': 'أرشيف الفواتير', 'file': 'نقل-أرشيف-الفواتير.xlsx', 'sheet': INVOICES_SHEET},
}


def columns_of(kind):
    if kind in (DataImport.CUSTOMERS, DataImport.SUPPLIERS):
        return _partner_columns(kind)
    return EXPENSE_COLUMNS if kind == DataImport.EXPENSE_TYPES else INVOICE_COLUMNS


EXAMPLES = {
    DataImport.CUSTOMERS: [['محمد أحمد للتجارة', '0223456789', '01001234567', 'شارع الجيش - طنطا', '123456789', 'نعم',
                            50000, 30, 12500, 'كود لبيرا 105'],
                           ['سوبر ماركت الأمل', '', '01112223334', 'المحلة', '', 'لا', '', 0, -800, '']],
    DataImport.SUPPLIERS: [['شركة النور للأغذية', '0221112223', '01005556667', 'العبور', '987654321', 'نعم', 45, 30000, ''],
                           ['مخازن الحرمين', '', '01223334445', 'المنصورة', '', 'لا', 0, -1500, '']],
    DataImport.EXPENSE_TYPES: [['إيجار المحل', ''], ['نقل وشحن', '5300']],
    DataImport.INVOICES: [['بيع', 'S-1001', '2026-01-05', 'محمد أحمد للتجارة', '', 3420, 3420, ''],
                          ['شراء', 'P-220', '2026-01-07', 'شركة النور للأغذية', '2026-02-20', 15000, 10000, 'باقي 5000']],
}
LINE_EXAMPLES = [['بيع', 'S-1001', 'أرز 1 كجم', 20, 36, 720], ['بيع', 'S-1001', 'سكر 1 كجم', 100, 27, 2700]]


def build_template(kind):
    """The empty sheet to fill (headers on row 1 — read back by header name) + a «طريقة الملء» sheet."""
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = openpyxl.Workbook()
    head_font, head_fill = Font(bold=True, color='FFFFFF', name='Arial'), PatternFill('solid', fgColor='1F2937')

    def table(ws, cols):
        ws.sheet_view.rightToLeft = True
        ws.append([c[1] for c in cols])
        for i, c in enumerate(cols, start=1):
            cell = ws.cell(row=1, column=i)
            cell.font, cell.fill = head_font, head_fill
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            ws.column_dimensions[cell.column_letter].width = max(14, len(c[1]) + 6)
            if c[0] in TEXT_KEYS:
                ws.column_dimensions[cell.column_letter].number_format = '@'
                for row in range(2, TEXT_ROWS + 2):
                    ws.cell(row=row, column=i).number_format = '@'
        ws.freeze_panes = 'A2'

    spec = KINDS[kind]
    ws = wb.active
    ws.title = spec['sheet']
    table(ws, columns_of(kind))
    if kind == DataImport.INVOICES:
        table(wb.create_sheet(LINES_SHEET), LINE_COLUMNS)

    help_ws = wb.create_sheet('طريقة الملء')
    help_ws.sheet_view.rightToLeft = True
    help_ws.column_dimensions['A'].width = 26
    help_ws.column_dimensions['B'].width = 90
    lines = [('', f'نقل {spec["title"]} من البرنامج القديم'), ('', ''),
             ('', 'اكتب البيانات تحت العناوين في شيت «' + spec['sheet'] + '» — ما تغيّرش العناوين ولا ترتيب الصف الأول.'),
             ('', 'الأعمدة اللي عليها * لازمة، والباقي اختياري. ارفع الملف وهتشوف معاينة لكل صف قبل ما يتحفظ أي حاجة.')]
    if kind == DataImport.INVOICES:
        lines.append(('', 'شيت «الأصناف» اختياري: أصناف كل فاتورة (لو عايز تشوفها في الأرشيف).'))
        lines.append(('', 'الأرشيف للعرض بس: مش بيحرّك مخزون ولا قيود ولا أرصدة — الباقي على العميل / المورد بيدخل في رصيده الافتتاحي.'))
    lines += [('', ''), ('العمود', 'الشرح')] + [(c[1], c[3]) for c in columns_of(kind)]
    if kind == DataImport.INVOICES:
        lines += [('', ''), ('شيت «الأصناف»', '')] + [(c[1], c[3]) for c in LINE_COLUMNS]
    lines += [('', ''), ('', 'مثال:')]
    for r in lines:
        help_ws.append(list(r))
    help_ws.append([c[1] for c in columns_of(kind)])
    for ex in EXAMPLES[kind]:
        help_ws.append(ex)
    if kind == DataImport.INVOICES:
        help_ws.append([])
        help_ws.append([c[1] for c in LINE_COLUMNS])
        for ex in LINE_EXAMPLES:
            help_ws.append(ex)
    help_ws['B1'].font = Font(bold=True, size=14, name='Arial')
    return wb


# ---------------------------------------------------------------------------
# Reading a filled template
# ---------------------------------------------------------------------------
def norm(text):
    """The cell as clean text: a whole number Excel stored as a float (1001234567.0) is its integer."""
    if isinstance(text, float) and text.is_integer():
        text = int(text)
    return ' '.join(str(text or '').replace('\u200f', '').replace('\u200e', '').replace('\xa0', ' ').split())


def _key(text):
    return norm(text).lower()


def _header_base(text):
    """«اسم العميل *» / «مدة السداد (أيام)» -> «اسم العميل» / «مدة السداد»."""
    return norm(re.sub(r'\(.*?\)', '', str(text or '')).replace('*', ''))


def _read_sheet(ws, cols):
    rows = ws.iter_rows(values_only=True)
    header = next(rows, None) or ()
    position = {}
    bases = [_header_base(h) for h in header]
    for key, label, required, _ in cols:
        want = _header_base(label)
        if want in bases:
            position[key] = bases.index(want)
        elif required:
            raise ImportFileError(f'شيت «{ws.title}» ناقصه عمود «{label}» في الصف الأول — نزّل القالب واملاه زي ما هو.')
    out = []
    for n, values in enumerate(rows, start=2):
        values = values or ()
        rec = {k: (values[i] if i < len(values) else None) for k, i in position.items()}
        if all(v is None or norm(v) == '' for v in rec.values()):
            continue
        rec['row'] = n
        out.append(rec)
    return out


def read_file(kind, content):
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception:
        raise ImportFileError('الملف مش ملف إكسيل (‎.xlsx) — نزّل القالب واملاه، واحفظه إكسيل.')
    spec = KINDS[kind]
    ws = wb[spec['sheet']] if spec['sheet'] in wb.sheetnames else wb.worksheets[0]
    rows = _read_sheet(ws, columns_of(kind))
    lines = []
    if kind == DataImport.INVOICES and LINES_SHEET in wb.sheetnames:
        lines = _read_sheet(wb[LINES_SHEET], LINE_COLUMNS)
    wb.close()
    if not rows:
        raise ImportFileError(f'شيت «{ws.title}» فاضي — مفيش ولا صف تحت العناوين.')
    return rows, lines


def _number(value, label, errors, default=ZERO):
    if value is None or norm(value) == '':
        return default
    if isinstance(value, bool):
        errors.append(f'«{label}» لازم يكون رقم.')
        return default
    text = norm(value).replace(',', '').replace('٬', '').replace('٫', '.')
    text = text.translate(str.maketrans('٠١٢٣٤٥٦٧٨٩', '0123456789'))
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        errors.append(f'«{label}» لازم يكون رقم (مكتوب: {norm(value)}).')
        return default
    if not number.is_finite():
        errors.append(f'«{label}» لازم يكون رقم.')
        return default
    return number


def _date(value, errors):
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    text = norm(value).translate(str.maketrans('٠١٢٣٤٥٦٧٨٩', '0123456789'))
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y', '%Y/%m/%d', '%d.%m.%Y'):
        try:
            return datetime.datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    errors.append(f'التاريخ مش مفهوم ({text or "فاضي"}) — اكتبه 2026-01-31 أو 31/01/2026.')
    return None


def _yes_no(value, errors):
    text = _key(value)
    if text in ('', 'نعم', 'ايوه', 'أيوه', 'اه', 'آه', 'yes', 'y', '1', 'true', 'صح'):
        return True
    if text in ('لا', 'لأ', 'no', 'n', '0', 'false'):
        return False
    errors.append(f'«خاضع للضريبة» يا نعم يا لا (مكتوب: {norm(value)}).')
    return True


# ---------------------------------------------------------------------------
# Plans: every row with its action, errors and notes — nothing saved
# ---------------------------------------------------------------------------
def _row(rec, **extra):
    return {'row': rec['row'], 'action': NEW, 'errors': [], 'notes': [], **extra}


def _partners_by_name():
    by_name = {}
    for p in Partner.objects.all().only('id', 'name', 'partner_type', 'phone', 'mobile', 'address', 'tax_id', 'notes',
                                        'opening_balance', 'opening_balance_type', 'is_active'):
        by_name.setdefault(_key(p.name), []).append(p)
    return by_name


def plan_partners(kind, rows, opening_date):
    customer = kind == DataImport.CUSTOMERS
    who = 'عميل' if customer else 'مورد'
    existing = _partners_by_name()
    seen, out = {}, []
    for rec in rows:
        r = _row(rec, name=norm(rec.get('name'))[:300])
        errors, notes = r['errors'], r['notes']
        name = r['name']
        if not name:
            errors.append('الاسم فاضي.')
        elif _key(name) in seen:
            errors.append(f'الاسم متكرر في الشيت (صف {seen[_key(name)]}).')
        else:
            seen[_key(name)] = rec['row']
        r['phone'] = norm(rec.get('phone'))[:30]
        r['mobile'] = norm(rec.get('mobile'))[:30]
        r['address'] = norm(rec.get('address'))
        r['notes_text'] = norm(rec.get('notes'))
        tax_id = norm(rec.get('tax_id'))
        if tax_id.endswith('.0'):
            tax_id = tax_id[:-2]
        try:
            r['tax_id'], _ = Partner.clean_identity(tax_id, '')
        except ValidationError as e:
            errors.append(e.messages[0])
            r['tax_id'] = ''
        r['taxable'] = _yes_no(rec.get('taxable'), errors)
        r['credit_limit'] = _number(rec.get('credit_limit'), 'حد الائتمان', errors)
        if r['credit_limit'] < 0:
            errors.append('حد الائتمان مينفعش يكون بالسالب.')
        terms = rec.get('terms')
        try:
            r['terms'], _ = clean_payment_terms(30 if terms is None or norm(terms) == '' else
                                                 _number(terms, 'مدة السداد', errors, default=30))
        except ValidationError as e:
            errors.append(e.messages[0])
            r['terms'] = 30
        opening = money(_number(rec.get('opening'), 'الرصيد الافتتاحي', errors))
        r['opening'] = opening
        if opening:
            owes_us = (opening > 0) == customer
            r['side'] = Partner.OPENING_DEBIT if owes_us else Partner.OPENING_CREDIT
            r['side_label'] = 'عليه لينا' if owes_us else 'ليه عندنا'
        found = existing.get(_key(name), []) if name else []
        if found and not errors:
            fits = [p for p in found if (p.is_customer if customer else p.is_supplier)]
            if not fits:
                errors.append(f'الاسم ده موجود في البرنامج بس مش {who} ({found[0].get_partner_type_display()}) — '
                              f'لو هو الاتنين خلّي نوعه «عميل ومورد» من الكارت، أو غيّر الاسم في الشيت.')
            else:
                p = fits[0]
                r['partner'] = p
                fill = {f: r[f] for f in ('phone', 'mobile', 'address', 'tax_id') if r[f] and not getattr(p, f)}
                r['fill'] = fill
                r['action'] = UPDATE if fill else SKIP
                notes.append('موجود في البرنامج' + (' — هتتكمّل بياناته الفاضية بس' if fill else ' — مفيش جديد'))
                if opening != _signed_opening(p, customer):
                    notes.append(f'رصيده الافتتاحي في البرنامج {_signed_opening(p, customer):,.2f} — مش هيتغيّر من هنا؛ '
                                 'لو محتاج يتعدّل استخدم «تعديل الرصيد الافتتاحي» من كارته.')
        if errors:
            r['action'] = ERROR
        out.append(r)
    return out


def _signed_opening(p, customer):
    amount = money(Decimal(str(p.opening_balance or 0)))
    debit = p.opening_balance_type == Partner.OPENING_DEBIT
    return amount if debit == customer else -amount


def _expense_groups():
    from apps.tenant.accounting.models import Account, JournalItem
    groups = (Account.objects.filter(account_type=Account.EXPENSE, is_active=True, is_cogs=False)
              .exclude(code__in=SYSTEM_EXPENSE_CODES))
    used = set(JournalItem.objects.filter(account__in=groups).values_list('account_id', flat=True).distinct())
    by = {}
    for g in groups:
        if g.id in used:
            continue
        by[_key(g.code)] = g
        by.setdefault(_key(g.name), g)
    return by


def plan_expense_types(rows):
    from apps.tenant.accounting.models import Account
    groups = _expense_groups()
    default = groups.get(DEFAULT_EXPENSE_GROUP)
    existing = {_key(n) for n in Account.objects.filter(account_type=Account.EXPENSE).values_list('name', flat=True)}
    seen, out = {}, []
    for rec in rows:
        r = _row(rec, name=norm(rec.get('name'))[:200])
        errors = r['errors']
        if not r['name']:
            errors.append('اسم نوع المصروف فاضي.')
        elif _key(r['name']) in seen:
            errors.append(f'متكرر في الشيت (صف {seen[_key(r["name"])]}).')
        else:
            seen[_key(r['name'])] = rec['row']
        group_text = norm(rec.get('group'))
        if group_text.endswith('.0'):
            group_text = group_text[:-2]
        group = groups.get(_key(group_text)) if group_text else default
        if group is None:
            errors.append(f'المجموعة «{group_text}» مش موجودة في شجرة الحسابات كمجموعة مصروفات (أو عليها قيود).'
                          if group_text else 'مجموعة «5200 مصاريف تشغيلية» مش موجودة — اكتب مجموعة في العمود.')
        r['group'] = group
        if not errors and _key(r['name']) in existing:
            r['action'] = SKIP
            r['notes'].append('موجود في شجرة الحسابات بنفس الاسم')
        if errors:
            r['action'] = ERROR
        out.append(r)
    return out


KIND_WORDS = {
    LegacyInvoice.SALE: ('بيع', 'مبيعات', 'فاتورة بيع', 'فاتورة مبيعات', 'sale', 'sales'),
    LegacyInvoice.PURCHASE: ('شراء', 'مشتريات', 'فاتورة شراء', 'فاتورة مشتريات', 'purchase'),
    LegacyInvoice.RETURN_SALE: ('مرتجع بيع', 'مرتجع مبيعات', 'مردودات مبيعات', 'مرتجع', 'sale return'),
    LegacyInvoice.RETURN_PURCHASE: ('مرتجع شراء', 'مرتجع مشتريات', 'مردودات مشتريات', 'purchase return'),
}
_KIND_OF_WORD = {_key(w): k for k, words in KIND_WORDS.items() for w in words}
SALE_SIDE = (LegacyInvoice.SALE, LegacyInvoice.RETURN_SALE)


def _kind(value, errors):
    kind = _KIND_OF_WORD.get(_key(value))
    if kind is None:
        errors.append(f'النوع «{norm(value) or "فاضي"}» مش مفهوم — اكتب: بيع / شراء / مرتجع بيع / مرتجع شراء.')
    return kind


def _number_text(value):
    text = norm(value)
    return text[:-2] if text.endswith('.0') and text[:-2].isdigit() else text


def plan_invoices(rows, lines):
    existing = _partners_by_name()
    archived = {(k, _key(n)) for k, n in LegacyInvoice.objects.filter(data_import__reverted_at__isnull=True)
                .values_list('kind', 'number')}
    seen, out, by_key = {}, [], {}
    for rec in rows:
        r = _row(rec, lines=[])
        errors, notes = r['errors'], r['notes']
        r['kind'] = _kind(rec.get('kind'), errors)
        r['kind_label'] = dict(LegacyInvoice.KIND_CHOICES).get(r['kind'], norm(rec.get('kind')))
        r['number'] = _number_text(rec.get('number'))[:60]
        if not r['number']:
            errors.append('رقم الفاتورة فاضي.')
        r['date'] = _date(rec.get('date'), errors)
        r['due_date'] = None
        if rec.get('due_date') is not None and norm(rec.get('due_date')):
            r['due_date'] = _date(rec.get('due_date'), errors)
            if r['due_date'] and r['date'] and r['due_date'] < r['date']:
                errors.append('تاريخ الاستحقاق قبل تاريخ الفاتورة.')
        r['partner_name'] = norm(rec.get('partner'))[:300]
        r['partner'] = None
        if r['partner_name'] and r['kind']:
            sale = r['kind'] in SALE_SIDE
            fits = [p for p in existing.get(_key(r['partner_name']), []) if (p.is_customer if sale else p.is_supplier)]
            if fits:
                r['partner'] = fits[0]
            else:
                errors.append(f'«{r["partner_name"]}» مش موجود {"كعميل" if sale else "كمورد"} في البرنامج — '
                              'انقل العملاء والموردين الأول، أو صحّح الاسم.')
        if rec.get('total') is None or norm(rec.get('total')) == '':
            errors.append('الإجمالي فاضي.')
        r['total'] = money(_number(rec.get('total'), 'الإجمالي', errors))
        r['paid'] = money(_number(rec.get('paid'), 'المدفوع', errors))
        if r['total'] < 0 or r['paid'] < 0:
            errors.append('الإجمالي والمدفوع مينفعش يكونوا بالسالب.')
        elif r['paid'] > r['total']:
            notes.append('المدفوع أكبر من الإجمالي')
        elif r['paid'] < r['total'] and not r['partner_name'] and r['kind']:
            notes.append('فاتورة نقدي عليها باقي — مش على عميل / مورد فمش هتظهر في أعمار الديون')
        r['notes_text'] = norm(rec.get('notes'))[:500]
        key = (r['kind'], _key(r['number']))
        if r['kind'] and r['number']:
            if key in seen:
                errors.append(f'الفاتورة متكررة في الشيت (صف {seen[key]}).')
            else:
                seen[key] = rec['row']
                by_key[key] = r
            if key in archived and not errors:
                r['action'] = SKIP
                notes.append('موجودة في الأرشيف من نقل قبل كده')
        if errors:
            r['action'] = ERROR
        out.append(r)

    line_errors = []
    for rec in lines:
        errors = []
        kind = _kind(rec.get('kind'), errors)
        number = _number_text(rec.get('number'))
        product = norm(rec.get('product'))[:300]
        if not product:
            errors.append('اسم الصنف فاضي.')
        qty = _number(rec.get('quantity'), 'الكمية', errors)
        price = _number(rec.get('price'), 'السعر', errors)
        total = _number(rec.get('total'), 'الإجمالي', errors, default=None)
        inv = by_key.get((kind, _key(number)))
        if inv is None and kind and number:
            errors.append(f'مفيش فاتورة {dict(LegacyInvoice.KIND_CHOICES)[kind]} رقم {number} في شيت «الفواتير».')
        if errors:
            line_errors.append({'row': rec['row'], 'errors': errors})
            continue
        total = money(qty * price if total is None else total)
        inv['lines'].append({'product_name': product, 'quantity': qty, 'price': price, 'total': total})
    return out, line_errors


def make_plan(kind, content, opening_date=None):
    rows, lines = read_file(kind, content)
    line_errors = []
    if kind in (DataImport.CUSTOMERS, DataImport.SUPPLIERS):
        plan_rows = plan_partners(kind, rows, opening_date)
    elif kind == DataImport.EXPENSE_TYPES:
        plan_rows = plan_expense_types(rows)
    else:
        plan_rows, line_errors = plan_invoices(rows, lines)
    counts = {a: sum(1 for r in plan_rows if r['action'] == a) for a in (NEW, UPDATE, SKIP, ERROR)}
    counts['line_errors'] = len(line_errors)
    plan = {'kind': kind, 'rows': plan_rows, 'line_errors': line_errors, 'counts': counts,
            'opening_date': opening_date, 'ok': not counts[ERROR] and not line_errors}
    if kind in (DataImport.CUSTOMERS, DataImport.SUPPLIERS):
        new = [r for r in plan_rows if r['action'] == NEW]
        plan['opening_debit'] = sum((r['opening'] for r in new if r['opening'] > 0), ZERO)
        plan['opening_credit'] = sum((-r['opening'] for r in new if r['opening'] < 0), ZERO)
    if kind == DataImport.INVOICES:
        new = [r for r in plan_rows if r['action'] == NEW]
        plan['lines_count'] = sum(len(r['lines']) for r in new)
        plan['totals'] = {k: sum((r['total'] for r in new if r['kind'] == k), ZERO) for k, _ in LegacyInvoice.KIND_CHOICES}
    return plan


# ---------------------------------------------------------------------------
# Save / undo
# ---------------------------------------------------------------------------
def save_plan(plan, file_name, file_hash, user=None):
    if not plan['ok']:
        raise ValidationError('في صفوف غلط في الملف — صلّحها وارفعه تاني.')
    kind = plan['kind']
    with transaction.atomic():
        imp = DataImport.objects.create(kind=kind, file_name=(file_name or '')[:255], file_hash=file_hash,
                                        opening_date=plan.get('opening_date'), created_by=user)
        if kind in (DataImport.CUSTOMERS, DataImport.SUPPLIERS):
            changes = _save_partners(plan, imp)
        elif kind == DataImport.EXPENSE_TYPES:
            changes = _save_expense_types(plan)
        else:
            changes = _save_invoices(plan, imp)
        imp.changes = changes
        imp.created_count = sum(1 for c in changes if c['created'])
        imp.updated_count = sum(1 for c in changes if not c['created'])
        imp.skipped_count = plan['counts'][SKIP]
        imp.save(update_fields=['changes', 'created_count', 'updated_count', 'skipped_count'])
    from apps.tenant.core.audit import _write
    _write('CREATE', imp, changes={'نقل بيانات': [None, f'{imp.get_kind_display()}: {imp.created_count} جديد، '
                                                        f'{imp.updated_count} اتحدّث — {imp.file_name}']}, user=user)
    return imp


def _save_partners(plan, imp):
    customer = plan['kind'] == DataImport.CUSTOMERS
    changes = []
    for r in plan['rows']:
        if r['action'] == NEW:
            p = Partner(name=r['name'], partner_type=Partner.CUSTOMER if customer else Partner.SUPPLIER,
                        phone=r['phone'], mobile=r['mobile'], address=r['address'], tax_id=r['tax_id'],
                        is_taxable=r['taxable'], credit_limit=r['credit_limit'], payment_terms_days=r['terms'],
                        notes=r['notes_text'])
            if r['opening']:
                p.opening_balance, p.opening_balance_type = abs(r['opening']), r['side']
                p.opening_balance_date = plan['opening_date']
            p.save()
            changes.append({'model': 'partner', 'id': p.id, 'created': True})
        elif r['action'] == UPDATE:
            p = Partner.objects.select_for_update(of=('self',)).get(pk=r['partner'].pk)
            before, after = {}, {}
            for f, v in r['fill'].items():
                if not getattr(p, f):
                    before[f], after[f] = getattr(p, f), v
                    setattr(p, f, v)
            if after:
                p.save(update_fields=list(after) + ['updated_at'])
                changes.append({'model': 'partner', 'id': p.id, 'created': False, 'before': before, 'after': after})
    return changes


def _save_expense_types(plan):
    from apps.tenant.accounting.models import Account
    changes = []
    for r in plan['rows']:
        if r['action'] != NEW:
            continue
        group = Account.objects.select_for_update(of=('self',)).get(pk=r['group'].pk)
        taken = set(Account.objects.filter(code__startswith=f'{group.code}-').values_list('code', flat=True))
        n = 1
        while f'{group.code}-{n}' in taken:
            n += 1
        acc = Account.objects.create(code=f'{group.code}-{n}', name=r['name'], account_type=Account.EXPENSE,
                                     parent=group, allow_direct_payment=True,
                                     description='اتنقل من البرنامج القديم')
        changes.append({'model': 'account', 'id': acc.id, 'created': True})
    return changes


def _save_invoices(plan, imp):
    rows = [r for r in plan['rows'] if r['action'] == NEW]
    invoices = LegacyInvoice.objects.bulk_create([
        LegacyInvoice(data_import=imp, kind=r['kind'], number=r['number'], date=r['date'], due_date=r['due_date'],
                      partner=r['partner'],
                      partner_name=r['partner_name'], total=r['total'], paid=r['paid'], notes=r['notes_text'])
        for r in rows], batch_size=1000)
    LegacyInvoiceLine.objects.bulk_create([
        LegacyInvoiceLine(invoice=inv, **line) for inv, r in zip(invoices, rows) for line in r['lines']],
        batch_size=2000)
    # the archive is undone as a whole (data_import): one change line, not one per invoice
    return [{'model': 'legacy', 'id': imp.id, 'created': True, 'count': len(invoices)}] if invoices else []


def undo_import(imp, user=None):
    """Take a DataImport back: the archive's invoices are deleted; new expense accounts deleted while unused; new
    partners deleted while they have nothing but their opening balance (its entry reversed, their sub-accounts
    deactivated); the cards it filled get their old (empty) fields back. All or nothing."""
    with transaction.atomic():
        imp = DataImport.objects.select_for_update().get(pk=imp.pk)
        if imp.reverted_at:
            raise ValidationError('النقل ده اتلغى قبل كده.')
        if imp.kind == DataImport.INVOICES:
            imp.legacy_invoices.all().delete()
        elif imp.kind == DataImport.EXPENSE_TYPES:
            _undo_accounts(imp)
        else:
            _undo_partners(imp, user)
        imp.reverted_at, imp.reverted_by = timezone.now(), user
        imp.save(update_fields=['reverted_at', 'reverted_by'])
    from apps.tenant.core.audit import _write
    _write('DELETE', imp, changes={'نقل بيانات': [f'{imp.get_kind_display()} — {imp.file_name}', 'اتلغى']}, user=user)
    return imp


def _undo_accounts(imp):
    from apps.tenant.accounting.models import Account, JournalItem
    ids = [c['id'] for c in imp.changes if c['model'] == 'account']
    accounts = list(Account.objects.filter(pk__in=ids))
    used = [a for a in accounts if JournalItem.objects.filter(account=a).exists() or a.get_children().exists()]
    if used:
        raise ValidationError('أنواع مصروفات من النقل ده اتسجّل عليها حركة أو اتعمل تحتها حسابات: '
                              + '، '.join(a.name for a in used[:5]) + ' — مينفعش التراجع.')
    try:
        for a in sorted(accounts, key=lambda a: -a.level):
            a.delete()
    except ProtectedError:
        raise ValidationError('أنواع مصروفات من النقل ده مستخدمة في البرنامج (مصروف / بند) — مينفعش التراجع.')


# what else points at a partner (SET_NULL / CASCADE: a delete would not refuse by itself)
LINKS = ('primary_products', 'route_stops', 'rep_visits', 'price_lists', 'endorsed_cheques')


def _undo_partners(imp, user):
    from apps.tenant.accounting.models import Account, JournalItem
    from apps.tenant.services.journal_service import reverse_entry_if_active
    created_ids = [c['id'] for c in imp.changes if c['model'] == 'partner' and c['created']]
    partners = list(Partner.objects.select_for_update(of=('self',)).filter(pk__in=created_ids)
                    .select_related('opening_journal_entry'))
    if LegacyInvoice.objects.filter(partner__in=partners).exists():
        raise ValidationError('في فواتير في الأرشيف على عملاء / موردين من النقل ده — الغي نقل أرشيف الفواتير الأول.')
    busy = []
    for p in partners:
        accounts = {a for a in (p.receivable_account_id, p.payable_account_id, p.account_id) if a}
        entry = p.opening_journal_entry
        items = JournalItem.objects.filter(account_id__in=accounts)
        if entry is not None:
            items = items.exclude(entry=entry).exclude(entry__reversal_of=entry)
        if items.exists() or any(getattr(p, rel).exists() for rel in LINKS):
            busy.append(p.name)
    if busy:
        raise ValidationError('في عملاء / موردين من النقل ده اتعمل لهم حركة (فواتير / سندات / قيود): '
                              + '، '.join(busy[:5]) + (f' و{len(busy) - 5} غيرهم' if len(busy) > 5 else '')
                              + ' — مينفعش التراجع.')
    for p in partners:
        accounts = {a for a in (p.receivable_account_id, p.payable_account_id, p.account_id) if a}
        if p.opening_journal_entry is not None:
            reverse_entry_if_active(p.opening_journal_entry, reason=f'إلغاء نقل البيانات - {p.name}', user=user)
        try:
            with transaction.atomic():
                Partner.objects.filter(pk=p.pk).delete()
        except ProtectedError:
            raise ValidationError(f'«{p.name}» مستخدم في البرنامج — مينفعش التراجع.')
        Account.objects.filter(pk__in=accounts).update(is_active=False)
    for c in imp.changes:
        if c['model'] == 'partner' and not c['created']:
            p = Partner.objects.select_for_update(of=('self',)).filter(pk=c['id']).first()
            if p is None:
                continue
            # only what still holds the imported value: a field edited since is the user's
            fields = [f for f, v in c['after'].items() if getattr(p, f) == v]
            for f in fields:
                setattr(p, f, c['before'][f])
            if fields:
                p.save(update_fields=fields + ['updated_at'])
