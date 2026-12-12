"""
Every Excel the application exports, one look (the screens' reports, statements, lists):

    wb = build_workbook('تقرير الحضور', columns=[('الموظف', 'name'), ('الصافي', 'net', 'money')], rows=rows,
                        period='ديسمبر 2026', totals={'name': 'الإجمالي', 'net': total}, request=request)
    return excel_response(wb, 'attendance.xlsx')

* right to left, an Arabic font, the company's name / the title / the period (and any ``notes``) above the table;
* the header row bold on a dark fill and frozen, repeated on every printed page; columns sized to their content;
* figures formatted by the column's format: money (#,##0.00), qty / number (#,##0 or #,##0.### — no stray dot),
  int (#,##0), pct (0.00"%": the value is already a percent), hours (0.00), date (yyyy-mm-dd), datetime, time, text; auto (by the
  value's type: a whole number, a decimal as money, a date);
* the totals line bold with a top border; ``footer`` lines under the table.

A column is (label, key[, format]): ``key`` reads a dict row by name, or is a callable(row); a list / tuple row
(a totals line, say) is read by the column's position (or by ``key`` when it is an int). A row may be wrapped in ``Row(values, bold=, indent=, fill=)`` (subtotals, the statements' levels,
an opening balance). More sheets: ``sheets=[Sheet(name, columns, rows, totals=…), …]``.

Import templates (a file the application reads back: the header must stay on row 1) are not built here.
"""
import datetime
from dataclasses import dataclass, field
from decimal import Decimal
from urllib.parse import quote

FONT_NAME = 'Arial'                  # renders Arabic everywhere (Windows / LibreOffice / Excel online)
HEADER_FILL = '1F2937'
FORMATS = {
    'money': '#,##0.00',
    'int': '#,##0',
    'pct': '0.00"%"',
    'hours': '0.00',
    'date': 'yyyy-mm-dd',
    'datetime': 'yyyy-mm-dd hh:mm',
    'time': 'hh:mm:ss',
}
NUMERIC = ('money', 'int', 'pct', 'hours', 'qty', 'number', 'auto')


@dataclass
class Row:
    values: object                   # dict / list / tuple, read by the columns' keys
    bold: bool = False
    indent: int = 0                  # the first column's indent level (the statements' tree)
    fill: str = ''                   # a background colour (hex, e.g. 'FFF3CD')


@dataclass
class Sheet:
    name: str
    columns: list
    rows: list = field(default_factory=list)
    totals: object = None
    title: str = ''                  # '' = the workbook's title
    period: str = ''
    notes: tuple = ()
    footer: tuple = ()


def _col(spec):
    label, key = spec[0], spec[1]
    fmt = spec[2] if len(spec) > 2 and spec[2] else 'text'
    return label, key, fmt


def _value(row, key, position):
    if isinstance(row, (list, tuple)):
        if isinstance(key, int):
            return row[key] if key < len(row) else None
        return row[position] if position < len(row) else None     # a list row: by the column's position
    if callable(key):
        return key(row)
    if isinstance(row, dict):
        return row.get(key)
    try:
        return row[key]
    except (IndexError, KeyError, TypeError):
        return None


def _number_format(fmt, value):
    if fmt == 'auto':                # a generic list (the old reports' get_csv_row): by the value's type
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return FORMATS['int']
        if isinstance(value, (Decimal, float)):
            return FORMATS['money']
        if isinstance(value, (datetime.date, datetime.datetime)):
            return FORMATS['date']
        return None
    if fmt in ('qty', 'number'):
        try:
            whole = Decimal(str(value)) == Decimal(str(value)).to_integral_value()
        except Exception:  # noqa: BLE001 - not a number: left as it is
            return None
        return '#,##0' if whole else '#,##0.###'
    return FORMATS.get(fmt)


def _cell_value(value, fmt):
    if value is None or value == '':
        return None
    if fmt in ('date', 'datetime', 'time') and isinstance(value, str):
        return value
    if isinstance(value, datetime.datetime) and value.tzinfo is not None:
        from django.utils import timezone
        return timezone.localtime(value).replace(tzinfo=None)
    if fmt in NUMERIC and isinstance(value, str):
        return value                 # «—», «جديد» … stay text
    return value


