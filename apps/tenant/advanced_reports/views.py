"""The section's page (ready-made reports as cards, «تقاريري», a new report per source) and THE report screen of a
source: the user builds it from the source's own choices — «اعرض حسب» (one dimension, a second for a pivot), the
figures, a multi-select filter per dimension, the period, the comparison, the sort and top N, the view (table /
pivot / chart / heatmap). Every choice is in the URL. Drilling down, Excel, print and «احفظ كتقرير مفضل»."""
from functools import wraps
from decimal import Decimal
from urllib.parse import parse_qs, urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.datastructures import MultiValueDict
from django.views.decorators.http import require_POST

from apps.tenant.core.modules import is_open

from .engine import periods
from .engine.composite import COMPOSITES
from .engine.definition import MAX_DIMS, TWO_DIM_VIEWS, VIEWS, Selection, column_order
from .engine.query import TOO_HEAVY, ReportTooHeavy, effective_order, run
from .engine.registry import DATASETS, PRESETS
from .engine.titles import order_hint, top_title
from .models import SavedReport

EXPORT_MAX_ROWS = 50000
PAGE_SIZE = 50
CHART_POINTS = 30
CHART_SERIES = 8
SHARE_PERMISSION = 'advanced_reports.share_savedreport'


def fmt(value, kind):
    if value is None:
        return '—'
    if kind == 'count':
        return f'{int(value):,}'
    if kind == 'pct':
        return f'{Decimal(value):,.1f}%'
    if kind == 'qty':
        text = f'{Decimal(value):,.3f}'.rstrip('0').rstrip('.')
        return text if text not in ('', '-0') else '0'
    return f'{Decimal(value):,.2f}'


def _pct_text(pct):
    text = f'{abs(Decimal(pct)):,.1f}'
    return (text[:-2] if text.endswith('.0') else text) + '%'


def _cmp(cell, kind, better='neutral'):
    """One line under a number: ▲ / ▼ and the change % («جديد» when the earlier period was zero, nothing when both
    are); green when it moved the good way for this measure (Measure.better), red the other, grey when neutral;
    the earlier figure and the difference in the tooltip."""
    if not cell:
        return None
    prev, diff = cell['prev'] or Decimal('0'), cell['diff'] or Decimal('0')
    cur = prev + diff
    if prev == 0 and cur == 0:
        return None
    if prev == 0:
        text = 'جديد'
    elif diff == 0:
        text = '0%'
    else:
        text = f'{"▲" if diff > 0 else "▼"} {_pct_text(diff * 100 / abs(prev))}'
    if diff == 0 or better not in ('up', 'down'):
        tone = 'neutral'
    else:
        tone = 'good' if (diff > 0) == (better == 'up') else 'bad'
    sign = '+' if diff > 0 else ''
    return {'text': text, 'tone': tone,
            'tip': f'الفترة اللي فاتت: {fmt(prev, kind)} — الفرق: {sign}{fmt(diff, kind)}'}


def screen_url(selection, **extra):
    query = selection.query()
    if extra:
        query += '&' + urlencode(extra)
    return reverse('advanced_reports:source', args=[selection.dataset]) + '?' + query


def _dataset(request, key):
    ds = DATASETS.get(key)
    if ds is None:
        raise Http404
    return ds


def can_open_section(user):
    """The section opens for whom may open one of its sources (reports_user) — the sidebar's rule too."""
    return any(ds.allowed(user) for ds in DATASETS.values())


def reports_user(view):
    """The section is closed to whom may open none of its sources — checked before any lookup (never a 404 that
    tells an id exists)."""
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not can_open_section(request.user):
            messages.error(request, 'مالكش صلاحية على أي تقرير متقدم.')
            return redirect('core:main_screen')
        return view(request, *args, **kwargs)
    return login_required(wrapper)


def _is_admin(user):
    from apps.tenant.core.access import is_tenant_admin
    return is_tenant_admin(user)


# --- the section's page ------------------------------------------------------------------------------------------

