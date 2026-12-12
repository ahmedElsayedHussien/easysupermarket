"""run(selection, request): filter ← values(dimensions) ← annotate(measures) ← ratios ← sort ← top.
The totals are aggregated by the database over the WHOLE result (never a page); a pivot's row / column subtotals
are their own grouped queries (a distinct count never sums); a comparison runs the same queries on the other
period. A fixed number of queries whatever the number of rows, every one under the reports' statement timeout."""
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal

from django.conf import settings
from django.db import OperationalError, connection, transaction
from django.db.models import F, Q

from . import periods
from .datasets import safe_div
from .registry import dataset_of

HUNDRED = Decimal('100')
SCREEN_MAX_ROWS = 5000
TOO_HEAVY = 'التقرير تقيل — ضيّق الفترة أو قلّل الاختيارات.'


class ReportTooHeavy(Exception):
    pass


@dataclass
class Column:
    key: str
    label: str
    format: str
    is_ratio: bool = False
    better: str = 'neutral'               # up / down / neutral: the colour of a change (Measure.better)
    hint: str = ''                        # a ratio not meaningful for the chosen dimensions: what to choose


@dataclass
class Result:
    selection: object
    dataset: object
    dims: list                            # [d1] or [d1, d2]
    columns: list                         # Column of every visible measure / ratio
    rows: list                            # [{'keys': [(dim key, value, label)], 'values': {k: v}, 'compare': {}}]
    totals: dict
    date_from: object
    date_to: object
    compare_mode: str = 'none'
    compare_from: object = None
    compare_to: object = None
    compare_totals: dict = field(default_factory=dict)
    next_dim: str = ''                    # the dimension a row leads down to ('' = none)
    filters: dict = field(default_factory=dict)        # {dim key: [parsed values]} applied
    truncated: bool = False               # more rows than the limit: only the first are here
    row_totals: list = field(default_factory=list)     # a pivot: the rows grouped by d1 alone
    col_totals: list = field(default_factory=list)     # a pivot: the rows grouped by d2 alone
    group_totals: list = field(default_factory=list)   # more than one dimension: the rows grouped by the first
                                                       # alone (the subtotals — the database's, so a distinct
                                                       # count is right), in the order of the groups
    attrs: dict = field(default_factory=dict)          # {dimension key: [attribute keys]} shown
    sort: str = ''                        # the order the rows really have ('' = by the dimension)
    descending: bool = True


@contextmanager
def statement_timeout():
    """Every report query under ADVANCED_REPORTS_STATEMENT_TIMEOUT seconds (PostgreSQL); a cancelled one is
    ReportTooHeavy, shown as a message."""
    if connection.vendor != 'postgresql':
        yield
        return
    ms = int(float(getattr(settings, 'ADVANCED_REPORTS_STATEMENT_TIMEOUT', 15)) * 1000)
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(f'SET LOCAL statement_timeout = {ms}')
            yield
    except OperationalError as exc:
        cause = exc.__cause__
        if getattr(cause, 'pgcode', None) == '57014' or 'statement timeout' in str(exc):
            raise ReportTooHeavy(TOO_HEAVY) from exc
        raise


def _parsed_filters(ds, selection):
    out = {}
    for key, raw in selection.filters.items():
        dim = ds.dimensions.get(key)
        if dim is None:
            continue
        values = [v for v in (dim.parse(r) for r in raw) if v is not None]
        if values:
            out[key] = values
    return out


def _apply_filters(qs, ds, filters):
    for key, values in filters.items():
        dim = ds.dimensions[key]
        if dim.drill_filter:
            lookup = dim.drill_filter
        else:
            lookup = f'_f_{key}'
            qs = qs.annotate(**{lookup: dim.group_expr()})
        real = [v for v in values if v != '__none__']
        cond = Q(**{f'{lookup}__in': real}) if real else Q(pk__in=[])
        if '__none__' in values:
            cond |= Q(**{f'{lookup}__isnull': True})
        qs = qs.filter(cond)
    return qs


def _search(qs, ds, text):
    text = (text or '').strip()
    if not text or not ds.search_fields:
        return qs
    q = Q()
    for f in ds.search_fields:
        q |= Q(**{f'{f}__icontains': text})
    return qs.filter(q)


def _ratios(ds, keys, values, dims=()):
    """The ratios of one row grouped by ``dims`` (() = a total over everything)."""
    for k in keys:
        if k in ds.ratios:
            ratio = ds.ratios[k]
            values[k] = ratio.fn(values) if ratio.applies(dims) else None
    return values


def _split(measures, needed):
    """(the plain aggregates, the two-level non-zero counts) of the needed measure keys."""
    return ([k for k in needed if not measures[k].nonzero_of], [k for k in needed if measures[k].nonzero_of])


