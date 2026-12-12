"""Dataset: a source of rows with its fixed rules (base_queryset — no report can step around them), and its
dimensions (what to group by), measures (aggregates, defined once) and ratios (computed AFTER aggregation from
other measures — never an average of ratios)."""
import datetime
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable

from django.apps import apps
from django.db.models import F, Q

OPTIONS_LIMIT = 30


@dataclass(frozen=True)
class Lookup:
    """Where a dimension's values come from for its multi-select filter: a model, the field shown, the fields
    searched. ``small``: every option is listed in the form; else they are searched (OPTIONS_LIMIT at a time)."""
    model: str                            # 'app_label.Model'
    label: str = 'name'
    search: tuple = ('name',)
    small: bool = False
    branch_field: str = ''                # limits a branch user's options to their branch
    extra: dict = field(default_factory=dict)          # a fixed filter (e.g. customers only)

    def queryset(self, request):
        qs = apps.get_model(self.model).objects.filter(**self.extra)
        if self.branch_field and request is not None:
            from apps.tenant.core.access import get_branch_scope, is_tenant_admin
            if not is_tenant_admin(request.user):
                branch = get_branch_scope(request)
                qs = qs.filter(**{self.branch_field: branch.pk}) if branch else qs.none()
        return qs

    def options(self, request, q='', ids=None):
        qs = self.queryset(request)
        if ids is not None:
            qs = qs.filter(pk__in=ids)
        elif q:
            cond = Q()
            for f in self.search:
                cond |= Q(**{f'{f}__icontains': q})
            qs = qs.filter(cond)
        qs = qs.order_by(self.label).values_list('pk', self.label)
        return list(qs if (self.small or ids is not None) else qs[:OPTIONS_LIMIT])


@dataclass(frozen=True)
class Attribute:
    """A fixed fact of a dimension's value shown beside it (an invoice's date, a product's barcode) — read with the
    dimension's group, so it never changes the grouping: it must have ONE value per dimension value (a forward
    field, or a Subquery for a reverse one)."""
    label: str
    field: object                         # a field path or an expression
    format: str = 'text'                  # text / date / money / qty / count
    choices: dict = field(default_factory=dict)        # raw value -> label (a payment type, a status)
    label_fn: Callable = None             # formats the value (e.g. a username)
    permission: str = ''                  # a sensitive figure: shown only with it, like a measure

    def expr(self):
        return F(self.field) if isinstance(self.field, str) else self.field

    def text(self, value):
        if value is None or value == '':
            return '—'
        if self.choices:
            return self.choices.get(value, str(value))
        if self.label_fn is not None:
            return self.label_fn(value)
        if isinstance(value, datetime.datetime):
            return value.date().isoformat()
        if isinstance(value, datetime.date):
            return value.isoformat()
        return value


@dataclass(frozen=True)
class Option:
    """An on/off choice of a source («اعرض قيود الإقفال»): while it is off, the rows ``hides()`` matches are left
    out (a Q, built when the report runs)."""
    label: str
    hides: Callable


@dataclass(frozen=True)
class Dimension:
    label: str
    group: object                         # a field path or an expression the rows are grouped by
    display: object = None                # a field path / expression shown for the group (None: the group itself)
    drill_filter: str = ''                # a plain lookup to filter one value by (else the group expression)
    kind: str = 'id'                      # id / int / date / text — how a filter value is read from the URL
    choices: dict = field(default_factory=dict)        # raw value -> label (payment type, weekday…)
    label_fn: Callable = None             # formats a display value (e.g. a username)
    empty_label: str = '—'
    link: Callable = None                 # value -> URL of the record (the last drill level)
    lookup: Lookup = None                 # the multi-select filter's options (None + no choices: no filter box)
    attributes: dict = field(default_factory=dict)     # {key: Attribute} — columns beside it, never a grouping
    order: tuple = ()                     # the paths its rows are ordered by (an invoice: its date) — else the group
    # its ``choices`` are the fixed columns of «محوري بأعمدة ثابتة» (every one shown, in order, even an empty one)
    fixed: bool = False

    @property
    def filter_ui(self):
        """'choices' (a fixed list), 'list' (every option of a small table), 'search' (a big table), ''."""
        if self.choices:
            return 'choices'
        if self.lookup is not None:
            return 'list' if self.lookup.small else 'search'
        return ''

    def options(self, request, q='', ids=None):
        if self.choices:
            return [(k, v) for k, v in self.choices.items() if ids is None or k in ids]
        if self.lookup is None:
            return []
        return [(pk, self.label_fn(lbl) if self.label_fn else lbl) for pk, lbl in self.lookup.options(request, q, ids)]

    def group_expr(self):
        return F(self.group) if isinstance(self.group, str) else self.group

    def display_expr(self):
        if self.display is None:
            return None
        return F(self.display) if isinstance(self.display, str) else self.display

    def parse(self, raw):
        """A filter value from the URL, or None when it does not read (never reaches a query)."""
        if raw in (None, ''):
            return None
        if raw == '__none__':
            return '__none__'
        try:
            if self.kind in ('id', 'int'):
                return int(raw)
            if self.kind == 'date':
                return datetime.date.fromisoformat(str(raw)[:10])
        except (TypeError, ValueError):
            return None
        return str(raw)

    def label_of(self, value, shown):
        if value is None:
            return self.empty_label
        if self.choices:
            return self.choices.get(value, str(value))
        shown = value if shown is None else shown
        if self.label_fn is not None:
            return self.label_fn(shown)
        if isinstance(shown, datetime.date):
            return shown.isoformat()
        return str(shown)

    def url_value(self, value):
        if value is None:
            return '__none__'
        if isinstance(value, datetime.datetime):
            return value.date().isoformat()
        if isinstance(value, datetime.date):
            return value.isoformat()
        return str(value)


