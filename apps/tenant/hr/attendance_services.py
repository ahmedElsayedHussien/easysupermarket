"""
Attendance rules shared by the employee's location check-in (GPS) and the manager's
manual attendance sheet, so both give payroll exactly the same figures.

Payroll (hr.views.payroll_process) reads, per day:
  - present  -> a record with check_in (delay_hours / overtime_hours are deducted / paid)
  - leave    -> status 'leave' (excused, no deduction)
  - anything else on a working day -> absent (one day's pay deducted)
"""
import datetime
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from .models import Attendance, Payroll

HOURS = Decimal('0.01')          # hours to 2 places, always half-up (0.125 h -> 0.13), like _hours()
PRESENT, ABSENT, LEAVE = 'present', 'absent', 'leave'


def _hours(seconds):
    return (Decimal(int(seconds)) / Decimal('3600')).quantize(HOURS, rounding=ROUND_HALF_UP)


def shift_bounds(employee, day):
    """(start, end) aware datetimes of the employee's shift on ``day`` (None if not set).
    A shift ending at / before its start time ends the next day (overnight)."""
    tz = timezone.get_current_timezone()
    start = end = None
    if employee.shift_start_time:
        start = timezone.make_aware(datetime.datetime.combine(day, employee.shift_start_time), tz)
    if employee.shift_end_time:
        end = timezone.make_aware(datetime.datetime.combine(day, employee.shift_end_time), tz)
        if employee.shift_start_time and employee.shift_end_time <= employee.shift_start_time:
            end += datetime.timedelta(days=1)
    return start, end


def compute_hours(attendance):
    """Set delay_hours (check-in after shift start) and overtime_hours (check-out after
    shift end) from the record's times and the employee's shift."""
    start, end = shift_bounds(attendance.employee, attendance.date)
    attendance.delay_hours = Decimal('0.00')
    attendance.overtime_hours = Decimal('0.00')
    if attendance.check_in and start and attendance.check_in > start:
        attendance.delay_hours = _hours((attendance.check_in - start).total_seconds())
    if attendance.check_out and end and attendance.check_out > end:
        attendance.overtime_hours = _hours((attendance.check_out - end).total_seconds())
    return attendance


def payroll_locked(employee, day):
    """True when the month's payroll of the employee is paid or posted: its attendance
    can no longer change (the salary would not match it any more)."""
    from django.db.models import Q
    return Payroll.objects.filter(employee=employee, month=day.month, year=day.year).filter(
        Q(is_paid=True) | Q(journal_entry__isnull=False)).exists()


def locked_months(employees, days):
    """{(employee_id, year, month)} of paid / posted payrolls touching ``days`` (one query)."""
    from django.db.models import Q
    months = {(d.year, d.month) for d in days}
    if not months:
        return set()
    q = Q()
    for y, m in months:
        q |= Q(year=y, month=m)
    return set(Payroll.objects.filter(q, employee__in=employees)
               .filter(Q(is_paid=True) | Q(journal_entry__isnull=False))
               .values_list('employee_id', 'year', 'month'))


class AttendanceError(ValueError):
    pass


def _at(day, clock):
    return timezone.make_aware(datetime.datetime.combine(day, clock), timezone.get_current_timezone())


def save_manual_day(employee, day, status, check_in=None, check_out=None, notes='', user=None):
    """Create / update the employee's attendance of ``day`` from the manual sheet.

    check_in / check_out are wall-clock ``datetime.time`` values; a check-out earlier than
    the check-in is taken as the next morning (overnight shift)."""
    if day > timezone.localdate():
        raise AttendanceError('لا يمكن تسجيل حضور ليوم لم يأت بعد.')
    if status not in (PRESENT, ABSENT, LEAVE):
        raise AttendanceError('حالة غير معروفة.')
    if status == PRESENT and not check_in:
        raise AttendanceError('اكتب وقت الحضور للموظف الحاضر.')
    if check_out and not check_in:
        raise AttendanceError('لا يمكن تسجيل انصراف بدون حضور.')

    with transaction.atomic():
        if payroll_locked(employee, day):
            raise AttendanceError('مسير رواتب هذا الشهر اتصرف / اتعمد — مينفعش تعديل الحضور.')
        att, _ = Attendance.objects.select_for_update(of=('self',)).get_or_create(employee=employee, date=day)
        att.status = status
        att.notes = (notes or '').strip()[:255]
        att.source = Attendance.SOURCE_MANUAL
        att.entered_by = user
        if status == PRESENT:
            att.check_in = _at(day, check_in)
            att.check_out = None
            if check_out:
                out = _at(day, check_out)
                if out <= att.check_in:
                    out += datetime.timedelta(days=1)
                att.check_out = out
            compute_hours(att)
        else:
            att.check_in = att.check_out = None
            att.delay_hours = att.overtime_hours = Decimal('0.00')
        att.save()
    return att


