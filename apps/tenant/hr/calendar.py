"""
The working calendar of the payroll, the attendance and the leaves — one place:

    weekly_off_days()   the weekly off weekdays (SystemSetting.weekly_off_days, default Friday)
    working_days(…)     the month's dates that are not a weekly off day, bounded by [since, until]
"""
import calendar
from datetime import date, timedelta


def weekly_off_days():
    from apps.tenant.core.settings_helpers import weekly_off_weekdays
    return weekly_off_weekdays()


def working_days(year, month, until=None, since=None, weekly_off=None):
    """Dates of the month that are working days (not weekly off), bounded by [since, until]."""
    if weekly_off is None:
        weekly_off = weekly_off_days()
    first = date(year, month, 1)
    last = date(year, month, calendar.monthrange(year, month)[1])
    if until and until < last:
        last = until
    if since and since > first:
        first = since
    days = []
    d = first
    while d <= last:
        if d.weekday() not in weekly_off:
            days.append(d)
        d += timedelta(days=1)
    return days
