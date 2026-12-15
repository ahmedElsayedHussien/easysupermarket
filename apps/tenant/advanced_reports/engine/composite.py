"""Composite reports: one row per record (a product, a customer, a supplier), its columns figures of SEVERAL sources.

A figure of a source is never computed here: it is the source's own measure over the source's own queryset
(Dataset.sources → base_queryset: posted documents only, the user's branch, the permission), filtered like the report
screen filters it and correlated to the row (OuterRef) as a subquery. ``Figure.selection`` is the single-source report
of the same figure — the link under the number, and what the tests compare it with. The debts are the allocation
service's own annotations (accounting.allocation_services.debt_annotations), the balance the ledger's
(partners.balances.with_net_balance).

A page is ONE query whatever the number of rows, under the reports' statement timeout: the figures are read once per
record in an inner query (``_once``), and the computed columns, the filters, the sort, the count and the totals of
the whole result are over its columns."""
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable
from urllib.parse import urlencode

from django.core.exceptions import EmptyResultSet
from django.db.models import Count, DecimalField, Expression, F, OuterRef, Q, Subquery, Sum, Value, Window
from django.db.models.functions import Coalesce
from django.db.models.sql.datastructures import BaseTable
from django.utils import timezone

from . import periods
from .definition import Selection
from .query import _apply_filters, _parsed_filters, statement_timeout
from .registry import DATASETS

DEC = DecimalField(max_digits=24, decimal_places=8)
ZERO = Decimal('0')
COMPOSITES = {}


class _InnerQuery(BaseTable):
    """A queryset's SQL standing for its model's own table in the FROM clause."""

    def __init__(self, table, sql, params):
        super().__init__(table, table)
        self.sql, self.params = sql, params

    def as_sql(self, compiler, connection):
        return f'({self.sql}) {compiler.quote_name_unless_alias(self.table_alias)}', list(self.params)


class _InnerColumn(Expression):
    """A column the inner query computed."""

    def __init__(self, table, name, output_field):
        super().__init__(output_field=output_field)
        self.table, self.name = table, name

    def as_sql(self, compiler, connection):
        return f'{connection.ops.quote_name(self.table)}.{connection.ops.quote_name(self.name)}', []


def _once(qs):
    """The same records with their annotations as plain columns: a subquery is run once per record however many
    columns, filters and totals read it. OFFSET 0 keeps PostgreSQL from folding the inner query back into the outer
    one (it would run each subquery again at every use). EmptyResultSet: no record can match."""
    table = qs.model._meta.db_table
    sql, params = qs.order_by().query.sql_with_params()
    outer = qs.model._default_manager.all()
    outer.query.get_initial_alias()
    outer.query.alias_map[table] = _InnerQuery(table, f'{sql} OFFSET 0', params)
    return outer.annotate(**{name: _InnerColumn(table, name, annotation.output_field)
                             for name, annotation in qs.query.annotations.items()})


def register_composite(composite):
    COMPOSITES[composite.key] = composite
    return composite


@dataclass(frozen=True)
class Figure:
    """One measure of one source for the row. ``dim``: the source's dimension the row is a value of. ``now``: on
    today's date, not the period. ``date_field``: the period read on another date of the source than its own (a
    cheque's receipt instead of its due date) — such a figure has no single-source report (no link)."""
    dataset: str
    dim: str
    measure: str
    filters: dict = field(default_factory=dict)
    now: bool = False
    date_field: str = ''
    detail: str = ''                      # the dimension its single-source report opens by

    @property
    def source(self):
        return DATASETS[self.dataset]

    def visible(self, user):
        return self.source.allowed(user) and bool(self.source.visible(user, [self.measure]))

    def _filters(self, ctx):
        """The fixed filters, and the report's branch / warehouse where the source has that dimension."""
        out = {k: list(v) for k, v in self.filters.items()}
        for key in ('branch', 'warehouse'):
            if ctx.get(key) and key in self.source.dimensions:
                out[key] = [str(ctx[key])]
        return out

    def selection(self, ctx, pk):
        """The single-source report of this figure of the row ``pk`` (None: it has none)."""
        if self.date_field:
            return None
        sel = Selection(self.dataset, d1=self.detail or self.dim, measures=[self.measure],
                        filters={**self._filters(ctx), self.dim: [str(pk)]})
        if self.now:
            return sel.replace(period='today')
        return sel.replace(period='custom', date_from=ctx['date_from'].isoformat(),
                           date_to=ctx['date_to'].isoformat())

    def expression(self, ctx):
        ds = self.source
        start, end = (ctx['today'], ctx['today']) if self.now else (ctx['date_from'], ctx['date_to'])
        if self.date_field:
            parts = [(ds.base_queryset(ctx['request']).filter(**{f'{self.date_field}__gte': start,
                                                                 f'{self.date_field}__lte': end}), ds.measures)]
        else:
            parts = ds.sources(ctx['request'], start, end)
        filters = _parsed_filters(ds, Selection(self.dataset, filters=self._filters(ctx)))
        path = ds.dimensions[self.dim].group
        total = None
        for qs, measures in parts:
            for option in ds.options.values():                       # what the source leaves out by default (drafts…)
                qs = qs.exclude(option.hides())
            one = (_apply_filters(qs, ds, filters).filter(**{path: OuterRef('pk')}).order_by().values(path)
                   .annotate(_v=measures[self.measure].expr()).values('_v'))
            value = Coalesce(Subquery(one, output_field=DEC), Value(ZERO), output_field=DEC)
            total = value if total is None else total + value
        return total