@reports_user
def index(request):
    """The ready-made reports, the user's saved reports and a new report — section by section (المبيعات /
    المشتريات / المخزون), only of the sources the user may open."""
    user = request.user
    sections = {}
    for ds in DATASETS.values():
        if ds.allowed(user) and is_open('reports', f'source:{ds.key}'):
            sec = sections.setdefault(ds.section or ds.label, {'sources': [], 'saved': [], 'presets': []})
            sec['sources'].append({'label': ds.label, 'url': reverse('advanced_reports:source', args=[ds.key])})
    for p in PRESETS.values():
        ds = DATASETS[p.selection.dataset]
        if ds.allowed(user) and is_open('reports', f'source:{ds.key}') and is_open('reports', f'preset:{p.key}'):
            sections[ds.section or ds.label]['presets'].append({
                'title': p.title, 'description': p.description, 'source': ds.label,
                'url': screen_url(p.selection, preset=p.key)})
    for s in SavedReport.visible_to(user).select_related('owner'):
        ds = DATASETS.get(s.dataset)
        if ds is not None and ds.allowed(user) and is_open('reports', f'source:{ds.key}'):
            sections[ds.section or ds.label]['saved'].append({'report': s, 'source': ds.label})
    from .composite_views import SAVED_PREFIX, composite_of, composite_url
    composites = [c for c in COMPOSITES.values() if c.allowed(user)]
    if composites:
        sections['تقارير مركّبة'] = {
            'sources': [],
            'presets': [{'title': c.title, 'description': c.description, 'source': 'تقرير مركّب',
                         'url': composite_url(c)} for c in composites],
            'saved': [{'report': s, 'source': composite_of(s.dataset).title}
                      for s in SavedReport.visible_to(user).filter(dataset__in=[SAVED_PREFIX + c.key for c in composites])
                      .select_related('owner')]}
    if user.has_perm('core.view_accounting_reports'):             # «القوائم المالية»: computed by accounting
        from .statements_views import KINDS, SAVED_DATASET
        about = {'income': 'الإيرادات والتكاليف والمصروفات لحد صافي الربح — بالشهر أو بالفرع',
                 'balance': 'الأصول والخصوم وحقوق الملكية في تاريخ — متوازنة',
                 'trial': 'أول المدة والحركة وآخر المدة لكل حساب، بالمستوى',
                 'cash': 'المقبوض والمدفوع من الأنشطة التشغيلية والاستثمارية والتمويلية'}
        sections['القوائم المالية'] = {
            'sources': [],
            'presets': [{'title': label, 'description': about[key], 'source': 'القوائم المالية',
                         'url': reverse('advanced_reports:statements') + f'?kind={key}'} for key, label in KINDS]
            + [{'title': 'النسب المالية', 'description': 'السيولة والربحية والنشاط والمديونية، بالمعادلة والأرقام '
                'اللي اتحسبت منها', 'source': 'القوائم المالية', 'url': reverse('advanced_reports:statements_ratios')}],
            'saved': [{'report': s, 'source': 'القوائم المالية'}
                                     for s in SavedReport.visible_to(user).filter(dataset=SAVED_DATASET)
                                     .select_related('owner')]}
    return render(request, 'advanced_reports/index.html', {'title': 'تقارير متقدمة', 'sections': sections})


@reports_user
def preset(request, key):
    p = PRESETS.get(key)
    if p is None:
        raise Http404
    return redirect(screen_url(p.selection, preset=p.key))


# --- the report screen ------------------------------------------------------------------------------------------