def fill_period_present(employees, date_from, date_to, user=None):
    """Mark every employee present at his shift times on each working day of the period
    that has NO attendance record yet (weekly off days and existing records are kept).
    For running without location check-in; exceptions are then edited day by day.
    Returns (records created, employees skipped for lack of shift times)."""
    from .calendar import weekly_off_days
    today = timezone.localdate()
    date_to = min(date_to, today)
    if date_from > date_to:
        return 0, []
    weekly_off = weekly_off_days()
    days = []
    d = date_from
    while d <= date_to:
        if d.weekday() not in weekly_off:
            days.append(d)
        d += datetime.timedelta(days=1)
    employees = list(employees)
    existing = set(Attendance.objects.filter(employee__in=employees, date__in=days)
                   .values_list('employee_id', 'date'))
    locked = locked_months(employees, days)
    created, no_shift = 0, []
    new_rows = []
    for emp in employees:
        if not (emp.shift_start_time and emp.shift_end_time):
            no_shift.append(emp)
            continue
        for day in days:
            if (emp.id, day) in existing or (emp.id, day.year, day.month) in locked:
                continue
            start, end = shift_bounds(emp, day)
            att = Attendance(employee=emp, date=day, status=PRESENT, check_in=start, check_out=end,
                             source=Attendance.SOURCE_MANUAL, entered_by=user, notes='تسجيل فترة بمواعيد الوردية')
            new_rows.append(compute_hours(att))
    with transaction.atomic():
        Attendance.objects.bulk_create(new_rows, ignore_conflicts=True)
    created = len(new_rows)
    return created, no_shift


AR_MONTHS = ['يناير', 'فبراير', 'مارس', 'أبريل', 'مايو', 'يونيو', 'يوليو', 'أغسطس', 'سبتمبر', 'أكتوبر',
             'نوفمبر', 'ديسمبر']


def month_summary(employees, year, month, until=None, weekly_off=None, grace_hours=Decimal('0')):
    """Attendance of a month for many employees in 2 queries — THE figures used by both the
    payroll and the attendance report:

      working_days  days of the month that are not weekly off (only up to ``until`` and from
                    the employee's joining date)
      present_days  days with a check-in            leave_days  days with status 'leave'
      absent_days   working days with neither        delay_hours / overtime_hours  totals
      deductible_delay  sum over days of max(0, delay - grace) (summed by the database)
    """
    from django.db.models import Case, DecimalField, F, Sum, Value, When
    from django.db.models.functions import Coalesce
    from .calendar import weekly_off_days, working_days

    employees = list(employees)
    if weekly_off is None:
        weekly_off = weekly_off_days()
    hours = DecimalField(max_digits=8, decimal_places=2)
    grace = Value(grace_hours, output_field=hours)
    rows = Attendance.objects.filter(employee__in=employees, date__year=year, date__month=month).order_by()
    totals = {r['employee_id']: r for r in rows.values('employee_id').annotate(
        delay=Coalesce(Sum('delay_hours'), Value(Decimal('0')), output_field=hours),
        overtime=Coalesce(Sum('overtime_hours'), Value(Decimal('0')), output_field=hours),
        deductible=Coalesce(Sum(Case(When(delay_hours__gt=grace, then=F('delay_hours') - grace),
                                     default=Value(Decimal('0')), output_field=hours)),
                            Value(Decimal('0')), output_field=hours),
    )}
    present, leave = {}, {}
    for emp_id, day, status, check_in in rows.values_list('employee_id', 'date', 'status', 'check_in'):
        if check_in is not None:
            present.setdefault(emp_id, set()).add(day)
        elif status == LEAVE:
            leave.setdefault(emp_id, set()).add(day)

    out = {}
    for emp in employees:
        joined = timezone.localdate(emp.user.date_joined) if emp.user.date_joined else None
        working = working_days(year, month, until=until, since=joined, weekly_off=weekly_off)
        p, l = present.get(emp.id, set()), leave.get(emp.id, set())
        t = totals.get(emp.id, {})
        absent = sum(1 for d in working if d not in p and d not in l)
        out[emp.id] = {
            # share of the working days that were attended or excused (leave)
            'attendance_rate': round((len(working) - absent) * 100 / len(working)) if working else None,
            'working_days': len(working),
            'present_days': len(p),
            'leave_days': len(l),
            'absent_days': absent,
            'delay_hours': (t.get('delay') or Decimal('0')).quantize(HOURS, rounding=ROUND_HALF_UP),
            'overtime_hours': (t.get('overtime') or Decimal('0')).quantize(HOURS, rounding=ROUND_HALF_UP),
            'deductible_delay': (t.get('deductible') or Decimal('0')).quantize(HOURS, rounding=ROUND_HALF_UP),
        }
    return out


