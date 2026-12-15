"""«القوائم المالية» in the advanced reports — a screen over accounting.statements (the figures are computed there
only): قايمة الدخل، الميزانية، ميزان المراجعة، التدفقات النقدية; the columns, the comparison, the level of detail,
the vertical analysis, the zero lines, the branch; a link from an account's figure to its journal lines; Excel and
print in the statement's own form; saved like any report of the section."""
import datetime
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.tenant.accounting import statements as st

from .engine import periods
from .engine.definition import Selection
from .models import SavedReport
from .views import fmt, reports_user, screen_url

PERMISSION = 'core.view_accounting_reports'
KINDS = [('income', 'قائمة الدخل'), ('balance', 'الميزانية العمومية'), ('trial', 'ميزان المراجعة'),
         ('cash', 'قائمة التدفقات النقدية')]
COLUMNS = {
    'income': [('', 'من غير أعمدة'), ('month', 'بالشهر'), ('quarter', 'بالربع'), ('year', 'بالسنة'), ('branch', 'بالفرع')],
    'balance': [('', 'تاريخ واحد'), ('compare_dates', 'مقارنة تواريخ (آخر الشهر اللي فات وآخر السنة اللي فاتت)')],
    'trial': [('', 'من غير أعمدة')],
    'cash': [('', 'من غير أعمدة'), ('month', 'بالشهر'), ('quarter', 'بالربع')],
}
LEVELS = [('1', 'المستوى 1'), ('2', 'المستوى 2'), ('3', 'المستوى 3'), ('', 'الكل')]
SAVED_DATASET = 'statements'
FAR_PAST = datetime.date(2000, 1, 1)


class _Periods:          # the advanced reports' periods, for a range or a date
    def __init__(self, as_of):
        self.date_mode = 'as_of' if as_of else 'range'


def _restricted(request):
    from apps.tenant.core.access import is_branch_restricted
    return is_branch_restricted(request)


def _own_branch(request):
    from apps.tenant.core.access import get_branch_scope
    branch = get_branch_scope(request)
    return branch.pk if branch else st.NO_BRANCH


def _choices(request):
    """The screen's choices from the URL (a branch-restricted user: his branch's income statement only)."""
    g = request.GET
    kinds = dict(KINDS)
    kind = g.get('kind') if g.get('kind') in kinds else 'income'
    restricted = _restricted(request)
    if restricted:
        kind = 'income'
    as_of = kind == 'balance'
    mode = _Periods(as_of)
    period = g.get('period') or ('today' if as_of else 'this_year')
    if period not in dict(periods.periods_for(mode)):
        period = 'today' if as_of else 'this_year'
    date_from, date_to = periods.resolve_for(mode, period, g.get('date_from'), g.get('date_to'))
    columns = g.get('columns', '')
    if columns not in dict(COLUMNS[kind]):
        columns = ''
    compare = g.get('compare', 'none')
    if compare not in dict(periods.compares_for(mode)):
        compare = 'none'
    branch = g.get('branch', '') if kind in ('income', 'trial', 'balance') else ''
    if restricted:
        branch, columns = str(_own_branch(request)), ('' if columns == 'branch' else columns)
    if branch and branch != st.NO_BRANCH and not branch.isdigit():
        branch = ''
    level = g.get('level', '') if g.get('level', '') in dict(LEVELS) else ''
    return {'kind': kind, 'period': period, 'date_from': date_from, 'date_to': date_to, 'columns': columns,
            'compare': compare, 'branch': branch, 'level': level, 'vertical': g.get('vertical') == '1',
            'zero': g.get('zero') == '1', 'restricted': restricted, 'as_of': as_of,
            'raw_from': g.get('date_from', ''), 'raw_to': g.get('date_to', '')}


def _query(c, **changes):
    c = {**c, **changes}
    params = {'kind': c['kind'], 'period': c['period'], 'columns': c['columns'], 'compare': c['compare'],
              'branch': c['branch'], 'level': c['level']}
    if c['period'] == 'custom':
        params.update(date_from=c['date_from'].isoformat(), date_to=c['date_to'].isoformat())
    if c['vertical']:
        params['vertical'] = '1'
    if c['zero']:
        params['zero'] = '1'
    return urlencode({k: v for k, v in params.items() if v not in ('', None)})


def _branch_arg(c):
    return c['branch'] or None


def _compare_range(c):
    return periods.compare_for(_Periods(c['as_of']), c['date_from'], c['date_to'], c['compare'])