def _filter_boxes(request, ds, sel, filters):
    """Every dimension with options: its multi-select (a fixed list / a small table), or a search box (a big table)
    with its chosen values as chips. A dimension without options keeps its values as hidden inputs (a drill)."""
    boxes, hidden, chips = [], [], []
    for key, dim in ds.dimensions.items():
        chosen = filters.get(key, [])
        labels = {}
        if chosen:
            real = [v for v in chosen if v != '__none__']
            labels = {k: lbl for k, lbl in dim.options(request, ids=real)} if dim.filter_ui else {}
            for v in chosen:
                shown = dim.empty_label if v == '__none__' else labels.get(v, dim.label_of(v, None))
                rest = [r for r in sel.filters.get(key, []) if dim.parse(r) != v]
                chips.append({'label': dim.label, 'value': shown,
                              'remove_url': screen_url(sel.replace(filters={**sel.filters, key: rest}))})
        ui = dim.filter_ui
        if ui in ('choices', 'list'):
            boxes.append({'key': key, 'label': dim.label, 'ui': 'list',
                          'options': [(dim.url_value(v), lbl, v in chosen) for v, lbl in dim.options(request)]})
        elif ui == 'search':
            boxes.append({'key': key, 'label': dim.label, 'ui': 'search',
                          'url': reverse('advanced_reports:options', args=[ds.key, key]),
                          'chosen': [(dim.url_value(v), dim.empty_label if v == '__none__'
                                      else labels.get(v, dim.label_of(v, None))) for v in chosen]})
        else:
            hidden += [(f'f_{key}', dim.url_value(v)) for v in chosen]
    return boxes, hidden, chips


def _pivot(result, measure):
    """d1 rows × d2 columns of one figure, with the row and column subtotals (their own queries)."""
    sel_dims = result.dims
    heads = [(r['keys'][0][1], r['keys'][0][2]) for r in result.col_totals]
    cells = {(r['keys'][0][1], r['keys'][1][1]): r['values'].get(measure.key) for r in result.rows}
    numbers = [abs(float(v)) for v in cells.values() if v is not None]
    top = max(numbers) if numbers else 0
    lines = []
    for r in result.row_totals:
        v1 = r['keys'][0][1]
        line = []
        for v2, _ in heads:
            v = cells.get((v1, v2))
            line.append({'text': fmt(v, measure.format) if v is not None else '',
                         'heat': round(abs(float(v)) / top, 2) if v is not None and top else 0})
        lines.append({'label': r['keys'][0][2], 'cells': line, 'total': fmt(r['values'].get(measure.key),
                                                                              measure.format)})
    return {'measure': measure, 'corner': sel_dims, 'heads': [lbl for _, lbl in heads], 'lines': lines,
            'col_totals': [fmt(r['values'].get(measure.key), measure.format) for r in result.col_totals],
            'total': fmt(result.totals.get(measure.key), measure.format)}


def _fixed(result, measure):
    """«محوري بأعمدة ثابتة»: each row of the first dimension (sorted like the rows) with its extra columns, one cell
    per fixed value of the second (its ``choices``, in order — an empty one too), then the row's other figures; a
    total under every column (the engine's, over the whole result). A cell leads down to the source's document
    (``drill_end``) of that row and column; a side figure wherever the source says (Dataset.side_link)."""
    ds, sel = result.dataset, result.selection
    d1, d2 = result.dims
    dim1, dim2 = ds.dimensions[d1], ds.dimensions[d2]
    heads = list(dim2.choices.items())
    attr_keys = result.attrs.get(d1, [])
    attributes = [dim1.attributes[a] for a in attr_keys]
    side = [c for c in result.columns if c.key != measure.key]
    cells = {(r['keys'][0][1], r['keys'][1][1]): r['values'].get(measure.key) for r in result.rows}
    col_totals = {r['keys'][0][1]: r['values'].get(measure.key) for r in result.col_totals}

    def down(v1, v2):
        if not ds.drill_end:
            return ''
        return screen_url(sel.replace(
            d1=ds.drill_end, d2='', d3='', d4='', columns=[], drill=[], top=0, view='table', pivot_measure='',
            attrs={ds.drill_end: list(ds.drill_attrs)} if ds.drill_attrs else {},
            filters={**sel.filters, d1: [dim1.url_value(v1)], d2: [dim2.url_value(v2)]}))

    lines = []
    for r in result.row_totals:
        v1 = r['keys'][0][1]
        raw_attrs = r.get('attrs', {}).get(d1, [])
        line = {'label': r['keys'][0][2], 'link': dim1.link(v1) if dim1.link else '', 'value': v1,
                'attrs': [_attr_text(a, v) for a, v in zip(attributes, raw_attrs)], 'raw_attrs': raw_attrs,
                'cells': [], 'side': []}
        for v2, _ in heads:
            v = cells.get((v1, v2))
            line['cells'].append({'value': v, 'text': fmt(v, measure.format) if v else '',
                                  'link': down(v1, v2) if v else ''})
        for c in side:
            v = r['values'].get(c.key)
            line['side'].append({'value': v, 'text': fmt(v, c.format),
                                 'link': ds.side_link(c.key, d1, v1, sel) if v else ''})
        lines.append(line)
    return {'measure': measure, 'dim_label': dim1.label, 'attributes': attributes,
            'attr_heads': [a.label for a in attributes], 'heads': [lbl for _, lbl in heads], 'side': side,
            'side_heads': [c.label for c in side], 'lines': lines,
            'col_totals': [{'value': col_totals.get(v2), 'text': fmt(col_totals.get(v2), measure.format)}
                           for v2, _ in heads],
            'side_totals': [{'value': result.totals.get(c.key), 'text': fmt(result.totals.get(c.key), c.format)}
                            for c in side],
            'year': sel.year or result.date_to.year, 'col_label': dim2.label}


