"""
Reading the punch file a fingerprint device (ZKTeco and the like) exports: one row per punch,
with the employee's number on the device, the date and time, and sometimes the punch type.

    headers, rows = read_table(name, data)        # .xlsx / .csv / .txt, any common encoding
    mapping = guess_mapping(headers)              # which column is what (the user confirms it)
    punches, errors = parse_punches(rows, mapping) # [(code, naive local datetime, 'in' | 'out' | None)]

Nothing here touches the database; attendance_services.import_punches turns punches into days.
"""
import csv
import datetime
import io
import re

MAX_ROWS = 200_000
DMY, MDY = 'DMY', 'MDY'

_ARABIC_DIGITS = str.maketrans('٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹', '01234567890123456789')


class PunchFileError(ValueError):
    pass


# ---------------------------------------------------------------------------
# the file -> a table of cells
# ---------------------------------------------------------------------------
def _decode(data):
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        return data.decode('utf-16')
    for enc in ('utf-8-sig', 'cp1256'):        # UTF-8 first; Windows-1256 (Arabic Excel / Windows)
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode('latin-1')


def _read_csv(data):
    text = _decode(data)
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=',;\t|')
    except csv.Error:
        dialect = csv.excel_tab if sample.count('\t') > sample.count(',') else csv.excel
    return [row for row in csv.reader(io.StringIO(text), dialect)]


def _read_xlsx(data):
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:
        raise PunchFileError(f'ملف Excel مش مقروء: {e}')
    try:
        ws = wb.worksheets[0]
        return [list(r) for r in ws.iter_rows(values_only=True)]
    finally:
        wb.close()


def read_table(name, data):
    """(headers, rows): the first non-empty row is the header; cells are str / datetime / date / time / numbers."""
    ext = (name or '').lower().rsplit('.', 1)[-1]
    if ext in ('xlsx', 'xlsm'):
        table = _read_xlsx(data)
    elif ext in ('csv', 'txt', 'tsv', 'dat'):
        table = _read_csv(data)
    else:
        raise PunchFileError('ارفع ملف ‎.xlsx أو ‎.csv.')
    table = [r for r in table if any(_text(c) for c in r)]
    if len(table) < 2:
        raise PunchFileError('الملف فاضي أو مفيهوش غير سطر العناوين.')
    if len(table) > MAX_ROWS:
        raise PunchFileError(f'الملف أكبر من {MAX_ROWS:,} سطر — قسّمه على فترات.')
    width = max(len(r) for r in table)
    headers = [(_text(h) or f'عمود {i + 1}') for i, h in enumerate(list(table[0]) + [''] * (width - len(table[0])))]
    rows = [list(r) + [None] * (width - len(r)) for r in table[1:]]
    return headers, rows


def _text(value):
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


# ---------------------------------------------------------------------------
# which column is what
# ---------------------------------------------------------------------------
def _norm(h):
    return re.sub(r'[\s_\-./]+', '', h.lower())


CODE_NAMES = ('acno', 'no', 'userid', 'id', 'enrollnumber', 'enrollno', 'empno', 'employeeid', 'badgenumber',
              'code', 'pin', 'رقم', 'الرقم', 'رقمالموظف', 'الكود', 'كود')
DATETIME_NAMES = ('datetime', 'checktime', 'timestamp', 'التاريخوالوقت', 'الوقتوالتاريخ')
DATE_NAMES = ('date', 'التاريخ', 'تاريخ', 'اليوم')
TIME_NAMES = ('time', 'الوقت', 'وقت', 'الساعة')
STATE_NAMES = ('state', 'status', 'checktype', 'type', 'inout', 'الحالة', 'النوع', 'نوعالحركة', 'الحركة')


def _find(headers, names, taken=()):
    normed = [_norm(h) for h in headers]
    for name in names:                      # in the order of preference
        for i, h in enumerate(normed):
            if i not in taken and h == name:
                return i
    return None