def _statement(c):
    """The statement of the choices (accounting.statements), with its comparison when chosen."""
    if c['kind'] == 'income':
        data = st.statement_income(c['date_from'], c['date_to'], c['columns'] or None, _branch_arg(c), c['zero'])
        other = _compare_range(c) if c['compare'] != 'none' else None
        if other:
            prev = st.statement_income(other[0], other[1], None, _branch_arg(c), c['zero'])
            data['compare'] = {'from': other[0], 'to': other[1],
                               'values': {_line_key(l): l['values'][0] for l in prev['lines']}}
        return data
    if c['kind'] == 'balance':
        dates = [c['date_to']]
        if c['columns'] == 'compare_dates':
            month_end = c['date_to'].replace(day=1) - datetime.timedelta(days=1)
            year_end = c['date_to'].replace(month=1, day=1) - datetime.timedelta(days=1)
            dates += [d for d in (month_end, year_end) if d not in dates]
        other = _compare_range(c) if c['compare'] != 'none' else None
        data = st.statement_balance(c['date_to'], dates, c['zero'], _branch_arg(c))
        if other:
            prev = st.statement_balance(other[1], None, c['zero'], _branch_arg(c))
            data['compare'] = {'from': None, 'to': other[1],
                               'values': {_line_key(l): l['values'][0] for l in prev['lines']}}
        return data
    if c['kind'] == 'trial':
        return st.trial_balance_levels(c['date_from'], c['date_to'], int(c['level']) if c['level'] else None,
                                       _branch_arg(c))
    return {'columns_cash': st.cash_flow_columns(c['date_from'], c['date_to'], c['columns'] or None)}


def _line_key(line):
    return line.get('key') if line['kind'] != 'account' else f"a{line['account_id']}"


def _link(c, line, col):
    """An account's figure → the journal lines it is the sum of (its accounts, the column's period / date, the branch)."""
    if line['kind'] != 'account':
        return ''
    filters = {'account': [str(i) for i in sorted(line['ids'])]}
    branch = col.get('branch') or c['branch']
    if branch:
        filters['branch'] = ['__none__' if branch == st.NO_BRANCH else str(branch)]
    if c['kind'] == 'balance':
        sel = Selection('journal_lines', d1='entry', measures=['debit', 'credit', 'net_by_nature'], period='custom',
                        date_from=FAR_PAST.isoformat(), date_to=col['to'].isoformat(), filters=filters,
                        options=['closing'])
    else:
        sel = Selection('journal_lines', d1='entry', measures=['debit', 'credit', 'net_by_nature'], period='custom',
                        date_from=col['from'].isoformat(), date_to=col['to'].isoformat(), filters=filters)
    return screen_url(sel)


def _display(c, data):
    """The statement's rows for the screen / Excel: each with its cells (a figure, its % of the base, its link),
    its comparison, its level (the chosen level hides the deeper ones; ▶ opens them)."""
    cols = data['columns']
    base = data.get('base') or []
    shown_level = int(c['level']) if c['level'] else None
    compare = data.get('compare')
    rows = []
    for line in data['lines']:
        cells = []
        for i, (col, value) in enumerate(zip(cols, line['values'])):
            pct = (value * 100 / base[i]) if c['vertical'] and i < len(base) and base[i] else None
            cells.append({'value': value, 'text': fmt(value, 'money'), 'link': _link(c, line, col),
                          'pct': f'{pct:,.1f}%' if pct is not None else '', 'pct_value': pct})
        row = {'kind': line['kind'], 'label': line['label'], 'level': line['level'], 'key': _line_key(line),
               'parent': line.get('parent', ''), 'has_children': line.get('has_children', False), 'cells': cells,
               'hidden': bool(shown_level and line['kind'] == 'account' and line['level'] > shown_level)}
        if compare is not None:
            prev = compare['values'].get(row['key'], Decimal('0'))
            now = line['values'][0]
            diff = now - prev
            row['compare'] = {'prev': fmt(prev, 'money'), 'diff': fmt(diff, 'money'),
                              'pct': f'{diff * 100 / abs(prev):,.1f}%' if prev else ('جديد' if diff else ''),
                              'prev_value': prev, 'diff_value': diff,
                              'pct_value': diff * 100 / abs(prev) if prev else ('جديد' if diff else None)}
        rows.append(row)
    return rows


UNCLASSIFIED_TYPES = {'income': ('REVENUE', 'EXPENSE'), 'balance': ('ASSET', 'LIABILITY', 'EQUITY')}


def _unclassified(kind):
    """The accounts with postings and no line — the ones this statement shows (the trial balance / cash flow: all)."""
    from apps.tenant.accounting.statement_lines import unclassified_with_postings
    return unclassified_with_postings(UNCLASSIFIED_TYPES.get(kind))


