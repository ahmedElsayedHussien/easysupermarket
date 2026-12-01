"""
تخصيص العملاء للمناديب وخط السير (الإدارة).

- Partner.sales_rep: the rep responsible for a customer. Changed ONLY through transfer_customers(), which moves the
  customer's route stops with him and writes the AuditLog.
- RouteStop: the customer on a weekday of the rep's route, in sequence order. Egyptian week order:
  0 = السبت … 6 = الجمعة (route_weekday).
Nothing here touches the POS, the shop or confirm_invoice: it is the rep app's world only.
"""
import datetime
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Q, Sum
from django.utils import timezone

from .models import Invoice, RouteStop, SalesRep

ZERO = Decimal('0')
SUGGEST_DAYS = 90


def route_weekday(date):
    """The route weekday of ``date``: 0 = السبت, 1 = الأحد … 6 = الجمعة (date.weekday() is Monday = 0)."""
    return (date.weekday() + 2) % 7


def assignable_customers():
    """Customers that may have a responsible rep: active customers, not the walk-in nor the shortage customer."""
    from apps.tenant.partners.models import Partner
    return (Partner.objects.filter(is_active=True, partner_type__in=[Partner.CUSTOMER, Partner.BOTH],
                                   is_rep_shortage=False)
            .exclude(name__in=['عميل نقدي', 'نقدي', 'طياري']).exclude(name__contains='عميل نقدي'))


def _audit(partner, old_rep, new_rep, user):
    from apps.tenant.core.audit import _write
    _write('UPDATE', partner, changes={'المندوب المسؤول': [str(old_rep) if old_rep else None,
                                                          str(new_rep) if new_rep else None]}, user=user)


def transfer_customers(partners, new_rep, user=None):
    """Make ``new_rep`` (None = no rep) responsible for ``partners``. Their stops on another rep's route are removed
    and added at the END of the same weekdays of ``new_rep``'s route; every change is in the AuditLog.
    A fixed number of queries for the stops and the update (plus one audit row per customer). Returns the count."""
    from apps.tenant.partners.models import Partner
    partners = list(Partner.objects.filter(pk__in=[p.pk for p in partners]).select_related('sales_rep'))
    for p in partners:
        error = p.rep_assignment_error() if new_rep is not None else None
        if error:
            raise ValidationError(error)
    moving = [p for p in partners if p.sales_rep_id != (new_rep.pk if new_rep else None)]
    if not moving:
        return 0
    ids = [p.pk for p in moving]
    with transaction.atomic():
        old_stops = list(RouteStop.objects.filter(partner_id__in=ids).exclude(
            rep_id=new_rep.pk if new_rep else None).order_by('weekday', 'rep_id', 'sequence', 'id'))
        if new_rep is not None and old_stops:
            have = set(RouteStop.objects.filter(rep=new_rep, partner_id__in=ids).values_list('partner_id', 'weekday'))
            last = dict(RouteStop.objects.filter(rep=new_rep).values('weekday').annotate(m=Max('sequence'))
                        .values_list('weekday', 'm'))
            new = []
            for s in old_stops:
                if (s.partner_id, s.weekday) in have:
                    continue
                last[s.weekday] = (last.get(s.weekday) or 0) + 1
                have.add((s.partner_id, s.weekday))
                new.append(RouteStop(rep=new_rep, partner_id=s.partner_id, weekday=s.weekday,
                                     sequence=last[s.weekday]))
            RouteStop.objects.bulk_create(new)
        RouteStop.objects.filter(pk__in=[s.pk for s in old_stops]).delete()
        Partner.objects.filter(pk__in=ids).update(sales_rep=new_rep)
        for p in moving:
            _audit(p, p.sales_rep, new_rep, user)
    return len(moving)