def _chart(result, measure, kind):
    """One series of the first dimension (more dimensions: its groups' totals — the database's)."""
    if kind not in ('bar', 'line', 'pie') or measure is None:
        return None
    rows = result.group_totals if result.dims[1:] else result.rows
    rows = rows if kind == 'line' else rows[:CHART_POINTS]
    return {'type': kind, 'labels': [r['keys'][0][2] for r in rows],
            'datasets': [{'label': measure.label, 'data': [float(r['values'].get(measure.key) or 0) for r in rows]}]}


def _attr_text(attribute, value):
    if value is not None and not attribute.choices and attribute.format in ('money', 'qty', 'count'):
        return fmt(value, attribute.format)
    return str(attribute.text(value))


def _table_columns(result):
    """The table's columns in display order (engine.definition.column_order): each {'key', 'kind' (dim / attr /
    num), 'label', 'dim', 'attr', 'column' (a figure's Column), 'index' (the attribute's place in its row)}."""
    ds, sel = result.dataset, result.selection
    columns = {c.key: c for c in result.columns}
    out = []
    for key in column_order(sel, result.dims, result.attrs, [c.key for c in result.columns]):
        kind, _, rest = key.partition(':')
        if kind == 'd':
            out.append({'key': key, 'kind': 'dim', 'label': ds.dimensions[rest].label, 'dim': rest})
        elif kind == 'a':
            dim, _, attr = rest.partition('.')
            out.append({'key': key, 'kind': 'attr', 'label': ds.dimensions[dim].attributes[attr].label, 'dim': dim,
                        'attr': attr, 'index': result.attrs[dim].index(attr)})
        else:
            c = columns[rest]
            out.append({'key': key, 'kind': 'num', 'label': c.label, 'column': c})
    return out


def _label_slot(table_cols):
    """Where a subtotal's / the total's name goes: the first column that is not a figure."""
    return next((i for i, c in enumerate(table_cols) if c['kind'] != 'num'), 0)


def _grouped(result):
    """A subtotal under each group of the first dimension: more than one dimension, «إجماليات فرعية» on, a table."""
    sel = result.selection
    return bool(result.group_totals) and sel.subtotals and sel.view == 'table' and not sel.is_pivot


def _display_rows(result):
    """The table's lines in order: ('row', row, first of its group) and, after each group, ('sub', its subtotal).
    The rows came grouped (_group_rows) — the subtotals are the database's (Result.group_totals)."""
    if not _grouped(result):
        return [('row', r, True) for r in result.rows]
    subs = {g['keys'][0][1]: g for g in result.group_totals}
    out, current = [], object()
    for r in result.rows:
        key = r['keys'][0][1]
        if key != current:
            if out and current in subs:
                out.append(('sub', subs[current], False))
            current = key
            out.append(('row', r, True))
        else:
            out.append(('row', r, False))
    if out and current in subs:
        out.append(('sub', subs[current], False))
    return out