# ---------------------------------------------------------------------------
# The fingerprint device's punch file -> attendance days (hr.attendance_import).
# import_punches() only plans (the preview); save_import() writes the plan; undo_import() takes it back.
# ---------------------------------------------------------------------------
DUPLICATE_PUNCH = datetime.timedelta(minutes=2)     # punches closer than this are one punch
OVERNIGHT_TAIL = datetime.timedelta(hours=2)        # an overnight shift owns punches up to 2h after its end

NEW, UPDATE, SKIPPED, LOCKED = 'new', 'update', 'skipped', 'locked'
ACTION_LABELS = {NEW: 'جديد', UPDATE: 'هيتحدّث', SKIPPED: 'متساب', LOCKED: 'مقفول'}


def _work_day(employee, moment):
    """The day a punch belongs to: an overnight shift's punches until 2h after its end count for the day before."""
    start, end = employee.shift_start_time, employee.shift_end_time
    if start and end and end <= start:
        tail = (datetime.datetime.combine(moment.date(), end) + OVERNIGHT_TAIL).time()
        if moment.time() <= tail and tail > end:
            return moment.date() - datetime.timedelta(days=1)
    return moment.date()


def _merge_close(punches):
    """Sorted [(dt, state)] without the repeats closer than 2 minutes (the first of each burst is kept)."""
    kept, last = [], None
    for dt, state in sorted(punches, key=lambda p: p[0]):
        if last is not None and dt - last < DUPLICATE_PUNCH:
            last = dt
            continue
        kept.append((dt, state))
        last = dt
    return kept