@reports_user
def statements(request):
    if not request.user.has_perm(PERMISSION):
        messages.error(request, 'مالكش صلاحية على القوائم المالية.')
        return redirect('advanced_reports:index')
    c = _choices(request)
    data = _statement(c)
    if request.GET.get('export') == 'excel':
        return _excel(request, c, data)
    from apps.tenant.core.models import Branch
    ctx = {
        'title': dict(KINDS)[c['kind']], 'c': c, 'kinds': KINDS if not c['restricted'] else KINDS[:1],
        'periods': periods.periods_for(_Periods(c['as_of'])), 'compares': periods.compares_for(_Periods(c['as_of'])),
        'column_choices': COLUMNS[c['kind']], 'levels': LEVELS, 'data': data, 'query': _query(c),
        'branches': [] if c['restricted'] else list(Branch.objects.filter(is_active=True).values_list('pk', 'name')),
        'no_branch': st.NO_BRANCH, 'unclassified': _unclassified(c['kind']),
        'defaults_missing': __import__('apps.tenant.accounting.statement_lines', fromlist=['x']).defaults_missing(),
        'can_classify': request.user.has_perm('accounting.change_account'),
        'excel_url': reverse('advanced_reports:statements') + '?' + _query(c) + '&export=excel',
        'saved_report': None,
    }
    if request.GET.get('saved', '').isdigit():
        ctx['saved_report'] = SavedReport.visible_to(request.user).filter(
            pk=int(request.GET['saved']), dataset=SAVED_DATASET).first()
    if c['kind'] in ('income', 'balance'):
        ctx['rows'] = _display(c, data)
    if c['kind'] == 'balance':
        ctx['balance_checks'] = [(col['label'], ok) for col, ok in zip(data['columns'], data['balanced'])]
    from apps.tenant.core.company import company_profile
    ctx['company_name'] = company_profile(request).get('name') or ''
    return render(request, 'advanced_reports/statements.html', ctx)


# --- «النسب المالية» -----------------------------------------------------------------------------------------------
UNITS = {'times': lambda v: f'{v:,.2f}', 'pct': lambda v: f'{v:,.1f}%', 'days': lambda v: f'{v:,.1f} يوم'}


def _ratio_row(ratio, branch, restricted):
    """A ratio for the screen: its figure, the previous period's and the change, and each figure it is computed from
    with its link to the statement's own line (a branch-restricted user opens the income statement only)."""
    show = UNITS[ratio['unit']]
    value, prev = ratio['value'], ratio['prev']
    row = {**ratio, 'text': '—' if value is None else show(value), 'prev_text': '—' if prev is None else show(prev),
           'change': '', 'tone': 'neutral', 'parts': []}
    if value is not None and prev is not None and value != prev:
        row['change'] = f'{"▲" if value > prev else "▼"} {show(abs(value - prev))}'
        if ratio['better'] != 'neutral':
            row['tone'] = 'good' if (value > prev) == (ratio['better'] == 'up') else 'bad'
    for p in ratio['parts']:
        link = ''
        if p.kind == 'income' or p.kind == 'balance' and not restricted:
            params = {'kind': p.kind, 'period': 'custom', 'date_to': p.date_to.isoformat()}
            if p.date_from:
                params['date_from'] = p.date_from.isoformat()
            if branch:
                params['branch'] = branch
            link = reverse('advanced_reports:statements') + '?' + urlencode(params) + (f'#line-{p.line}' if p.line
                                                                                       else '')
        row['parts'].append({'label': p.label, 'link': link,
                             'text': fmt(p.value, 'money') if p.kind or p.value % 1 else f'{p.value:,.0f}'})
    return row


@reports_user
def statements_ratios(request):
    """«النسب المالية»: the period's ratios beside the period's before it (accounting.ratios, off the statements)."""
    if not request.user.has_perm(PERMISSION):
        messages.error(request, 'مالكش صلاحية على القوائم المالية.')
        return redirect('advanced_reports:index')
    from apps.tenant.accounting.ratios import financial_ratios
    from apps.tenant.core.models import Branch
    g = request.GET
    period = g.get('period') if g.get('period') in dict(periods.PERIODS) else 'this_year'
    date_from, date_to = periods.resolve(period, g.get('date_from'), g.get('date_to'))
    if date_to < date_from:
        date_from, date_to = date_to, date_from
    restricted = _restricted(request)
    branch = str(_own_branch(request)) if restricted else g.get('branch', '')
    if branch != st.NO_BRANCH and not (branch.isascii() and branch.isdigit() and len(branch) < 9):
        branch = ''
    previous = periods.compare_period(date_from, date_to, 'previous')
    branches = list(Branch.objects.filter(is_active=True).order_by('name').values_list('pk', 'name'))
    name = {str(pk): f'فرع {label}' for pk, label in branches}.get(branch, '')
    return render(request, 'advanced_reports/ratios.html', {
        'title': 'النسب المالية', 'periods': periods.PERIODS, 'previous': previous, 'no_branch': st.NO_BRANCH,
        'c': {'period': period, 'date_from': date_from, 'date_to': date_to, 'branch': branch,
              'restricted': restricted},
        'branches': branches, 'branch_name': 'من غير فرع' if branch == st.NO_BRANCH else name,
        'ratios': [_ratio_row(r, branch, restricted)
                   for r in financial_ratios(date_from, date_to, previous, branch or None)]})