@reports_user
def source(request, dataset):
    ds = _dataset(request, dataset)
    if not ds.allowed(request.user):
        messages.error(request, 'مالكش صلاحية على التقرير ده.')
        return redirect('advanced_reports:index')
    sel, warnings = Selection.from_params(ds, request.GET, request.user)
    for w in warnings:
        messages.warning(request, w)
    title, saved = ds.label, None
    if request.GET.get('preset') in PRESETS:
        title = PRESETS[request.GET['preset']].title
    if request.GET.get('saved', '').isdigit():
        saved = SavedReport.visible_to(request.user).filter(pk=int(request.GET['saved'])).first()
        title = saved.name if saved else title
    try:
        if request.GET.get('export') == 'excel':
            exported = run(sel, request, limit=EXPORT_MAX_ROWS)
            if sel.view == 'fixed' and sel.is_pivot:
                return _excel_fixed(request, exported, top_title(exported) or title)
            return _excel(request, exported, top_title(exported) or title, title if exported.selection.top else '')
        result = run(sel, request)
    except ReportTooHeavy:
        messages.error(request, TOO_HEAVY)
        result = None

    has_fixed = any(d.fixed for d in ds.dimensions.values())
    ctx = {'title': title, 'ds': ds, 'sel': sel, 'result': result, 'saved_report': saved,
           'periods': periods.periods_for(ds), 'compares': periods.compares_for(ds),
           'views': [(k, lbl) for k, lbl in VIEWS if (len(sel.dims) == 2 or k not in TWO_DIM_VIEWS)
                     and (k != 'fixed' or has_fixed)],
           'has_fixed': has_fixed,
           'dimensions': [(k, d.label) for k, d in ds.dimensions.items()],
           'measures': [(k, (ds.measures.get(k) or ds.ratios.get(k)).label, k in sel.measures)
                        for k in ds.visible(request.user, [*ds.measures, *ds.ratios])],
           'source_options': [(k, o.label, k in sel.options) for k, o in ds.options.items()],
           'can_share': request.user.has_perm(SHARE_PERMISSION),
           'query': sel.query(), 'export_url': screen_url(sel, export='excel'),
           'dims_state': {'dims': sel.dims, 'attrs': sel.attrs, 'max': MAX_DIMS, 'two_dim_views': TWO_DIM_VIEWS,
                          'options': [[k, d.label] for k, d in ds.dimensions.items()],
                          'attributes': {k: [[a, d.attributes[a].label]
                                             for a in ds.visible_attributes(request.user, k, list(d.attributes))]
                                         for k, d in ds.dimensions.items() if d.attributes}}}
    boxes, hidden, chips = _filter_boxes(request, ds, sel, result.filters if result else {})
    ctx.update(filter_boxes=boxes, hidden=hidden, chips=chips)
    shown = ds.visible(request.user, sel.measures)
    sort, desc = (result.sort, result.descending) if result else effective_order(sel, shown)
    first = sort or (shown[0] if shown else '')
    ctx['order_hint'] = order_hint((ds.measures.get(first) or ds.ratios.get(first)).label,
                                   desc if sort else True) if first else ''
    ctx['heading'] = (top_title(result) if result else '') or title
    if result is None:
        return render(request, 'advanced_reports/report.html', ctx)

    cols = result.columns
    measure = next((c for c in cols if c.key == sel.pivot_measure), cols[0] if cols else None)

    table_cols = _table_columns(result)
    slot = _label_slot(table_cols)
    first_dim = result.dims[0] if result.dims else ''

    def number(col, values, compare):
        c = col['column']
        return {'num': True, 'text': fmt(values.get(c.key), c.format), 'cmp': _cmp(compare.get(c.key), c.format,
                                                                                   c.better)}

    def summary(name, values, compare):
        """A subtotal / the total: its name in the first non-figure column, each figure under its own."""
        return [number(col, values, compare) if col['kind'] == 'num'
                else {'text': name if i == slot else '', 'label': True} for i, col in enumerate(table_cols)]

    def row_view(r, first):
        keys = {k: (v, label) for k, v, label in r['keys']}
        drill = ''
        if result.next_dim and first:
            dim = ds.dimensions[sel.d1]
            down = sel.replace(d1=result.next_dim, d2='', d3='', d4='', attrs={}, columns=[],
                               drill=sel.drill[1:] if sel.drill else [], top=0, view='table',
                               pivot_measure='', sort=sel.sort,
                               filters={**sel.filters, sel.d1: [dim.url_value(r['keys'][0][1])]})
            drill = screen_url(down)
        out = []
        for col in table_cols:
            if col['kind'] == 'num':
                out.append(number(col, r['values'], r['compare']))
                continue
            blank = col['dim'] == first_dim and not first            # the group's name: its first row only
            dim = ds.dimensions[col['dim']]
            value, label = keys[col['dim']]
            if col['kind'] == 'dim':
                out.append({'label': True, 'text': '' if blank else label,
                            'link': dim.link(value) if dim.link and not blank else '',
                            'drill': drill if col['dim'] == first_dim else ''})
            else:
                v = r.get('attrs', {}).get(col['dim'], [])[col['index']]
                out.append({'label': True, 'text': '' if blank else _attr_text(dim.attributes[col['attr']], v)})
        return {'cells': out}

    def line_view(item):
        kind, r, first = item
        if kind == 'sub':
            return {'subtotal': True, 'cells': summary(f'إجمالي {r["keys"][0][2]}', r['values'], r['compare'])}
        return row_view(r, first)

    page = Paginator(_display_rows(result), PAGE_SIZE).get_page(request.GET.get('page'))
    lines = []
    for i, item in enumerate(page.object_list):
        if i == 0 and item[0] == 'row':
            item = ('row', item[1], True)                 # a page starts with its group's name
        lines.append(line_view(item))
    ctx.update({
        'columns': cols, 'dim_labels': [ds.dimensions[k].label for k in result.dims], 'table_cols': table_cols,
        'rows': lines, 'page_obj': page,
        'totals': summary('الإجمالي (كل النتيجة)', result.totals, result.compare_totals),
        'column_panel': [{'key': c['key'], 'label': c['label'] + (f' ({ds.dimensions[c["dim"]].label})'
                                                                  if c['kind'] == 'attr' else '')}
                         for c in table_cols],
        'pivot': _pivot(result, measure) if sel.is_pivot and measure and sel.view != 'fixed' else None,
        'fixed': _fixed(result, measure) if sel.is_pivot and measure and sel.view == 'fixed' else None,
        'chart': _chart(result, measure, sel.view),
        'next_label': ds.dimensions[result.next_dim].label if result.next_dim else '',
        'pivot_measure': measure,
    })
    return render(request, 'advanced_reports/report.html', ctx)