def import_punches(punches, employees, date_from, date_to, overwrite_manual=False, mark_absent=False):
    """Plan the attendance days of ``punches`` [(device code, naive local datetime, 'in'|'out'|None)].

    ``employees``: the employees the user may touch (his branch scope). Nothing is saved. Returns
    {'rows': [...], 'unmatched': {code: punches}, 'counts': {...}} where each row is a dict with
    employee, date, status, check_in, check_out, delay_hours, overtime_hours, action, warnings, existing."""
    from .calendar import weekly_off_days
    from .models import LeaveRequest

    today = timezone.localdate()
    date_to = min(date_to, today)
    by_code = {e.device_code: e for e in employees if e.device_code}
    per_emp, unmatched = {}, {}
    for code, moment, state in punches:
        emp = by_code.get(code)
        if emp is None:
            unmatched[code] = unmatched.get(code, 0) + 1
            continue
        per_emp.setdefault(emp.id, (emp, []))[1].append((moment, state))

    planned = {}                                    # (emp_id, day) -> row
    for emp, raw in per_emp.values():
        days = {}
        for moment, state in _merge_close(raw):
            days.setdefault(_work_day(emp, moment), []).append((moment, state))
        for day, day_punches in days.items():
            if not (date_from <= day <= date_to):
                continue
            first, last = day_punches[0], day_punches[-1]
            att = Attendance(employee=emp, date=day, status=PRESENT, source=Attendance.SOURCE_DEVICE,
                             check_in=timezone.make_aware(first[0], timezone.get_current_timezone()),
                             check_out=(timezone.make_aware(last[0], timezone.get_current_timezone())
                                        if len(day_punches) > 1 else None))
            compute_hours(att)
            warnings = []
            if len(day_punches) == 1:
                warnings.append('بصمة واحدة')
            states = [s for _, s in day_punches if s]
            if states and (states[0] == 'out' or (len(day_punches) > 1 and states[-1] == 'in')):
                warnings.append('تسلسل الدخول / الخروج غريب')
            planned[(emp.id, day)] = {'employee': emp, 'date': day, 'att': att, 'warnings': warnings}

    if mark_absent:
        weekly_off = weekly_off_days()
        leaves = {}
        for emp_id, start, end in LeaveRequest.objects.filter(
                employee_id__in=[e.id for e, _ in per_emp.values()], status=LeaveRequest.APPROVED,
                start_date__lte=date_to, end_date__gte=date_from).values_list('employee_id', 'start_date', 'end_date'):
            leaves.setdefault(emp_id, []).append((start, end))
        for emp, _ in per_emp.values():
            joined = timezone.localdate(emp.user.date_joined) if emp.user.date_joined else None
            d = date_from
            while d <= date_to:
                if ((emp.id, d) not in planned and d.weekday() not in weekly_off and not (joined and d < joined)
                        and not any(s <= d <= e for s, e in leaves.get(emp.id, ()))):
                    att = Attendance(employee=emp, date=d, status=ABSENT, source=Attendance.SOURCE_DEVICE)
                    planned[(emp.id, d)] = {'employee': emp, 'date': d, 'att': att, 'warnings': [], 'absent': True}
                d += datetime.timedelta(days=1)

    emps = [e for e, _ in per_emp.values()]
    all_days = {day for _, day in planned}
    existing = {(a.employee_id, a.date): a for a in Attendance.objects.filter(
        employee__in=emps, date__in=all_days)} if planned else {}
    locked = locked_months(emps, all_days)
    rows = []
    for key in sorted(planned, key=lambda k: (planned[k]['employee'].user.get_full_name()
                                              or planned[k]['employee'].user.username, k[1])):
        row = planned[key]
        old = existing.get(key)
        row['existing'] = old
        if (key[0], key[1].year, key[1].month) in locked:
            row['action'] = LOCKED
        elif old is None:
            row['action'] = NEW
        elif row.get('absent'):
            row['action'] = SKIPPED                     # «absent» never replaces any recorded day
        elif old.source == Attendance.SOURCE_DEVICE:
            row['action'] = UPDATE
        elif old.leave_request_id:
            row['action'] = SKIPPED                     # an approved leave stays a leave
        elif overwrite_manual:
            row['action'] = UPDATE
        else:
            row['action'] = SKIPPED
        row['action_label'] = ACTION_LABELS[row['action']]
        rows.append(row)
    counts = {a: sum(1 for r in rows if r['action'] == a) for a in (NEW, UPDATE, SKIPPED, LOCKED)}
    counts['absent'] = sum(1 for r in rows if r.get('absent') and r['action'] == NEW)
    counts['warnings'] = sum(1 for r in rows if r['warnings'])
    return {'rows': rows, 'unmatched': dict(sorted(unmatched.items())), 'counts': counts,
            'date_from': date_from, 'date_to': date_to}


_KEPT_FIELDS = ('status', 'check_in', 'check_out', 'delay_hours', 'overtime_hours', 'source', 'entered_by_id',
                'notes', 'device_import_id')


def _snapshot(att):
    out = {}
    for f in _KEPT_FIELDS:
        v = getattr(att, f)
        out[f] = v.isoformat() if isinstance(v, datetime.datetime) else (str(v) if isinstance(v, Decimal) else v)
    return out


