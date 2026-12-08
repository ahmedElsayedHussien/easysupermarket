"""Selection: what a report screen shows — chosen ONLY from the source's own dimensions and measures (no formula,
no field the user types). It lives in the URL (any combination is a link that opens the same way), goes to JSON
for a saved report, and is read back with every unknown or forbidden choice dropped and reported, never an error.
Preset: a ready-made selection with a title — a card on the section's page."""
import json
from dataclasses import asdict, dataclass, field
from urllib.parse import urlencode

from . import periods

VIEWS = [('table', 'جدول'), ('pivot', 'محوري'), ('bar', 'رسم أعمدة'), ('line', 'رسم خطي'), ('pie', 'رسم دايرة'),
         ('heatmap', 'خريطة حرارية')]
TWO_DIM_VIEWS = ('pivot', 'heatmap')
MAX_TOP = 5000


@dataclass
class Selection:
    dataset: str
    d1: str = ''
    d2: str = ''                          # optional: the columns of a pivot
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

    # --- the URL -------------------------------------------------------------------------------------------------
    def to_params(self):
        out = [('d1', self.d1)]
        if self.d2:
            out.append(('d2', self.d2))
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
        d2 = one('d2', sel.d2 if not given else '')
        if d2 and d2 not in ds.dimensions:
            warnings.append(f'«{d2}» مش من أبعاد المصدر — اتشال.')
            d2 = ''
        sel.d2 = '' if d2 == d1 else d2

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
        if sel.view not in dict(VIEWS) or (sel.view in TWO_DIM_VIEWS and not sel.d2):
            sel.view = 'pivot' if sel.d2 else 'table'
        if sel.d2 and sel.view == 'table':
            sel.view = 'pivot'                                    # a second dimension IS the columns
        sel.pivot_measure = one('pm', sel.pivot_measure)
        if sel.pivot_measure not in sel.measures:
            sel.pivot_measure = ''
        drill = one('drill', ','.join(sel.drill))
        sel.drill = [d for d in drill.split(',') if d in ds.dimensions and d not in (sel.d1, sel.d2)]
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