def transfer_all(old_rep, new_rep, user=None):
    """«نقل كل عملاء مندوب لمندوب تاني» (a rep leaves): every customer of ``old_rep`` goes to ``new_rep``."""
    from apps.tenant.partners.models import Partner
    if new_rep is not None and old_rep.pk == new_rep.pk:
        raise ValidationError('اختار مندوب تاني غير نفس المندوب.')
    return transfer_customers(list(Partner.objects.filter(sales_rep=old_rep)), new_rep, user=user)


def suggest_assignments(partners, today=None):
    """«اقتراح التخصيص»: for each of ``partners`` (normally the ones without a rep), the rep who sold them the most
    (posted SALE, by value) in the last SUGGEST_DAYS days: {partner_id: (rep, amount)}. One query. Applies nothing."""
    today = today or timezone.localdate()
    ids = [p.pk for p in partners]
    if not ids:
        return {}
    rows = (Invoice.objects.filter(status=Invoice.POSTED, invoice_type=Invoice.SALE, partner_id__in=ids,
                                   sales_rep__isnull=False, date__gt=today - datetime.timedelta(days=SUGGEST_DAYS),
                                   date__lte=today)
            .exclude(partner__is_rep_shortage=True)
            .values('partner_id', 'sales_rep_id').annotate(amount=Sum('total_amount'))
            .order_by('partner_id', '-amount', 'sales_rep_id'))
    best = {}
    for r in rows:
        best.setdefault(r['partner_id'], (r['sales_rep_id'], r['amount'] or ZERO))
    reps = SalesRep.objects.in_bulk({rep_id for rep_id, _ in best.values()})
    return {pid: (reps[rep_id], amount) for pid, (rep_id, amount) in best.items() if rep_id in reps}


# ---------------------------------------------------------------- the route of one rep
def _check_stop(rep, partner):
    if partner.sales_rep_id != rep.pk:
        raise ValidationError(f'"{partner.name}" مش من عملاء المندوب {rep} — خصّصه له الأول.')
    if not partner.is_active:
        raise ValidationError(f'"{partner.name}" مش نشط — مينفعش يتضاف لخط السير.')


def _weekday(value):
    try:
        wd = int(value)
    except (TypeError, ValueError):
        raise ValidationError('اختار اليوم.')
    if wd not in range(7):
        raise ValidationError('اختار اليوم.')
    return wd


def add_stop(rep, partner, weekday):
    """The customer at the end of ``weekday`` on the rep's route (once per day)."""
    weekday = _weekday(weekday)
    _check_stop(rep, partner)
    with transaction.atomic():
        SalesRep.objects.select_for_update().filter(pk=rep.pk).first()
        if RouteStop.objects.filter(rep=rep, weekday=weekday, partner=partner).exists():
            raise ValidationError(f'"{partner.name}" موجود في اليوم ده بالفعل.')
        last = RouteStop.objects.filter(rep=rep, weekday=weekday).aggregate(m=Max('sequence'))['m'] or 0
        return RouteStop.objects.create(rep=rep, partner=partner, weekday=weekday, sequence=last + 1)


def remove_stop(stop):
    stop.delete()


def _renumber(rep, weekday, ordered):
    for i, s in enumerate(ordered, start=1):
        if s.sequence != i:
            s.sequence = i
    RouteStop.objects.bulk_update(ordered, ['sequence'])


def move_stop(stop, direction):
    """Up (-1) or down (+1) one place in its day."""
    with transaction.atomic():
        day = list(RouteStop.objects.select_for_update().filter(rep_id=stop.rep_id, weekday=stop.weekday)
                   .order_by('sequence', 'id'))
        i = next(k for k, s in enumerate(day) if s.pk == stop.pk)
        j = i + (-1 if int(direction) < 0 else 1)
        if 0 <= j < len(day):
            day[i], day[j] = day[j], day[i]
        _renumber(stop.rep_id, stop.weekday, day)


