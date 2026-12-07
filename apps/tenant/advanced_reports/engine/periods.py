"""Ready periods, in Cairo time (the project's TIME_ZONE): today, yesterday, this week, this month, last month,
this quarter, this year, or from–to. And the period a comparison runs on (the previous one, or last year)."""
import datetime

from django.utils import timezone

PERIODS = [
    ('today', 'النهارده'), ('yesterday', 'امبارح'), ('this_week', 'الأسبوع ده'), ('this_month', 'الشهر ده'),
    ('last_month', 'الشهر اللي فات'), ('this_quarter', 'الربع ده'), ('this_year', 'السنة دي'), ('custom', 'من - إلى'),
]
COMPARES = [('none', 'من غير مقارنة'), ('previous', 'الفترة اللي قبلها'), ('last_year', 'نفس الفترة السنة اللي فاتت')]


def _parse(value):
    try:
        return datetime.date.fromisoformat(value or '')
    except ValueError:
        return None


def _month_start(d):
    return d.replace(day=1)


def resolve(key, date_from=None, date_to=None, today=None):
    """(from, to) of a period key; 'custom' reads the two dates (a missing one: the start of the month / today)."""
    today = today or timezone.localdate()
    if key == 'today':
        return today, today
    if key == 'yesterday':
        y = today - datetime.timedelta(days=1)
        return y, y
    if key == 'this_week':                       # the Egyptian week starts on Saturday
        start = today - datetime.timedelta(days=(today.weekday() - 5) % 7)
        return start, today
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
    """The period a comparison runs on: 'previous' — the same length right before; a whole month compares with the
    whole previous month — 'last_year' — the same dates a year earlier; None for 'none'."""
    if mode == 'previous':
        if date_from.day == 1 and (date_to + datetime.timedelta(days=1)).day == 1:      # whole months
            months = (date_to.year - date_from.year) * 12 + date_to.month - date_from.month + 1
            end = date_from - datetime.timedelta(days=1)
            start = end.replace(day=1)
            for _ in range(months - 1):
                start = (start - datetime.timedelta(days=1)).replace(day=1)
            return start, end
        length = (date_to - date_from).days + 1
        end = date_from - datetime.timedelta(days=1)
        return end - datetime.timedelta(days=length - 1), end
    if mode == 'last_year':
        return _shift_year(date_from, -1), _shift_year(date_to, -1)
    return None
