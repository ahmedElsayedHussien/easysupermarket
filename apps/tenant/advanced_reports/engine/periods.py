"""Ready periods, in Cairo time (the project's TIME_ZONE): today, yesterday, this week, this month, last month,
this quarter, this year, or from–to. And the period a comparison runs on (the previous one, or last year)."""
import datetime

from django.utils import timezone

PERIODS = [
    ('today', 'النهارده'), ('yesterday', 'امبارح'), ('this_week', 'الأسبوع ده'), ('this_month', 'الشهر ده'),
    ('last_month', 'الشهر اللي فات'), ('this_quarter', 'الربع ده'), ('this_year', 'السنة دي'), ('custom', 'من - إلى'),
]
COMPARES = [('none', 'من غير مقارنة'), ('previous', 'الفترة اللي قبلها'), ('last_year', 'نفس الفترة السنة اللي فاتت')]
# a source that is a picture on one date ('as_of'): the date, and what it compares with
AS_OF_PERIODS = [('today', 'النهارده'), ('end_last_month', 'آخر الشهر اللي فات'),
                 ('end_last_year', 'آخر السنة اللي فاتت'), ('custom', 'في تاريخ')]
AS_OF_COMPARES = [('none', 'من غير مقارنة'), ('previous', 'الرصيد في آخر الشهر اللي قبله'),
                  ('last_year', 'نفس اليوم السنة اللي فاتت')]


def _parse(value):
    try:
        return datetime.date.fromisoformat(value or '')
    except ValueError:
        return None


def _month_start(d):
    return d.replace(day=1)


def week_start(d):
    """The Saturday on or before ``d`` — the Egyptian week. The week dimension computes the same in SQL
    (dimensions.SaturdayWeek)."""
    return d - datetime.timedelta(days=(d.isoweekday() + 1) % 7)


def _shift_months(d, months, clip_to_end=False):
    """``d`` moved by ``months`` (negative: back); a day the other month lacks is cut to its last day
    (31 March − 1 month = 28/29 February). ``clip_to_end``: always that month's last day."""
    index = d.year * 12 + d.month - 1 + months
    year, month = divmod(index, 12)
    month += 1
    last = (datetime.date(year + month // 12, month % 12 + 1, 1) - datetime.timedelta(days=1)).day
    return datetime.date(year, month, last if clip_to_end else min(d.day, last))


def resolve(key, date_from=None, date_to=None, today=None):
    """(from, to) of a period key; 'custom' reads the two dates (a missing one: the start of the month / today)."""
    today = today or timezone.localdate()
    if key == 'today':
        return today, today
    if key == 'yesterday':
        y = today - datetime.timedelta(days=1)
        return y, y
    if key == 'this_week':                       # the Egyptian week starts on Saturday
        return week_start(today), today
    if key == 'last_month':
        end = _month_start(today) - datetime.timedelta(days=1)
        return _month_start(end), end
    if key == 'this_quarter':
        return today.replace(month=3 * ((today.month - 1) // 3) + 1, day=1), today
    if key == 'this_year':
        return today.replace(month=1, day=1), today
    if key == 'custom':
        start, end = _parse(date_from), _parse(date_to)
        return start or _month_start(today), end or today
    return _month_start(today), today            # this_month (the default)


def _shift_year(d, years):
    try:
        return d.replace(year=d.year + years)
    except ValueError:                           # 29 February
        return d.replace(year=d.year + years, day=28)


def compare_period(date_from, date_to, mode):
    """The period a comparison runs on:
    'previous' — a period starting on the 1st of a month compares month for month: whole months with the whole
    months before; the month (or quarter, or year) to date with the same days of the months before (1–7 December
    with 1–7 November; a day the other month lacks is cut to its end). Any other period: the same length right
    before.
    'last_year' — the same dates a year earlier. None for 'none'."""
    if mode == 'previous':
        if date_from.day == 1:
            months = (date_to.year - date_from.year) * 12 + date_to.month - date_from.month + 1
            whole = (date_to + datetime.timedelta(days=1)).day == 1
            if not whole and date_from.month == 1 and months > 3:
                months = 12                                       # the year to date: last year's same days
            elif not whole and date_from.month in (1, 4, 7, 10) and months > 1:
                months = 3                                        # the quarter to date: the last quarter's
            return _shift_months(date_from, -months), _shift_months(date_to, -months, clip_to_end=whole)
        length = (date_to - date_from).days + 1
        end = date_from - datetime.timedelta(days=1)
        return end - datetime.timedelta(days=length - 1), end
    if mode == 'last_year':
        return _shift_year(date_from, -1), _shift_year(date_to, -1)
    return None


def periods_for(ds):
    return AS_OF_PERIODS if ds.date_mode == 'as_of' else PERIODS


def compares_for(ds):
    return AS_OF_COMPARES if ds.date_mode == 'as_of' else COMPARES


def resolve_as_of(key, date_to=None, today=None):
    """(day, day) of an 'as_of' period: today, the end of last month / last year, or the chosen date."""
    today = today or timezone.localdate()
    if key == 'end_last_month':
        day = _month_start(today) - datetime.timedelta(days=1)
    elif key == 'end_last_year':
        day = today.replace(month=1, day=1) - datetime.timedelta(days=1)
    elif key == 'custom':
        day = _parse(date_to) or today
    else:
        day = today
    return day, day


def resolve_for(ds, key, date_from=None, date_to=None):
    if ds.date_mode == 'as_of':
        return resolve_as_of(key, date_to)
    return resolve(key, date_from, date_to)


def compare_for(ds, date_from, date_to, mode):
    """The other period / date a comparison runs on. 'as_of': 'previous' = the end of the month before the date,
    'last_year' = the same day a year earlier."""
    if ds.date_mode != 'as_of':
        return compare_period(date_from, date_to, mode)
    if mode == 'previous':
        day = _month_start(date_to) - datetime.timedelta(days=1)
    elif mode == 'last_year':
        day = _shift_year(date_to, -1)
    else:
        return None
    return day, day