def set_position(stop, position):
    """Put the stop at ``position`` (1 = first) of its day."""
    try:
        position = int(position)
    except (TypeError, ValueError):
        raise ValidationError('رقم الترتيب لازم يكون رقم.')
    with transaction.atomic():
        day = [s for s in RouteStop.objects.select_for_update().filter(rep_id=stop.rep_id, weekday=stop.weekday)
               .order_by('sequence', 'id') if s.pk != stop.pk]
        position = max(1, min(position, len(day) + 1))
        day.insert(position - 1, RouteStop.objects.get(pk=stop.pk))
        _renumber(stop.rep_id, stop.weekday, day)


def copy_day(rep, from_weekday, to_weekday):
    """«نسخ يوم ليوم»: the customers of one day added at the end of another (the ones already there are kept)."""
    src, dst = _weekday(from_weekday), _weekday(to_weekday)
    if src == dst:
        raise ValidationError('اختار يومين مختلفين.')
    with transaction.atomic():
        SalesRep.objects.select_for_update().filter(pk=rep.pk).first()
        have = set(RouteStop.objects.filter(rep=rep, weekday=dst).values_list('partner_id', flat=True))
        last = RouteStop.objects.filter(rep=rep, weekday=dst).aggregate(m=Max('sequence'))['m'] or 0
        new = []
        for s in RouteStop.objects.filter(rep=rep, weekday=src).select_related('partner').order_by('sequence', 'id'):
            if s.partner_id in have or s.partner.sales_rep_id != rep.pk or not s.partner.is_active:
                continue
            last += 1
            new.append(RouteStop(rep=rep, partner_id=s.partner_id, weekday=dst, sequence=last))
        RouteStop.objects.bulk_create(new)
    return len(new)


def route_days(rep):
    """[{weekday, name, stops}] for the 7 days, stops in order (one query)."""
    stops = list(RouteStop.objects.filter(rep=rep).select_related('partner').order_by('weekday', 'sequence', 'id'))
    return [{'weekday': wd, 'name': name, 'stops': [s for s in stops if s.weekday == wd]}
            for wd, name in RouteStop.WEEKDAY_CHOICES]


def customers_off_route(rep):
    """The rep's customers on no day of his route."""
    from apps.tenant.partners.models import Partner
    return (Partner.objects.filter(sales_rep=rep, is_active=True)
            .exclude(pk__in=RouteStop.objects.filter(rep=rep).values('partner_id')).order_by('name'))


def assignment_rows(qs):
    """Customers with their rep, filtered by the screen (rep / 'none' / city / search) — select_related, no N+1."""
    return qs.select_related('sales_rep__employee__user').order_by('name')


def filter_customers(qs, rep=None, city='', q=''):
    if rep == 'none':
        qs = qs.filter(sales_rep__isnull=True)
    elif rep:
        qs = qs.filter(sales_rep_id=rep)
    if city:
        qs = qs.filter(eta_region_city__icontains=city)
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(mobile__icontains=q) | Q(phone__icontains=q))
    return qs


# ---------------------------------------------------------------- زيارات النهارده (the rep app)
SOLD, COLLECTED, NOT_VISITED = 'SOLD', 'COLLECTED', 'NOT_VISITED'


def touched_partner_ids(rep, date):
    """(sold, collected): the customers the rep sold to (posted SALE, not a shortage invoice) and collected from
    (posted receipt in his cash box) on ``date`` — two queries."""
    from apps.tenant.accounting.models import Voucher
    sold = set(Invoice.objects.filter(sales_rep=rep, status=Invoice.POSTED, invoice_type=Invoice.SALE, date=date,
                                      partner__isnull=False)
               .exclude(partner__is_rep_shortage=True).values_list('partner_id', flat=True))
    collected = set(Voucher.objects.filter(voucher_type=Voucher.RECEIPT, status=Voucher.POSTED, date=date,
                                           treasury_id=rep.treasury_id, partner__isnull=False)
                    .values_list('partner_id', flat=True)) if rep.treasury_id else set()
    return sold, collected