def _nonzero_counts(qs, measures, keys, group):
    """{measure key: {group key tuple: count}} — ONE grouped query per such measure."""
    out = {}
    for k in keys:
        m = measures[k]
        counts = {}
        rows = (qs.values(*group, m.nonzero_of).annotate(_v=measures[m.nonzero_by].expr())
                .filter(~Q(_v=0)).order_by())
        for r in rows:
            key = tuple(r[g] for g in group)
            counts[key] = counts.get(key, 0) + 1
        out[k] = counts
    return out


def _query(ds, qs, dims, needed, ratio_keys, sort='', desc=True, top=0, limit=SCREEN_MAX_ROWS, measures=None,
           attrs=None):
    """The grouped rows, at most ``limit`` + 1 (the extra one tells the result was cut). ``attrs``: {dimension:
    [attribute keys]} read with the group (one value per dimension value: the rows stay the same)."""
    if isinstance(qs, list):
        return _py_query(ds, qs, dims, needed, ratio_keys, sort, desc, top, limit, measures, attrs)
    measures = measures or ds.measures
    plain, nonzero = _split(measures, needed)
    attrs = attrs or {}
    annots, order = {}, []
    for k in dims:
        d = ds.dimensions[k]
        annots[f'g_{k}'] = d.group_expr()
        if d.display_expr() is not None:
            annots[f'l_{k}'] = d.display_expr()
        for a in attrs.get(k, []):
            annots[f'a_{k}__{a}'] = d.attributes[a].expr()
        for i, path in enumerate(d.order):
            annots[f'o_{k}_{i}'] = F(path)
        order += [f'o_{k}_{i}' for i in range(len(d.order))] + [f'g_{k}']
    annotated = qs.annotate(**annots)
    grouped = annotated.values(*annots).annotate(**{f'm_{k}': measures[k].expr() for k in plain})
    counts = _nonzero_counts(annotated, measures, nonzero, [f'g_{k}' for k in dims]) if nonzero else {}
    db_sorted = sort in plain
    if db_sorted:
        grouped = grouped.order_by(('-' if desc else '') + f'm_{sort}', *order)
    else:
        grouped = grouped.order_by(*order)
    cut = min(top, limit + 1) if top and (db_sorted or not sort) else limit + 1
    rows = []
    for r in grouped[:cut]:
        values = {k: r[f'm_{k}'] if r[f'm_{k}'] is not None else Decimal('0') for k in plain}
        for k in nonzero:
            values[k] = counts[k].get(tuple(r[f'g_{d}'] for d in dims), 0)
        _ratios(ds, ratio_keys, values, dims)
        keys = [(k, r[f'g_{k}'], ds.dimensions[k].label_of(r[f'g_{k}'], r.get(f'l_{k}'))) for k in dims]
        rows.append({'keys': keys, 'values': values, 'compare': {},
                     'attrs': {k: [r[f'a_{k}__{a}'] for a in attrs.get(k, [])] for k in dims if attrs.get(k)}})
    if sort and (sort in ratio_keys or sort in nonzero):              # a ratio is known only after aggregation: sorted here
        none_last = Decimal('-1e30') if desc else Decimal('1e30')
        rows.sort(key=lambda x: x['values'].get(sort) if x['values'].get(sort) is not None else none_last,
                  reverse=desc)
        if top:
            rows = rows[:top]
    return rows


def _py_order(row, dim):
    value = row.get('o', {}).get(dim, row['g'].get(dim))
    return (value is None, value if value is not None else 0)


def _py_query(ds, rows, dims, needed, ratio_keys, sort='', desc=True, top=0, limit=SCREEN_MAX_ROWS, measures=None,
              attrs=None):
    """_query of a Python-row source: the rows grouped by the dimensions' values, each measure summed ('sum') or
    its distinct values counted ('distinct'), over every row (never a page)."""
    measures = measures or ds.measures
    attrs = attrs or {}
    groups = {}
    for r in rows:
        key = tuple(r['g'].get(d) for d in dims)
        g = groups.get(key)
        if g is None:
            g = groups[key] = {'first': r, 'sum': {k: Decimal('0') for k in needed}, 'seen': {k: set() for k in needed}}
        for k in needed:
            v = r['m'].get(k)
            if v is None:
                continue
            if measures[k].py == 'distinct':
                g['seen'][k].add(v)
            else:
                g['sum'][k] += v
    out = []
    for key, g in groups.items():
        first = g['first']
        values = {k: len(g['seen'][k]) if measures[k].py == 'distinct' else g['sum'][k] for k in needed}
        _ratios(ds, ratio_keys, values, dims)
        out.append({'keys': [(d, first['g'].get(d), ds.dimensions[d].label_of(first['g'].get(d),
                                                                               first.get('l', {}).get(d)))
                             for d in dims],
                    'values': values, 'compare': {},
                    'attrs': {d: [first.get('a', {}).get(d, {}).get(a) for a in attrs.get(d, [])]
                              for d in dims if attrs.get(d)},
                    '_order': tuple(_py_order(first, d) for d in dims)})
    out.sort(key=lambda x: x['_order'])
    if sort:
        none_last = Decimal('-1e30') if desc else Decimal('1e30')
        out.sort(key=lambda x: x['values'].get(sort) if x['values'].get(sort) is not None else none_last,
                 reverse=desc)
    for r in out:
        del r['_order']
    if top:
        out = out[:top]
    return out[:limit + 1]