def _restore(att, before):
    from django.utils.dateparse import parse_datetime
    for f in _KEPT_FIELDS:
        v = before.get(f)
        if f in ('check_in', 'check_out') and v:
            v = parse_datetime(v)
        elif f in ('delay_hours', 'overtime_hours'):
            v = Decimal(v or '0')
        setattr(att, f, v)


def save_import(plan, file_name, file_hash, mapping, user=None):
    """Write the plan's new / update rows (payroll locks re-checked inside the transaction).
    Returns the AttendanceImport."""
    from .models import AttendanceImport
    with transaction.atomic():
        imp = AttendanceImport.objects.create(
            file_name=(file_name or '')[:255], file_hash=file_hash, date_from=plan['date_from'],
            date_to=plan['date_to'], mapping=mapping or {}, created_by=user)
        rows = [r for r in plan['rows'] if r['action'] in (NEW, UPDATE)]
        emps = {r['employee'].id: r['employee'] for r in rows}
        locked = locked_months(emps.values(), {r['date'] for r in rows})
        current = {(a.employee_id, a.date): a for a in Attendance.objects.select_for_update(of=('self',))
                   .filter(employee__in=emps.values(), date__in={r['date'] for r in rows})}
        changes, created, updated, absent = [], 0, 0, 0
        for r in rows:
            if (r['employee'].id, r['date'].year, r['date'].month) in locked:
                continue
            new = r['att']
            att = current.get((r['employee'].id, r['date']))
            if att is None:
                att = Attendance(employee=r['employee'], date=r['date'])
                before = None
            elif r.get('absent'):
                continue                                  # recorded meanwhile: kept
            else:
                before = _snapshot(att)
            att.status, att.check_in, att.check_out = new.status, new.check_in, new.check_out
            att.delay_hours, att.overtime_hours = new.delay_hours, new.overtime_hours
            att.source, att.entered_by, att.device_import = Attendance.SOURCE_DEVICE, user, imp
            att.notes = 'بصمة واحدة' if 'بصمة واحدة' in r['warnings'] else ''
            att.save()
            if before is None:
                changes.append({'id': att.id, 'created': True})
                created += 1
                absent += 1 if r.get('absent') else 0
            else:
                changes.append({'id': att.id, 'created': False, 'before': before})
                updated += 1
        imp.changes = changes
        imp.created_count, imp.updated_count = created, updated
        imp.skipped_count = sum(1 for r in plan['rows'] if r['action'] in (SKIPPED, LOCKED))
        imp.absent_count = absent
        imp.save(update_fields=['changes', 'created_count', 'updated_count', 'skipped_count', 'absent_count'])
    return imp


def undo_import(imp, user=None):
    """Delete the days the import made and put back the ones it changed — refused while any of
    their months has a paid / posted payroll. Days edited after the import (no longer its own) stay."""
    from .models import AttendanceImport
    with transaction.atomic():
        imp = AttendanceImport.objects.select_for_update().get(pk=imp.pk)
        if imp.reverted_at:
            raise AttendanceError('الاستيراد ده اتلغى قبل كده.')
        ids = [c['id'] for c in imp.changes]
        days = {a.id: a for a in Attendance.objects.select_for_update(of=('self',)).select_related('employee')
                .filter(pk__in=ids, device_import=imp, source=Attendance.SOURCE_DEVICE)}
        locked = locked_months({a.employee for a in days.values()}, {a.date for a in days.values()})
        if any((a.employee_id, a.date.year, a.date.month) in locked for a in days.values()):
            raise AttendanceError('فيه أيام في الاستيراد ده شهرها مسيره اتعمد / اتصرف — مينفعش التراجع.')
        for c in imp.changes:
            att = days.get(c['id'])
            if att is None:
                continue
            if c['created']:
                att.delete()
            else:
                _restore(att, c['before'])
                att.save()
        imp.reverted_at, imp.reverted_by = timezone.now(), user
        imp.save(update_fields=['reverted_at', 'reverted_by'])
    return imp