@reports_user
@require_POST
def statements_save(request):
    if not request.user.has_perm(PERMISSION):
        raise Http404
    name = request.POST.get('name', '').strip()[:150]
    query = request.POST.get('query', '')
    if not name:
        messages.error(request, 'اكتب اسم للتقرير.')
        return redirect(reverse('advanced_reports:statements') + '?' + query)
    from .views import SHARE_PERMISSION
    shared = request.POST.get('shared') == '1' and request.user.has_perm(SHARE_PERMISSION)
    report = SavedReport.objects.create(name=name, dataset=SAVED_DATASET, selection={'query': query},
                                        owner=request.user, shared=shared)
    messages.success(request, f'اتحفظ «{report.name}» في تقاريري.')
    return redirect(reverse('advanced_reports:statements') + '?' + query + f'&saved={report.pk}')


def saved_url(report):
    return reverse('advanced_reports:statements') + '?' + (report.selection or {}).get('query', '') + \
        f'&saved={report.pk}'


# --- Excel: the statement's own form ----------------------------------------------------------------------------
def _excel(request, c, data):
    from apps.tenant.core.excel import Row, build_workbook, excel_response
    when = (f'في {c["date_to"].isoformat()}' if c['as_of']
            else f'عن الفترة من {c["date_from"].isoformat()} إلى {c["date_to"].isoformat()}')
    totals = None
    if c['kind'] in ('income', 'balance'):
        cols = data['columns']
        columns = [('البيان', 0)] + [(col['label'], None, 'money') for col in cols]
        if c['vertical']:
            columns += [('% ' + col['label'], None, 'pct') for col in cols]
        if data.get('compare'):
            columns += [('الفترة المقابلة', None, 'money'), ('الفرق', None, 'money'), ('الفرق %', None, 'pct')]
        rows = []
        for row in _display(c, data):
            if row['hidden']:
                continue
            line = [row['label']] + [cell['value'] for cell in row['cells']]
            if c['vertical']:
                line += [cell['pct_value'] for cell in row['cells']]
            if row.get('compare'):
                cmp = row['compare']
                line += [cmp['prev_value'], cmp['diff_value'], cmp['pct_value']]
            rows.append(Row(line, bold=row['kind'] != 'account', indent=max(row['level'] - 1, 0)))
    elif c['kind'] == 'trial':
        keys = ('opening_debit', 'opening_credit', 'debit', 'credit', 'net_debit', 'net_credit')
        columns = [('الكود', 'code'), ('الحساب', 'name'), ('النوع', 'type')] + [
            (label, key, 'money') for label, key in zip(
                ('أول المدة مدين', 'أول المدة دائن', 'حركة مدين', 'حركة دائن', 'آخر المدة مدين', 'آخر المدة دائن'), keys)]
        rows = data['accounts']
        totals = ['', 'الإجمالي', ''] + [data[f'total_{k}'] for k in keys]
    else:
        columns = [('البيان', 0), ('المبلغ', 1, 'money')]
        rows = []
        for col, flow in data['columns_cash']:
            rows.append(Row([col['label'], None], bold=True, fill='E5E7EB'))
            rows.append(['رصيد أول المدة', flow['opening']])
            for sec in flow['sections']:
                rows.append(Row([sec['label'], sec['net']], bold=True))
                for g in sec['groups']:
                    rows.append(Row([g['label'], g['net']], indent=1))
            rows.append(Row(['صافي التغير', flow['change']], bold=True))
            rows.append(Row(['رصيد آخر المدة', flow['closing']], bold=True))
    wb = build_workbook(dict(KINDS)[c['kind']], columns, rows, period=when, notes=['المبالغ بالجنيه المصري'],
                        totals=totals, request=request)
    return excel_response(wb, f'{c["kind"]}_statement.xlsx')


@reports_user
@require_POST
def statements_apply_defaults(request):
    """«طبّق التصنيف الافتراضي»: the default chart's classification on its main accounts still unclassified."""
    if not request.user.has_perm('accounting.change_account'):
        raise Http404
    from apps.tenant.accounting.statement_lines import apply_defaults
    done = apply_defaults()
    messages.success(request, f'اتصنّف {done} حساب بالتصنيف الافتراضي.')
    return redirect(reverse('advanced_reports:statements') + '?' + request.POST.get('query', ''))