@dataclass(frozen=True)
class Column:
    key: str
    label: str
    format: str = 'money'                 # money / qty / number (one decimal) / days (a date shown as its age) / text
    figures: tuple = ()                   # the sources' figures it is the sum of
    expr: Callable = None                 # ctx -> an expression over the row's fields and the columns before it
    needs: tuple = ()                     # the columns ``expr`` reads: hidden with any of them
    total: bool = True                    # a figure that adds up over the rows (a total under it)
    field: str = ''                       # a plain field / path of the row
    text: Callable = None                 # (row, ctx) -> the cell's text
    link: Callable = None                 # (row, ctx) -> a URL or a Selection (a figure of one source: by itself)
    sortable: bool = True
    branch_label: str = ''                # its name for a branch user, when it is his branch's figure only

    def label_of(self, ctx):
        return self.branch_label if self.branch_label and ctx['branch_user'] else self.label

    @property
    def is_number(self):
        return self.format in ('money', 'qty', 'number')


@dataclass(frozen=True)
class Filter:
    """A control of the form: select / flag / number; ``options(request)`` -> [(value, label)]."""
    key: str
    label: str
    kind: str = 'select'
    options: Callable = None
    default: str = ''
    needs: tuple = ()                     # the columns it filters by: not offered when one of them is hidden
    company_only: bool = False            # meaningless inside one branch