def _py_scope(rows, filters, hidden, text):
    """A Python-row source's rows within the filters, the source's options and the search."""
    for key, values in filters.items():
        real = {v for v in values if v != '__none__'}
        empty = '__none__' in values
        rows = [r for r in rows if r['g'].get(key) in real or (empty and r['g'].get(key) is None)]
    for hides in hidden:
        rows = [r for r in rows if not hides(r)]
    text = (text or '').strip().lower()
    if text:
        rows = [r for r in rows if text in (r.get('s') or '').lower()]
    return rows


def _totals(ds, qs, needed, ratio_keys, measures=None):
    if isinstance(qs, list):
        rows = _py_query(ds, qs, [], needed, ratio_keys, measures=measures)
        return rows[0]['values'] if rows else _ratios(ds, ratio_keys, {k: Decimal('0') for k in needed})
    measures = measures or ds.measures
    plain, nonzero = _split(measures, needed)
    agg = qs.aggregate(**{f'm_{k}': measures[k].expr() for k in plain}) if plain else {}
    values = {k: agg[f'm_{k}'] if agg[f'm_{k}'] is not None else Decimal('0') for k in plain}
    for k, counts in _nonzero_counts(qs, measures, nonzero, []).items():
        values[k] = counts.get((), 0)
    return _ratios(ds, ratio_keys, values)


def _query_parts(ds, parts, dims, needed, ratio_keys, sort='', desc=True, top=0, limit=SCREEN_MAX_ROWS,
                 attrs=None):
    """_query over a source's parts: one part — the database sorts and cuts; more — each part grouped, the rows of
    the same keys summed, then sorted and cut here."""
    if len(parts) == 1:
        qs, measures = parts[0]
        return _query(ds, qs, dims, needed, ratio_keys, sort, desc, top, limit, measures, attrs)
    merged = {}
    for qs, measures in parts:
        for r in _query(ds, qs, dims, needed, ratio_keys, limit=limit, measures=measures, attrs=attrs):
            key = tuple(v for _, v, _ in r['keys'])
            if key not in merged:
                merged[key] = r
            else:
                values = merged[key]['values']
                for k in needed:
                    values[k] = (values.get(k) or Decimal('0')) + (r['values'].get(k) or Decimal('0'))
    rows = list(merged.values())
    for r in rows:
        _ratios(ds, ratio_keys, r['values'], dims)
    if sort:
        none_last = Decimal('-1e30') if desc else Decimal('1e30')
        rows.sort(key=lambda x: x['values'].get(sort) if x['values'].get(sort) is not None else none_last,
                  reverse=desc)
    else:
        rows.sort(key=lambda x: tuple((v is None, str(v) if v is not None else '') for _, v, _ in x['keys']))
    if top:
        rows = rows[:top]
    return rows[:limit + 1]


def _totals_parts(ds, parts, needed, ratio_keys):
    if len(parts) == 1:
        return _totals(ds, parts[0][0], needed, ratio_keys, parts[0][1])
    values = {}
    for qs, measures in parts:
        for k, v in _totals(ds, qs, needed, [], measures).items():
            values[k] = (values.get(k) or Decimal('0')) + (v or Decimal('0'))
    return _ratios(ds, ratio_keys, values)


def _compare_cell(cur, prev):
    if cur is None and prev is None:
        return None
    cur, prev = cur or Decimal('0'), prev or Decimal('0')
    return {'prev': prev, 'diff': cur - prev, 'pct': safe_div(cur - prev, abs(prev), HUNDRED)}


def _group_rows(result):
    """The rows in the order of their first dimension's groups (the groups ordered like the rows were: by the
    sort, else by the dimension), each group's own order kept — so a subtotal can follow each group."""
    rank = {r['keys'][0][1]: i for i, r in enumerate(result.group_totals)}
    result.rows.sort(key=lambda r: rank.get(r['keys'][0][1], len(rank)))


