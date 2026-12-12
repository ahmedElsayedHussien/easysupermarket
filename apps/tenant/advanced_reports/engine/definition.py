"""Selection: what a report screen shows — chosen ONLY from the source's own dimensions and measures (no formula,
no field the user types). It lives in the URL (any combination is a link that opens the same way), goes to JSON
for a saved report, and is read back with every unknown or forbidden choice dropped and reported, never an error.
Preset: a ready-made selection with a title — a card on the section's page."""
import json
from dataclasses import asdict, dataclass, field
from urllib.parse import urlencode

from . import periods

VIEWS = [('table', 'جدول'), ('pivot', 'محوري'), ('bar', 'رسم أعمدة'), ('line', 'رسم خطي'), ('pie', 'رسم دايرة'),
         ('heatmap', 'خريطة حرارية'), ('fixed', 'محوري بأعمدة ثابتة')]
TWO_DIM_VIEWS = ('pivot', 'heatmap', 'fixed')   # exactly two dimensions: the second is the columns
# «محوري بأعمدة ثابتة»: the first dimension's rows with their extra columns, the second dimension's fixed values
# (Dimension.fixed — e.g. «سنوات سابقة», the months of a year, «بعد السنة») as columns of one figure, then the
# other figures of each row; a total under every column
MAX_TOP = 5000
MAX_DIMS = 4


def column_known(ds, key):
    """A column key of the source: 'd:<dim>', 'a:<dim>.<attr>' or 'm:<measure or ratio>'."""
    kind, _, rest = str(key).partition(':')
    if kind == 'd':
        return rest in ds.dimensions
    if kind == 'a':
        dim, _, attr = rest.partition('.')
        return dim in ds.dimensions and attr in ds.dimensions[dim].attributes
    if kind == 'm':
        return rest in ds.measures or rest in ds.ratios
    return False


def column_order(selection, dims, attrs, measures):
    """The table's columns, in order: the user's («ترتيب الأعمدة») — what is no longer shown dropped, what is new
    at the end — else each dimension with its extra columns (as they were chosen), then the figures (as they were
    chosen). ``dims`` / ``attrs`` / ``measures``: what the result shows."""
    default = []
    for d in dims:
        default.append(f'd:{d}')
        default += [f'a:{d}.{a}' for a in attrs.get(d, [])]
    default += [f'm:{m}' for m in measures]
    shown = set(default)
    chosen = [k for k in selection.columns if k in shown]
    return chosen + [k for k in default if k not in chosen]