def visit_status(rep, date, partners, touched=None):
    """{partner_id: {'sold', 'collected', 'visit' (RepVisit|None), 'status', 'label'}} for ``partners`` on ``date``.
    Computed when shown, never stored: «اتباع» = a posted sale of the rep to him that day (not a shortage invoice),
    «اتحصّل» = a posted receipt from him in the rep's cash box that day (both may be true); else the reason of a
    RepVisit, else «ما اتزارش». A fixed number of queries (3) whatever the number of customers."""
    from .models import RepVisit
    ids = [p.pk if hasattr(p, 'pk') else p for p in partners]
    sold, collected = touched if touched is not None else touched_partner_ids(rep, date)
    visits = {v.partner_id: v for v in RepVisit.objects.filter(rep=rep, date=date, partner_id__in=ids)}
    out = {}
    for pid in ids:
        s, c, v = pid in sold, pid in collected, visits.get(pid)
        if s or c:
            status = SOLD if s else COLLECTED
            label = 'اتباع واتحصّل' if s and c else ('اتباع' if s else 'اتحصّل')
        elif v is not None:
            status, label = v.reason, v.get_reason_display()
        else:
            status, label = NOT_VISITED, 'ما اتزارش'
        out[pid] = {'sold': s, 'collected': c, 'visit': v, 'status': status, 'label': label}
    return out


def record_no_sale(rep, partner, date, reason, note='', user=None):
    """«مفيش بيع»: the reason of a visit with no sale and no collection (once per day; that day it can be changed)."""
    from .models import RepVisit
    note = (note or '').strip()[:255]
    if reason not in dict(RepVisit.REASON_CHOICES):
        raise ValidationError('اختار السبب.')
    if reason == RepVisit.OTHER and not note:
        raise ValidationError('«سبب تاني» لازم تكتب ملاحظة.')
    if partner is None or partner.rep_assignment_error():
        raise ValidationError('اختار العميل.')
    visit, _ = RepVisit.objects.update_or_create(rep=rep, partner=partner, date=date,
                                                 defaults={'reason': reason, 'note': note, 'created_by': user})
    return visit


def todays_visits(rep, date, open_rows=None):
    """The page «زيارات النهارده»: today's route in order and, below, the customers sold to / collected from today
    who are not on it — each with his status and what he owes on the rep's invoices (rep_open_rows, the source of
    «مستحق التحصيل»). A fixed number of queries."""
    from apps.tenant.partners.models import Partner
    from .rep_services import rep_open_rows
    stops = list(RouteStop.objects.filter(rep=rep, weekday=route_weekday(date)).select_related('partner')
                 .order_by('sequence', 'id'))
    route_ids = [s.partner_id for s in stops]
    sold, collected = touched_partner_ids(rep, date)
    off_ids = (sold | collected) - set(route_ids)
    off = list(Partner.objects.filter(pk__in=off_ids).order_by('name')) if off_ids else []
    status = visit_status(rep, date, route_ids + [p.pk for p in off], touched=(sold, collected))
    owed = {}
    for row in (open_rows if open_rows is not None else rep_open_rows([rep]))[rep.pk]:   # reuse rows already read
        owed[row['partner'].pk] = owed.get(row['partner'].pk, ZERO) + row['outstanding']
    planned = [{'partner': s.partner, 'stop': s, **status[s.partner_id], 'owed': owed.get(s.partner_id, ZERO)}
               for s in stops]
    outside = [{'partner': p, **status[p.pk], 'owed': owed.get(p.pk, ZERO)} for p in off]
    done = sum(1 for r in planned if r['status'] != NOT_VISITED)
    return {'planned': planned, 'outside': outside, 'done': done, 'total': len(planned),
            'weekday_name': dict(RouteStop.WEEKDAY_CHOICES)[route_weekday(date)]}