def effective_order(selection, shown):
    """(measure key, descending) the rows are ordered by: the chosen one; with a row count and none chosen,
    the first shown measure, highest first («أعلى N»)."""
    sort = selection.sort if selection.sort in shown else ''
    desc = selection.direction != 'asc'
    if selection.top and not sort and shown:
        return shown[0], True
    return sort, desc


def next_dim(ds, selection):
    """Where a row of a one-dimension view leads: the drill chain's next, else the source's document."""
    if selection.is_pivot:
        return ''
    if selection.drill:
        return selection.drill[0]
    return ds.drill_end if ds.drill_end and ds.drill_end not in selection.dims else ''


def run(selection, request, limit=SCREEN_MAX_ROWS):
    with statement_timeout():
        return _run(selection, request, limit)


def _run(selection, request, limit):
    ds = dataset_of(selection)
    user = request.user
    dims = selection.dims
    attrs = {d: ds.visible_attributes(user, d, keys) for d, keys in selection.attrs.items() if d in dims}
    attrs = {d: keys for d, keys in attrs.items() if keys}
    shown = ds.visible(user, selection.measures)
    ratio_keys = [k for k in shown if k in ds.ratios]
    needed = []
    for k in shown:
        for n in (ds.ratios[k].needs if k in ds.ratios else (k,)):
            if n not in needed:
                needed.append(n)
    columns = [Column(k, (ds.ratios.get(k) or ds.measures[k]).label, (ds.ratios.get(k) or ds.measures[k]).format,
                      k in ds.ratios, (ds.ratios.get(k) or ds.measures[k]).better,
                      ds.ratios[k].hint if k in ds.ratios and not ds.ratios[k].applies(dims) else '')
               for k in shown]

    date_from, date_to = periods.resolve_for(ds, selection.period, selection.date_from, selection.date_to)
    filters = _parsed_filters(ds, selection)
    sort, desc = effective_order(selection, shown)

    hidden = [opt.hides() for k, opt in ds.options.items() if k not in selection.options]

    def scoped(start, end):
        if ds.python_rows:
            return [(_py_scope(ds.rows(request, end, selection), filters, hidden, selection.q), ds.measures)]
        out = []
        for qs, measures in ds.sources(request, start, end):
            for q in hidden:
                qs = qs.exclude(q)
            out.append((_search(_apply_filters(qs, ds, filters), ds, selection.q), measures))
        return out

    parts = scoped(date_from, date_to)
    rows = _query_parts(ds, parts, dims, needed, ratio_keys, sort, desc, selection.top, limit, attrs)
    truncated = len(rows) > limit
    rows = rows[:limit]
    result = Result(selection, ds, dims, columns, rows, _totals_parts(ds, parts, needed, ratio_keys), date_from,
                    date_to, next_dim=next_dim(ds, selection), filters=filters, truncated=truncated, sort=sort,
                    descending=desc, attrs=attrs)
    if len(dims) > 1:
        # the first dimension alone — ONE grouped query, so a distinct count (invoices) is right, never a sum
        first = {dims[0]: attrs[dims[0]]} if dims[0] in attrs else None          # its extra columns (a pivot's rows)
        result.group_totals = _query_parts(ds, parts, [dims[0]], needed, ratio_keys, sort, desc, 0, limit,
                                           attrs=first)[:limit]
        if selection.is_pivot:
            result.row_totals = result.group_totals
            result.col_totals = _query_parts(ds, parts, [dims[1]], needed, ratio_keys, '', desc, 0, limit)[:limit]
        elif selection.subtotals and selection.view == 'table':
            _group_rows(result)

    other = periods.compare_for(ds, date_from, date_to, selection.compare)         if selection.compare in ('previous', 'last_year') else None
    if other:
        cparts = scoped(*other)
        prev_rows = {tuple(v for _, v, _ in r['keys']): r['values']
                     for r in _query_parts(ds, cparts, dims, needed, ratio_keys, limit=limit)}
        prev_totals = _totals_parts(ds, cparts, needed, ratio_keys)
        for r in rows:
            prev = prev_rows.get(tuple(v for _, v, _ in r['keys']), {})
            r['compare'] = {k: _compare_cell(r['values'].get(k), prev.get(k)) for k in shown}
        if result.group_totals:
            prev_groups = {tuple(v for _, v, _ in r['keys']): r['values']
                           for r in _query_parts(ds, cparts, [dims[0]], needed, ratio_keys, limit=limit)}
            for r in result.group_totals:
                prev = prev_groups.get(tuple(v for _, v, _ in r['keys']), {})
                r['compare'] = {k: _compare_cell(r['values'].get(k), prev.get(k)) for k in shown}
        result.compare_mode, (result.compare_from, result.compare_to) = selection.compare, other
        result.compare_totals = {k: _compare_cell(result.totals.get(k), prev_totals.get(k)) for k in shown}
    return result