@dataclass(frozen=True)
class Measure:
    label: str
    expr: Callable = None                 # () -> an aggregate expression
    format: str = 'money'                 # money / qty / pct / count
    permission: str = ''                  # '' = anyone who may open the dataset
    # a count of the distinct ``nonzero_of`` (e.g. the products) whose ``nonzero_by`` measure is not zero within
    # each row — two-level, so the engine reads it with its own grouped query (never a row at a time)
    nonzero_of: str = ''
    nonzero_by: str = ''
    better: str = 'neutral'               # a change for the better: 'up' (more is better) / 'down' / 'neutral'
    # a Python-row source (Dataset.python_rows): 'sum' adds the rows' value, 'distinct' counts their distinct values
    py: str = 'sum'


@dataclass(frozen=True)
class Ratio:
    label: str
    fn: Callable                          # (row of measure values) -> value, computed after aggregation
    needs: tuple                          # the measures it is computed from
    format: str = 'money'
    permission: str = ''
    better: str = 'neutral'
    # meaningful only when one of these dimensions groups the rows (a unit price mixes units otherwise):
    # without it the value is None («—») and ``hint`` tells what to choose
    needs_dims: tuple = ()
    hint: str = ''

    def applies(self, dims):
        return not self.needs_dims or bool(set(dims) & set(self.needs_dims))


def with_better(items, up=(), down=()):
    """The measures / ratios with the meaning of a change: green when it moves the good way, red the other —
    from what the number is, never from its sign. Anything not listed is neutral (grey)."""
    from dataclasses import replace
    return {k: replace(v, better='up' if k in up else 'down' if k in down else 'neutral') for k, v in items.items()}


def safe_div(a, b, scale=Decimal('1')):
    a, b = a or Decimal('0'), b or Decimal('0')
    return (Decimal(a) * scale / Decimal(b)) if b else None


class Dataset:
    key = ''
    label = ''
    section = ''                          # the section's page groups its sources under this (المبيعات …)
    date_mode = 'range'                   # 'range': a period / 'as_of': a picture on one date («الرصيد في»)
    default_period = 'this_month'
    default_dims = ()                     # the screen's «اعرض حسب» when nothing is chosen
    default_measures = ()
    drill_end = ''                        # the last level a row leads down to (the document)
    permission = ''                       # opening the dataset at all
    date_field = ''                       # the period filters this field
    search_fields = ()
    dimensions = {}
    measures = {}
    ratios = {}
    options = {}                          # {key: Option}
    # True: the rows come from Python (``rows``), not a queryset — read by the same report screen, grouped and
    # totalled by the engine over the whole result (a figure computed by one service, never a second rule)
    python_rows = False
    drill_attrs = ()                      # the attributes of ``drill_end`` shown when a cell leads down to it

    def rows(self, request, as_of, selection):
        """A Python-row source: [{'g': {dim: value}, 'l': {dim: label}, 'o': {dim: order key},
        'a': {dim: {attribute: value}}, 'm': {measure: value}, 's': search text}] on the date ``as_of``."""
        raise NotImplementedError

    def side_link(self, key, dim, value, selection):
        """A figure of a row of ``dim`` = ``value`` that leads somewhere else (a URL) — '' = nowhere."""
        return ''

    def allowed(self, user):
        return not self.permission or user.has_perm(self.permission)

    def base_queryset(self, request):
        """Every fixed rule of the source (posted documents only, the user's branch scope, the permission). Every
        report starts here."""
        raise NotImplementedError

    def source(self, request, date_from, date_to):
        """(queryset, measures) of a period — for an 'as_of' source, of the date ``date_to``. The measures are
        ``self.measures`` unless the source reads another table for some dates (same keys, labels, permissions)."""
        qs = self.base_queryset(request).filter(**{f'{self.date_field}__gte': date_from,
                                                   f'{self.date_field}__lte': date_to})
        return qs, self.measures

    def sources(self, request, date_from, date_to):
        """[(queryset, measures), …] summed into one report — one part (``source``) unless the figures live in
        more than one table (stock on hand: the batches AND the serial-numbered units). The parts share the
        dimension paths and the measure keys; a two-level count (products) is summed, so its groups must not
        overlap between the parts."""
        return [self.source(request, date_from, date_to)]

    def visible_attributes(self, user, dim, keys):
        """The attribute keys of ``keys`` the user may see beside ``dim``."""
        attributes = self.dimensions[dim].attributes
        return [k for k in keys if k in attributes
                and (not attributes[k].permission or user.has_perm(attributes[k].permission))]

    def visible(self, user, keys):
        """The measure / ratio keys of ``keys`` the user may see (a ratio needs its measures too)."""
        out = []
        for k in keys:
            m = self.measures.get(k) or self.ratios.get(k)
            if m is None or (m.permission and not user.has_perm(m.permission)):
                continue
            if k in self.ratios and any(self.measures[n].permission and not user.has_perm(self.measures[n].permission)
                                        for n in self.ratios[k].needs):
                continue
            out.append(k)
        return out