@reports_user
def options(request, dataset, dim):
    """A big table's options for a filter's search box (at most OPTIONS_LIMIT)."""
    ds = _dataset(request, dataset)
    d = ds.dimensions.get(dim)
    if not ds.allowed(request.user) or d is None:
        raise Http404
    return JsonResponse({'results': [{'v': d.url_value(v), 'l': lbl}
                                     for v, lbl in d.options(request, q=request.GET.get('q', '').strip())]})


# --- saved reports ------------------------------------------------------------------------------------------------

@reports_user
@require_POST
def save(request):
    from .composite_views import clean_query, composite_of, composite_url
    key = request.POST.get('dataset', '')
    composite = composite_of(key)                             # a composite report keeps its choices' URL
    ds = composite or _dataset(request, key)
    if not ds.allowed(request.user):
        raise Http404
    name = request.POST.get('name', '').strip()[:150]
    if composite is not None:
        query = clean_query(composite, request, request.POST.get('query', ''))
        back, choices = composite_url(composite, query), {'query': query}
    else:
        params = MultiValueDict(parse_qs(request.POST.get('query', ''), keep_blank_values=True))
        sel, _ = Selection.from_params(ds, params, request.user)
        back = reverse('advanced_reports:source', args=[ds.key]) + '?' + request.POST.get('query', '')
        choices = sel.to_dict()
    if not name:
        messages.error(request, 'اكتب اسم للتقرير.')
        return redirect(back)
    shared = request.POST.get('shared') == '1'
    if shared and not request.user.has_perm(SHARE_PERMISSION):
        messages.warning(request, 'مالكش صلاحية تشارك تقرير للشركة — اتحفظ ليك لوحدك.')
        shared = False
    report = SavedReport.objects.create(name=name, dataset=key, selection=choices, owner=request.user, shared=shared)
    messages.success(request, f'اتحفظ «{report.name}» في تقاريري.')
    if composite is not None:
        return redirect(composite_url(composite, query, saved=report.pk))
    return redirect(screen_url(sel, saved=report.pk))