@dataclass
class Selection:
    dataset: str
    d1: str = ''
    d2: str = ''                          # more dimensions (in order): each a column of the table, grouped together;
    d3: str = ''                          # in a pivot (exactly two) the second is the columns
    d4: str = ''
    measures: list = field(default_factory=list)
    filters: dict = field(default_factory=dict)      # {dimension key: [raw values]}
    period: str = 'this_month'
    date_from: str = ''
    date_to: str = ''
    compare: str = 'none'
    sort: str = ''                        # a measure / ratio key ('' = the dimension's order)
    direction: str = 'desc'
    top: int = 0                          # the first N after sorting (0 = all)
    view: str = 'table'
    pivot_measure: str = ''               # the figure a pivot / heatmap / two-dimension chart shows
    drill: list = field(default_factory=list)        # the dimensions a row still leads down to, in order
    q: str = ''
    attrs: dict = field(default_factory=dict)        # {dimension key: [attribute keys]} shown beside it
    subtotals: bool = True                # more than one dimension: a subtotal under each group of the first
    options: list = field(default_factory=list)      # the source's on/off choices turned on (Dataset.options)
    # «ترتيب الأعمدة»: the table's columns in the user's order — 'd:<dim>', 'a:<dim>.<attr>', 'm:<measure>'; display
    # only (the grouping and the subtotals follow the dimensions' order). Empty: the default (column_order)
    columns: list = field(default_factory=list)
    year: int = 0                         # the year of a fixed-column view (0 = the year of the report's date)

    @property
    def dims(self):
        return [d for d in (self.d1, self.d2, self.d3, self.d4) if d]

    @property
    def is_pivot(self):
        return self.view in TWO_DIM_VIEWS and len(self.dims) == 2

    # --- the URL -------------------------------------------------------------------------------------------------
    def to_params(self):
        out = [(f'd{i}', d) for i, d in enumerate(self.dims, start=1)]
        for dim, keys in self.attrs.items():
            out += [(f'a_{dim}', k) for k in keys]
        if not self.subtotals:
            out.append(('sub', '0'))
        out += [('o', k) for k in self.options]
        out += [('col', k) for k in self.columns]
        out += [('m', m) for m in self.measures]
        for k, values in self.filters.items():
            out += [(f'f_{k}', v) for v in values]
        out.append(('period', self.period))
        if self.period == 'custom':
            out += [('date_from', self.date_from), ('date_to', self.date_to)]
        if self.compare != 'none':
            out.append(('compare', self.compare))
        if self.sort:
            out += [('sort', self.sort), ('dir', self.direction)]
        if self.top:
            out.append(('top', str(self.top)))
        if self.view != 'table':
            out.append(('view', self.view))
        if self.pivot_measure:
            out.append(('pm', self.pivot_measure))
        if self.drill:
            out.append(('drill', ','.join(self.drill)))
        if self.q:
            out.append(('q', self.q))
        if self.year:
            out.append(('year', str(self.year)))
        return out

    def query(self, **changes):
        sel = self.replace(**changes) if changes else self
        return urlencode(sel.to_params())

    def replace(self, **changes):
        data = asdict(self)
        data.update(changes)
        return Selection(**data)

    @classmethod
    def from_params(cls, ds, params, user, base=None):
        """(selection, warnings) from a QueryDict / MultiValueDict / dict of lists. ``base``: the defaults when the
        URL says nothing (a preset). Anything not of the source, or not the user's to see, is dropped with a
        warning."""
        warnings = []
        get_list = params.getlist if hasattr(params, 'getlist') else (
            lambda k: v if isinstance(v := params.get(k, []), list) else [v])

        def one(key, default=''):
            values = get_list(key)
            return values[-1] if values else default
        base = base or cls(ds.key, d1=ds.default_dims[0], measures=list(ds.default_measures),
                           period=ds.default_period)
        given = bool(one('d1') or get_list('m'))
        sel = base.replace() if not given else cls(ds.key, d1=ds.default_dims[0], period=ds.default_period)

        d1 = one('d1', sel.d1)
        if d1 not in ds.dimensions:
            warnings.append(f'«{d1}» مش من أبعاد المصدر — اتعرض حسب {ds.dimensions[sel.d1 or ds.default_dims[0]].label}.')
            d1 = sel.d1 if sel.d1 in ds.dimensions else ds.default_dims[0]
        sel.d1 = d1
        chosen = [d1]
        for n in range(2, MAX_DIMS + 1):
            d = one(f'd{n}', getattr(sel, f'd{n}') if not given else '')
            if d and d not in ds.dimensions:
                warnings.append(f'«{d}» مش من أبعاد المصدر — اتشال.')
            elif d and d not in chosen:
                chosen.append(d)
        sel.d2, sel.d3, sel.d4 = (chosen[1:] + ['', '', ''])[:3]

        attrs = {}
        for dim in sel.dims:
            dimension = ds.dimensions[dim]
            asked_attrs = get_list(f'a_{dim}') if given else sel.attrs.get(dim, [])
            good = [a for a in dict.fromkeys(asked_attrs) if a in dimension.attributes]
            if len(good) != len(set(asked_attrs)):
                warnings.append(f'أعمدة مش من {dimension.label} واتشالت.')
            good = ds.visible_attributes(user, dim, good)
            if good:
                attrs[dim] = good
        sel.attrs = attrs
        sel.subtotals = one('sub', '1' if sel.subtotals else '0') != '0'
        sel.options = [k for k in dict.fromkeys(get_list('o') if given else sel.options) if k in ds.options]
        sel.columns = [k for k in dict.fromkeys(get_list('col') if given else sel.columns) if column_known(ds, k)]

        asked = get_list('m') if given else sel.measures
        unknown = [m for m in asked if m not in ds.measures and m not in ds.ratios]
        if unknown:
            warnings.append(f'أرقام مش من المصدر واتشالت: {"، ".join(unknown)}.')
        sel.measures = ds.visible(user, [m for m in dict.fromkeys(asked) if m not in unknown])
        if not sel.measures:
            sel.measures = ds.visible(user, list(ds.default_measures))

        filters = {k: list(v) for k, v in (sel.filters if not given else {}).items()}
        for key in (params.keys() if hasattr(params, 'keys') else ()):
            if not key.startswith('f_'):
                continue
            dim_key = key[2:]
            dim = ds.dimensions.get(dim_key)
            if dim is None:
                warnings.append(f'فلتر «{dim_key}» مش من المصدر — اتجاهل.')
                continue
            values = [v for v in get_list(key) if v != '']
            good = [v for v in values if dim.parse(v) is not None]
            if len(good) != len(values):
                warnings.append(f'قيمة مش مفهومة في فلتر {dim.label} — اتجاهلت.')
            if good:
                filters[dim_key] = list(dict.fromkeys(good))
            else:
                filters.pop(dim_key, None)
        sel.filters = filters

        sel.period = one('period', sel.period)
        choices = dict(periods.periods_for(ds))
        if sel.period not in choices:
            warnings.append(f'فترة مش معروفة — اتعرض «{choices[ds.default_period]}».')
            sel.period = ds.default_period
        sel.date_from, sel.date_to = one('date_from', sel.date_from), one('date_to', sel.date_to)
        sel.compare = one('compare', sel.compare)
        if sel.compare not in dict(periods.compares_for(ds)):
            sel.compare = 'none'
        sel.sort = one('sort', sel.sort)
        if sel.sort and sel.sort not in sel.measures:
            if sel.sort not in ds.measures and sel.sort not in ds.ratios:
                warnings.append(f'الترتيب بـ «{sel.sort}» مش من المصدر — اتجاهل.')
            sel.sort = ''
        sel.direction = 'asc' if one('dir', sel.direction) == 'asc' else 'desc'
        try:
            sel.top = max(0, min(int(one('top', sel.top) or 0), MAX_TOP))
        except (TypeError, ValueError):
            sel.top = 0
        sel.view = one('view', sel.view)
        if sel.view not in dict(VIEWS) or (sel.view in TWO_DIM_VIEWS and len(sel.dims) != 2):
            sel.view = 'table'                     # a pivot / heatmap: exactly two dimensions, chosen in «العرض»
        if sel.view == 'fixed' and not ds.dimensions[sel.d2].fixed:
            warnings.append(f'«محوري بأعمدة ثابتة» محتاج بُعد تاني ليه أعمدة ثابتة — {ds.dimensions[sel.d2].label} '
                            f'مالوش، فاتعرض جدول.')
            sel.view = 'table'
        try:
            year = int(one('year', sel.year) or 0)
        except (TypeError, ValueError):
            year = 0
        sel.year = year if 1900 <= year <= 2200 else 0
        sel.pivot_measure = one('pm', sel.pivot_measure)
        if sel.pivot_measure not in sel.measures:
            sel.pivot_measure = ''
        drill = one('drill', ','.join(sel.drill))
        sel.drill = [d for d in drill.split(',') if d in ds.dimensions and d not in sel.dims]
        sel.q = one('q', sel.q).strip()
        return sel, warnings

    # --- JSON (a saved report) -----------------------------------------------------------------------------------
    def to_dict(self):
        return asdict(self)

    def to_json(self):
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, text):
        data = json.loads(text) if isinstance(text, str) else dict(text)
        known = cls.__dataclass_fields__
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class Preset:
    """A ready-made selection: a card that opens the screen with its choices set (the user may change them)."""
    key: str
    title: str
    selection: Selection
    group: str = ''
    description: str = ''
