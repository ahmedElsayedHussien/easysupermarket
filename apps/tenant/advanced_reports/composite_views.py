"""The screen of a composite report (engine.composite): the period, the branch, its own filters, a click on a column to
sort by it, pages, Excel, and «احفظ كتقرير مفضل» like any report of the section. A figure leads to the single-source
report it equals."""
from urllib.parse import parse_qsl

from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse

from .engine import periods
from .engine.composite import COMPOSITES, run_composite
from .engine.definition import Selection
from .engine.query import TOO_HEAVY, ReportTooHeavy
from .models import SavedReport
from .views import EXPORT_MAX_ROWS, PAGE_SIZE, SHARE_PERMISSION, fmt, reports_user, screen_url

SAVED_PREFIX = 'composite:'               # SavedReport.dataset of a composite report


def composite_of(dataset):
    """The composite report a SavedReport.dataset names, or None."""
    return COMPOSITES.get(dataset[len(SAVED_PREFIX):]) if dataset.startswith(SAVED_PREFIX) else None


def composite_url(composite, query='', **extra):
    parts = [query] if query else []
    parts += [f'{k}={v}' for k, v in extra.items()]
    return reverse('advanced_reports:composite', args=[composite.key]) + ('?' + '&'.join(parts) if parts else '')


def clean_query(composite, request, query):
    """The choices of a posted query string, as the screen reads them (what is saved)."""
    return composite.query(composite.context(request, dict(parse_qsl(query or ''))))


def _text(column, row, ctx):
    value = getattr(row, f'c_{column.key}', None)
    if column.text is not None:
        return column.text(row, ctx) or '—'
    if column.format == 'number':
        return '—' if value is None else f'{value:,.1f}'.removesuffix('.0')
    if column.is_number:
        return fmt(value, column.format)
    return value or '—'


def _link(column, row, ctx):
    target = column.link(row, ctx) if column.link else (
        column.figures[0].selection(ctx, row.pk) if len(column.figures) == 1 else None)
    if not target or (column.is_number and not getattr(row, f'c_{column.key}', None)):
        return ''
    return screen_url(target) if isinstance(target, Selection) else target


def _branch_note(report, ctx):
    return report.branch_note if ctx['branch_ids'] is not None else ''


@reports_user
def composite(request, key):
    report = COMPOSITES.get(key)
    if report is None:
        raise Http404
    if not report.allowed(request.user):
        messages.error(request, 'مالكش صلاحية على التقرير ده.')
        return redirect('advanced_reports:index')
    ctx = report.context(request, request.GET)
    query = report.query(ctx)
    saved = None
    if request.GET.get('saved', '').isdigit():
        saved = SavedReport.visible_to(request.user).filter(pk=int(request.GET['saved']),
                                                            dataset=SAVED_PREFIX + report.key).first()
    title = saved.name if saved else report.title
    page = request.GET.get('page', '')
    try:
        if request.GET.get('export') == 'excel':
            return _excel(request, report, ctx, title)
        result = run_composite(report, ctx, int(page) if page.isdigit() and len(page) < 9 else 1, PAGE_SIZE)
    except ReportTooHeavy:
        messages.error(request, TOO_HEAVY)
        result = None

    from apps.tenant.core.models import Branch
    context = {
        'title': title, 'report': report, 'ctx': ctx, 'query': query, 'result': result, 'saved_report': saved,
        'periods': periods.PERIODS, 'dataset': SAVED_PREFIX + report.key,
        'branches': [] if ctx['scope'] or ctx['unassigned'] else
        list(Branch.objects.filter(is_active=True).order_by('name').values_list('pk', 'name')),
        'filters': [{'f': f, 'value': ctx[f.key], 'options': f.options(request) if f.options else []}
                    for f in report.visible_filters(request.user, ctx)],
        'can_share': request.user.has_perm(SHARE_PERMISSION),
        'branch_note': _branch_note(report, ctx),
        'export_url': composite_url(report, query, export='excel'),
    }
    if result is not None:
        heads = []
        for c in result['columns']:
            on = ctx['sort'] == c.key
            flip = 'asc' if on and ctx['direction'] == 'desc' or not on and not (c.is_number or c.format == 'days') \
                else 'desc'
            heads.append({'label': c.label_of(ctx), 'num': c.is_number, 'arrow': ('▼' if ctx['direction'] == 'desc' else '▲')
                          if on else '',
                          'url': composite_url(report, report.query(ctx, sort=c.key, dir=flip)) if c.sortable else ''})
        context.update(
            heads=heads,
            rows=[[{'text': _text(c, row, ctx), 'link': _link(c, row, ctx), 'num': c.is_number,
                    'key': c.key} for c in result['columns']] for row in result['rows']],
            totals=[{'text': fmt(result['totals'][c.key], c.format) if c.key in result['totals'] else
                     ('الإجمالي (كل النتيجة)' if i == 0 else ''), 'num': c.is_number}
                    for i, c in enumerate(result['columns'])])
    return render(request, 'advanced_reports/composite.html', context)


def _excel(request, report, ctx, title):
    """The same columns as the screen, every row of the result (up to EXPORT_MAX_ROWS)."""
    from apps.tenant.core.excel import build_workbook, excel_response
    result = run_composite(report, ctx, limit=EXPORT_MAX_ROWS)
    columns = result['columns']
    formats = {'money': 'money', 'qty': 'qty', 'number': 'qty', 'days': 'int'}

    def value(c, row):
        raw = getattr(row, f'c_{c.key}', None)
        if c.format == 'days':
            return (ctx['today'] - raw).days if raw else None
        if c.is_number:
            return float(raw) if raw is not None else None
        text = _text(c, row, ctx)
        return None if text == '—' else text
    head = [(c.label_of(ctx) + (' (يوم)' if c.format == 'days' else ''), None, formats.get(c.format, 'text'))
            for c in columns]
    totals = [float(result['totals'][c.key]) if c.key in result['totals'] else ('الإجمالي' if i == 0 else '')
              for i, c in enumerate(columns)]
    wb = build_workbook(title, head, [[value(c, row) for c in columns] for row in result['rows']],
                        period=f'{ctx["date_from"]} ← {ctx["date_to"]} — الأرصدة في {ctx["today"]}', totals=totals,
                        notes=[n for n in (*report.notes, _branch_note(report, ctx)) if n], sheet_name='تقرير', request=request)
    return excel_response(wb, f'{report.key}.xlsx')