class Composite:
    key = title = description = row_label = ''
    permissions = ()                      # ALL of them open the report
    columns = ()
    filters = ()
    default_sort = ''
    default_direction = 'desc'
    search_fields = ()
    notes = ()
    branch_note = ''                      # under the table, when the figures are one branch's

    def allowed(self, user):
        return all(user.has_perm(p) for p in self.permissions)

    def visible_columns(self, user):
        """The columns the user may see: every source of a figure and its measure's own permission, then what is
        computed from them."""
        out, keys = [], set()
        for c in self.columns:
            if any(not f.visible(user) for f in c.figures) or any(n not in keys for n in c.needs):
                continue
            out.append(c)
            keys.add(c.key)
        return out

    def visible_filters(self, user, ctx):
        keys = {c.key for c in self.visible_columns(user)}
        return [f for f in self.filters if all(n in keys for n in f.needs)
                and not (f.company_only and ctx['branch_ids'] is not None)]

    # --- the choices ----------------------------------------------------------------------------------------------
    def context(self, request, params):
        """The choices from the URL, cleaned: anything unknown falls back to the default. A branch user's branch is
        his own whatever the URL says; an admin's is the header's, else the chosen one."""
        from apps.tenant.core.access import get_allowed_branch_ids, get_branch_scope, is_branch_unassigned
        period = params.get('period')
        if period not in dict(periods.PERIODS):
            period = 'this_month'
        date_from, date_to = periods.resolve(period, params.get('date_from'), params.get('date_to'))
        if date_to < date_from:
            date_from, date_to = date_to, date_from
        scope = get_branch_scope(request)
        unassigned = is_branch_unassigned(request)

        def number(raw, default=None):
            raw = str(raw or '').strip()
            return int(raw) if raw.isascii() and raw.isdigit() and len(raw) < 9 else default
        branch = scope.pk if scope else number(params.get('branch'))
        ctx = {'request': request, 'user': request.user, 'today': timezone.localdate(), 'period': period,
               'date_from': date_from, 'date_to': date_to, 'days': (date_to - date_from).days + 1, 'scope': scope,
               'unassigned': unassigned, 'branch': branch, 'q': (params.get('q') or '').strip()[:100],
               'branch_user': get_allowed_branch_ids(request) is not None,
               'branch_ids': [] if unassigned else [branch] if branch else None}
        shown = self.visible_filters(request.user, ctx)
        for f in self.filters:
            raw = params.get(f.key) if f in shown else None
            ctx[f.key] = str(raw) == '1' if f.kind == 'flag' else number(raw, number(f.default))
        sortable = {c.key for c in self.visible_columns(request.user) if c.sortable}
        if params.get('sort') in sortable:
            ctx['sort'], ctx['direction'] = params['sort'], 'asc' if params.get('dir') == 'asc' else 'desc'
        elif self.default_sort in sortable:
            ctx['sort'], ctx['direction'] = self.default_sort, self.default_direction
        else:
            ctx['sort'], ctx['direction'] = 'name', 'asc'
        return ctx

    def query(self, ctx, **changes):
        """The URL of the choices (what a saved report keeps)."""
        out = {'period': ctx['period']}
        if ctx['period'] == 'custom':
            out.update(date_from=ctx['date_from'].isoformat(), date_to=ctx['date_to'].isoformat())
        if ctx['branch'] and not ctx['scope']:
            out['branch'] = ctx['branch']
        for f in self.filters:
            if ctx[f.key] or ctx[f.key] == 0 and f.kind == 'number':
                out[f.key] = '1' if f.kind == 'flag' else ctx[f.key]
        out.update(q=ctx['q'], sort=ctx['sort'], dir=ctx['direction'])
        out.update(changes)
        return urlencode({k: v for k, v in out.items() if v not in ('', None)})

    # --- the rows -------------------------------------------------------------------------------------------------
    def rows(self, ctx):
        """The records (a queryset of the row's model), before any figure."""
        raise NotImplementedError

    def prepare(self, qs, ctx):
        """Annotations the columns' expressions read."""
        return qs

    def restrict(self, qs, ctx, keys):
        """The filters over the figures (``keys``: the columns the user sees)."""
        return qs

    def queryset(self, ctx, columns):
        qs = self.prepare(self.rows(ctx), ctx)
        if ctx['q']:
            cond = Q()
            for f in self.search_fields:
                cond |= Q(**{f'{f}__icontains': ctx['q']})
            qs = qs.filter(cond)
        for c in columns:
            if c.figures:
                value = c.figures[0].expression(ctx)
                for f in c.figures[1:]:
                    value = value + f.expression(ctx)
                qs = qs.annotate(**{f'c_{c.key}': value})
        qs = _once(qs)
        for c in columns:
            if c.expr is not None:
                qs = qs.annotate(**{f'c_{c.key}': c.expr(ctx)})
            elif c.field:
                qs = qs.annotate(**{f'c_{c.key}': F(c.field)})
        return self.restrict(qs, ctx, {c.key for c in columns})

    def ordered(self, qs, ctx):
        column = next(c for c in self.columns if c.key == ctx['sort'])
        ascending = (ctx['direction'] == 'asc') != (column.format == 'days')      # the oldest day = the most days
        order = F(f'c_{column.key}')
        return qs.order_by(order.asc(nulls_last=True) if ascending else order.desc(nulls_last=True), 'name', 'pk')


def run_composite(composite, ctx, page=1, page_size=50, limit=None):
    """{'columns', 'rows', 'totals', 'count', 'page', 'pages'} — ``limit``: the first rows up to it (Excel), no pages.
    The count and the totals are of the whole result (windows over it); a page past the end is the first one."""
    columns = composite.visible_columns(ctx['user'])
    summed = [c for c in columns if c.is_number and c.total]
    page = 1 if limit else max(page, 1)
    size = limit or page_size
    rows = []
    if not ctx['unassigned']:
        with statement_timeout():
            try:
                qs = composite.ordered(composite.queryset(ctx, columns), ctx).annotate(
                    w_count=Window(Count('pk')), **{f'w_{c.key}': Window(Sum(f'c_{c.key}')) for c in summed})
                rows = list(qs[(page - 1) * size:page * size])
                if not rows and page > 1:
                    page, rows = 1, list(qs[:size])
            except EmptyResultSet:                                   # a filter nothing can match
                rows = []
    first = rows[0] if rows else None
    count = first.w_count if first else 0
    return {'columns': columns, 'rows': rows, 'count': count, 'page': page,
            'pages': max((count + page_size - 1) // page_size, 1),
            'totals': {c.key: (getattr(first, f'w_{c.key}') if first else None) or ZERO for c in summed}}