@reports_user
@require_POST
def saved_update(request, pk):
    """The owner's «حفظ التعديلات» (the current choices written on the same report, its name too) or a rename."""
    from .composite_views import clean_query, composite_of
    report = get_object_or_404(SavedReport, pk=pk, owner=request.user)
    composite = composite_of(report.dataset)
    ds = composite or DATASETS.get(report.dataset)
    if ds is None or not ds.allowed(request.user):
        raise Http404
    name = request.POST.get('name', '').strip()[:150] or report.name
    fields = ['name', 'updated_at']
    report.name = name
    if request.POST.get('action') != 'rename':
        if composite is not None:
            report.selection = {'query': clean_query(composite, request, request.POST.get('query', ''))}
        else:
            params = MultiValueDict(parse_qs(request.POST.get('query', ''), keep_blank_values=True))
            sel, _ = Selection.from_params(ds, params, request.user)
            report.selection = sel.to_dict()
        fields.append('selection')
        if request.user.has_perm(SHARE_PERMISSION):
            report.shared = request.POST.get('shared') == '1'
            fields.append('shared')
        messages.success(request, f'اتحفظت التعديلات على «{report.name}».')
    else:
        messages.success(request, f'اتغيّر الاسم لـ «{report.name}».')
    report.save(update_fields=fields)
    return redirect('advanced_reports:saved', pk=report.pk)


@reports_user
def saved(request, pk):
    report = get_object_or_404(SavedReport.visible_to(request.user), pk=pk)
    if report.dataset == 'statements':                       # «القوائم المالية»: its own screen
        from .statements_views import PERMISSION, saved_url
        if not request.user.has_perm(PERMISSION):
            messages.error(request, 'مالكش صلاحية على التقرير ده.')
            return redirect('advanced_reports:index')
        return redirect(saved_url(report))
    from .composite_views import composite_of, composite_url
    composite = composite_of(report.dataset)
    ds = composite or DATASETS.get(report.dataset)
    if ds is None or not ds.allowed(request.user):
        messages.error(request, 'مالكش صلاحية على التقرير ده.')
        return redirect('advanced_reports:index')
    if composite is not None:
        return redirect(composite_url(composite, (report.selection or {}).get('query', ''), saved=report.pk))
    return redirect(screen_url(Selection.from_json(report.selection), saved=report.pk))


@reports_user
@require_POST
def saved_delete(request, pk):
    report = get_object_or_404(SavedReport, pk=pk)
    if report.owner_id != request.user.pk and not _is_admin(request.user):
        raise Http404
    report.delete()
    messages.success(request, 'اتمسح التقرير المحفوظ.')
    return redirect('advanced_reports:index')


# --- Excel --------------------------------------------------------------------------------------------------------