def guess_mapping(headers):
    """{'code', 'date', 'time', 'state'}: column indexes (time / state may be None; a None time means
    the date column carries the time as well)."""
    code = _find(headers, CODE_NAMES)
    taken = {code}
    dt = _find(headers, DATETIME_NAMES, taken)
    date = time = None
    if dt is not None:
        date = dt
    else:
        date = _find(headers, DATE_NAMES, taken)
        time = _find(headers, TIME_NAMES, taken | {date})
        if date is None and time is not None:       # ZKTeco: one «Time» column holding the date too
            date, time = time, None
    state = _find(headers, STATE_NAMES, taken | {date, time})
    return {'code': code, 'date': date, 'time': time, 'state': state, 'order': ''}


# ---------------------------------------------------------------------------
# cells -> punches
# ---------------------------------------------------------------------------
_DATE_RE = re.compile(r'(\d{1,4})\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{1,4})')
_TIME_RE = re.compile(r'(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.|ص|م)?', re.I)


def _date_parts(value):
    """(a, b, year) with a / b still in the file's order, or a date when the cell is one."""
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    m = _DATE_RE.search(_text(value).translate(_ARABIC_DIGITS))
    if not m:
        return None
    x, y, z = m.groups()
    if len(x) == 4:                                  # 2026-12-01: always year-month-day
        return datetime.date(int(x), int(y), int(z))
    year = int(z) + (2000 if len(z) <= 2 else 0)
    return (int(x), int(y), year)


def detect_order(rows, mapping):
    """DMY / MDY when the file tells (a part above 12), else '' (ambiguous: the user chooses)."""
    col = mapping.get('date')
    if col is None:
        return ''
    for r in rows:
        parts = _date_parts(r[col])
        if isinstance(parts, tuple):
            if parts[0] > 12:
                return DMY
            if parts[1] > 12:
                return MDY
    return ''


def _time_of(value):
    if isinstance(value, datetime.datetime):
        return value.time()
    if isinstance(value, datetime.time):
        return value
    if isinstance(value, float) and 0 <= value < 1:          # an Excel time fraction
        seconds = round(value * 86400)
        return datetime.time(seconds // 3600 % 24, seconds // 60 % 60, seconds % 60)
    m = _TIME_RE.search(_text(value).translate(_ARABIC_DIGITS))
    if not m:
        return None
    h, mi, se, ampm = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0), (m.group(4) or '').lower()
    if ampm in ('pm', 'p.m.', 'م') and h < 12:
        h += 12
    elif ampm in ('am', 'a.m.', 'ص') and h == 12:
        h = 0
    if h > 23 or mi > 59 or se > 59:
        return None
    return datetime.time(h, mi, se)


IN_WORDS = ('in', 'checkin', 'cin', 'i', '0', 'دخول', 'حضور', 'breakin', 'otin')
OUT_WORDS = ('out', 'checkout', 'cout', 'o', '1', 'خروج', 'انصراف', 'breakout', 'otout')


def _state_of(value):
    v = _norm(_text(value))
    if v in IN_WORDS:
        return 'in'
    if v in OUT_WORDS:
        return 'out'
    return None


def parse_punches(rows, mapping):
    """([(code, naive datetime, state)], [row errors]). The date order is mapping['order'] (DMY by default)."""
    code_col, date_col, time_col, state_col = (mapping.get(k) for k in ('code', 'date', 'time', 'state'))
    if code_col is None or date_col is None:
        raise PunchFileError('اختار عمود رقم الموظف وعمود التاريخ.')
    order = mapping.get('order') or DMY
    punches, errors = [], []
    for n, r in enumerate(rows, start=2):
        code = _text(r[code_col])
        if not code:
            continue
        parts = _date_parts(r[date_col])
        clock = _time_of(r[time_col] if time_col is not None else r[date_col])
        try:
            if isinstance(parts, tuple):
                a, b, year = parts
                day, month = (a, b) if order == DMY else (b, a)
                parts = datetime.date(year, month, day)
        except ValueError:
            parts = None
        if parts is None or clock is None:
            errors.append(f'سطر {n}: تاريخ / وقت مش مفهوم ({_text(r[date_col])} {_text(r[time_col]) if time_col is not None else ""})'.strip())
            continue
        punches.append((code, datetime.datetime.combine(parts, clock),
                        _state_of(r[state_col]) if state_col is not None else None))
    return punches, errors