def _write_sheet(ws, title, company, period, notes, columns, rows, totals, footer):
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    cols = [_col(c) for c in columns]
    width = max(len(cols), 1)
    last = get_column_letter(width)
    ws.sheet_view.rightToLeft = True
    bold = Font(name=FONT_NAME, bold=True)
    widths = [len(str(label)) + 2 for label, _, _ in cols]

    line = 1
    for text, size in ((company, 14), (title, 13), (period, 11)):
        if not text:
            continue
        ws.cell(row=line, column=1, value=text).font = Font(name=FONT_NAME, bold=True, size=size)
        if width > 1:
            ws.merge_cells(f'A{line}:{last}{line}')
        line += 1
    for text in notes or ():
        ws.cell(row=line, column=1, value=text).font = Font(name=FONT_NAME, size=10)
        if width > 1:
            ws.merge_cells(f'A{line}:{last}{line}')
        line += 1
    line += 1                                            # a blank line before the table

    header = line
    head_font = Font(name=FONT_NAME, bold=True, color='FFFFFF')
    head_fill = PatternFill('solid', fgColor=HEADER_FILL)
    for i, (label, _, _) in enumerate(cols, start=1):
        c = ws.cell(row=header, column=i, value=label)
        c.font, c.fill = head_font, head_fill
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)

    def put(r, row, style_bold=False, indent=0, fill=''):
        values = row.values if isinstance(row, Row) else row
        style_bold = style_bold or (isinstance(row, Row) and row.bold)
        indent = indent or (row.indent if isinstance(row, Row) else 0)
        fill = fill or (row.fill if isinstance(row, Row) else '')
        for i, (_, key, fmt) in enumerate(cols, start=1):
            v = _cell_value(_value(values, key, i - 1), fmt)
            c = ws.cell(row=r, column=i, value=v)
            if v is not None and not isinstance(v, str):
                nf = _number_format(fmt, v)
                if nf:
                    c.number_format = nf
            if style_bold:
                c.font = bold
            if fill:
                c.fill = PatternFill('solid', fgColor=fill)
            if i == 1 and indent:
                c.alignment = Alignment(indent=indent)
            if v is not None:
                shown = f'{v:,.2f}' if isinstance(v, (Decimal, float)) else str(v)
                widths[i - 1] = max(widths[i - 1], len(shown) + 2)

    r = header + 1
    for row in rows:
        put(r, row)
        r += 1
    if totals is not None:
        put(r, totals, style_bold=True)
        top = Border(top=Side(style='medium'))
        for i in range(1, width + 1):
            ws.cell(row=r, column=i).border = top
        r += 1
    for text in footer or ():
        ws.cell(row=r, column=1, value=text).font = bold
        if width > 1:
            ws.merge_cells(f'A{r}:{last}{r}')
        r += 1

    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = min(max(w, 8), 60)
    ws.freeze_panes = f'A{header + 1}'
    ws.print_title_rows = f'{header}:{header}'
    if width > 7:
        ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.oddFooter.center.text = 'صفحة &P من &N'
    return header


def build_workbook(title, columns=None, rows=(), company=None, period='', totals=None, sheets=(), notes=(),
                   footer=(), sheet_name='', request=None):
    """The workbook: a first sheet of ``columns`` / ``rows`` (when given), then ``sheets``. ``company`` None:
    the company's name from the settings (core.company)."""
    import openpyxl
    from openpyxl.styles import Font
    from openpyxl.utils.indexed_list import IndexedList

    if company is None:
        from apps.tenant.core.company import company_profile
        company = company_profile(request).get('name') or ''
    wb = openpyxl.Workbook()
    wb._fonts = IndexedList([Font(name=FONT_NAME, size=11)])      # the default font of every cell: Arabic
    all_sheets = []
    if columns is not None:
        all_sheets.append(Sheet(sheet_name or title, columns, rows, totals, title, period, notes, footer))
    all_sheets += list(sheets)
    for n, sheet in enumerate(all_sheets):
        ws = wb.active if n == 0 else wb.create_sheet()
        ws.title = _sheet_title(sheet.name)
        _write_sheet(ws, sheet.title or title, company, sheet.period or period, sheet.notes, sheet.columns,
                     sheet.rows, sheet.totals, sheet.footer)
    return wb


def _sheet_title(name):
    for ch in '[]:*?/\\':
        name = name.replace(ch, ' ')
    return (name or 'تقرير')[:31]


def excel_response(wb, filename):
    from django.http import HttpResponse
    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f"attachment; filename*=UTF-8''{quote(filename)}"
    wb.save(response)
    return response


def read_table(content, sheet=None):
    """A built workbook's table, for tests and checks: the header row first (the frozen row above the data), then
    every row under it, as tuples of values."""
    import io
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(content))
    ws = wb[sheet] if sheet else wb.active
    header = int(''.join(ch for ch in ws.freeze_panes or 'A2' if ch.isdigit())) - 1
    return list(ws.iter_rows(min_row=header, values_only=True))