def _excel_fixed(request, result, title):
    """«محوري بأعمدة ثابتة» in Excel: the same columns in the same order as the screen, every row."""
    from apps.tenant.core.excel import build_workbook, excel_response
    cols = result.columns
    measure = next((c for c in cols if c.key == result.selection.pivot_measure), cols[0] if cols else None)
    fixed = _fixed(result, measure)
    formats = {'money': 'money', 'qty': 'qty', 'pct': 'pct', 'count': 'int'}

    def number(v):
        return float(v) if v is not None else None

    def attr_value(attribute, v):
        if v is not None and not attribute.choices and attribute.format in ('money', 'qty', 'count'):
            return number(v)
        text = attribute.text(v)
        return None if text == '—' else text

    head = [(fixed['dim_label'], None)]
    head += [(a.label, None, formats.get(a.format, 'text') if not a.choices else 'text') for a in fixed['attributes']]
    head += [(h, None, formats.get(measure.format, 'money')) for h in fixed['heads']]
    head += [(c.label, None, formats.get(c.format, 'money')) for c in fixed['side']]
    lines = []
    for line in fixed['lines']:
        lines.append([line['label'], *[attr_value(a, v) for a, v in zip(fixed['attributes'], line['raw_attrs'])],
                      *[number(c['value']) for c in line['cells']], *[number(c['value']) for c in line['side']]])
    totals = (['الإجمالي'] + [''] * len(fixed['attributes']) + [number(c['value']) for c in fixed['col_totals']]
              + [number(c['value']) for c in fixed['side_totals']])
    wb = build_workbook(title, head, lines, period=f'الرصيد في {result.date_to} — أعمدة سنة {fixed["year"]}',
                        totals=totals, sheet_name='تقرير', request=request)
    return excel_response(wb, f'{result.dataset.key}.xlsx')


def _excel(request, result, title, report_name=''):
    """The same result as the screen (the same visible columns — no cost for whom may not see it), every row up to
    EXPORT_MAX_ROWS."""
    from apps.tenant.core.excel import Row, build_workbook, excel_response
    ds = result.dataset
    compare = result.compare_mode != 'none'
    table_cols = _table_columns(result)
    slot = _label_slot(table_cols)
    formats = {'money': 'money', 'qty': 'qty', 'pct': 'pct', 'count': 'int'}
    head = []
    for col in table_cols:
        if col['kind'] == 'num':
            fmt = formats.get(col['column'].format, 'qty')
            head.append((col['label'], None, fmt))
            if compare:
                head += [(f'{col["label"]} — الفترة السابقة', None, fmt), (f'{col["label"]} — التغيير %', None, 'pct')]
        elif col['kind'] == 'attr':
            attribute = ds.dimensions[col['dim']].attributes[col['attr']]
            head.append((col['label'], None, formats.get(attribute.format, 'text') if not attribute.choices else 'text'))
        else:
            head.append((col['label'], None))
    lines = []

    def number(v):
        return float(v) if v is not None else None

    def change(cmp):
        """The change %: a number; «جديد» when the earlier period was zero; empty when both are."""
        prev, diff = cmp.get('prev') or Decimal('0'), cmp.get('diff') or Decimal('0')
        if prev == 0:
            return 'جديد' if diff else None
        return round(float(diff * 100 / abs(prev)), 1)

    def figure(col, values, compare_cells):
        c = col['column']
        out = [number(values.get(c.key))]
        if compare:
            cmp = compare_cells.get(c.key) or {}
            out += [number(cmp.get('prev')), change(cmp)]
        return out

    def attr_value(attribute, v):
        if v is not None and not attribute.choices and attribute.format in ('money', 'qty', 'count'):
            return number(v)
        text = attribute.text(v)
        return None if text == '—' else text

    def summary(name, values, compare_cells):
        line = []
        for i, col in enumerate(table_cols):
            line += figure(col, values, compare_cells) if col['kind'] == 'num' else [name if i == slot else '']
        return line

    for kind, r, first in _display_rows(result):
        if kind == 'sub':
            lines.append(Row(summary(f'إجمالي {r["keys"][0][2]}', r['values'], r['compare']), bold=True))
            continue
        keys = {k: label for k, _, label in r['keys']}
        line = []
        for col in table_cols:
            if col['kind'] == 'num':
                line += figure(col, r['values'], r['compare'])
            elif col['kind'] == 'dim':
                line.append(keys[col['dim']])
            else:
                attribute = ds.dimensions[col['dim']].attributes[col['attr']]
                line.append(attr_value(attribute, r.get('attrs', {}).get(col['dim'], [])[col['index']]))
        lines.append(line)
    wb = build_workbook(title, head, lines, period=f'{result.date_from} → {result.date_to}',
                        notes=[report_name] if report_name else (),
                        totals=summary('الإجمالي', result.totals, result.compare_totals), sheet_name='تقرير',
                        request=request)
    return excel_response(wb, f'{ds.key}.xlsx')
