"""
لوحة المناديب (للمشرف): one card per rep for a day, every figure computed for ALL the reps at once — a fixed number of
queries whatever their number (no todays_visits / cash_balance per rep). The rules are the ones of the other screens:
visits by status_of (the visits report), credit by rep_credit_exposure / rep_open_rows, cash by cash_balances.
The POS and the shop have nothing to do with it.
"""
from decimal import Decimal

from django.db.models import Count, DecimalField, Max, Q, Sum, Value
from django.db.models.functions import Coalesce

from apps.tenant.core.money import money

from .models import Invoice, LoadingOrder, RepVisit, UnloadingOrder

ZERO = Decimal('0')
MONEY = DecimalField(max_digits=18, decimal_places=2)


def _sum(field, **filters):
    return Coalesce(Sum(field, filter=Q(**filters) if filters else None), Value(ZERO), output_field=MONEY)


def rep_dashboard(reps, date, now=None, alerts_only=False):
    """{'cards': [...], 'totals': {...}} for ``reps`` on ``date``. Each card: rep, planned / visited, sales
    (count, cash, credit — shortage invoices left out), collected, cash in hand, credit (limit / used / available /
    percent) and its overdue part, pending loading / unloading orders, and the time of the last activity of the day
    (an invoice, a receipt or a «مفيش بيع»), and its alerts (card_alerts). ``alerts_only``: the cards with an alert.
    ``now`` (local, aware) is for the time-based alerts — they are given for today only."""
    from django.utils import timezone
    from apps.tenant.core.models import SystemSetting
    now = timezone.localtime(now) if now is not None else timezone.localtime()
    settings = SystemSetting.get_settings()
    from apps.tenant.accounting.models import Voucher
    from .rep_services import rep_credit_exposure, rep_open_rows
    from .route_services import rep_visits_report
    from .van_services import cash_balances

    reps = list(reps)
    if not reps:
        return {'cards': [], 'totals': _totals([])}
    ids = [r.pk for r in reps]
    visits = {row['rep'].pk: row for row in rep_visits_report(reps, date, date)}
    sales = {r['sales_rep_id']: r for r in (
        Invoice.objects.filter(sales_rep_id__in=ids, status=Invoice.POSTED, invoice_type=Invoice.SALE, date=date)
        .exclude(partner__is_rep_shortage=True).order_by().values('sales_rep_id')
        .annotate(n=Count('id'), cash=_sum('paid_cash'), credit=_sum('paid_credit'), last=Max('created_at')))}
    rep_of_box = {r.treasury_id: r.pk for r in reps if r.treasury_id}
    collected = {}
    for row in (Voucher.objects.filter(voucher_type=Voucher.RECEIPT, status=Voucher.POSTED, date=date,
                                       treasury_id__in=list(rep_of_box))
                .order_by().values('treasury_id').annotate(total=_sum('amount'), last=Max('created_at'))):
        collected[rep_of_box[row['treasury_id']]] = row
    no_sale_last = dict(RepVisit.objects.filter(rep_id__in=ids, date=date).order_by().values('rep_id')
                        .annotate(last=Max('created_at')).values_list('rep_id', 'last'))
    past = date < now.date()
    cash = cash_balances(reps, as_of=date if past else None)          # a past day: at the end of it
    open_rows = rep_open_rows(reps, as_of=date if past else None)     # a past day: credit at the end of it
    exposure = rep_credit_exposure(reps, open_rows=open_rows)
    loading = dict(LoadingOrder.objects.filter(rep_id__in=ids, status__in=[LoadingOrder.PENDING, LoadingOrder.APPROVED])
                   .order_by().values('rep_id').annotate(n=Count('id')).values_list('rep_id', 'n'))
    unloading = dict(UnloadingOrder.objects.filter(rep_id__in=ids, status=UnloadingOrder.PENDING)
                     .order_by().values('rep_id').annotate(n=Count('id')).values_list('rep_id', 'n'))

    cards = []
    for rep in reps:
        v, s, c, e = visits[rep.pk], sales.get(rep.pk) or {}, collected.get(rep.pk) or {}, exposure[rep.pk]
        times = [t for t in (s.get('last'), c.get('last'), no_sale_last.get(rep.pk)) if t]
        pct = None
        if e['limit'] is not None:
            pct = Decimal('100') if e['limit'] <= 0 else (e['used'] * 100 / e['limit']).quantize(Decimal('1'))
        cards.append({
            'rep': rep, 'planned': v['planned'], 'visited': v['visited'],
            'sales_n': s.get('n') or 0, 'sales_cash': money(s.get('cash') or ZERO),
            'sales_credit': money(s.get('credit') or ZERO), 'collected': money(c.get('total') or ZERO),
            'cash': cash.get(rep.pk, ZERO), 'credit_limit': e['limit'], 'credit_used': e['used'],
            'credit_available': e['available'], 'credit_pct': pct,
            'overdue': money(sum((r['outstanding'] for r in open_rows[rep.pk] if r['days_overdue'] > 0), ZERO)),
            'pending_loading': loading.get(rep.pk, 0), 'pending_unloading': unloading.get(rep.pk, 0),
            'last_activity': max(times) if times else None,
            'oldest_late': max((r['days_overdue'] for r in open_rows[rep.pk]), default=0),
        })
    for card in cards:
        card['alerts'] = card_alerts(card, settings, now, is_today=(date == now.date()))
    totals = _totals(cards)
    if alerts_only:
        cards = [c for c in cards if c['alerts']]
    return {'cards': cards, 'totals': totals, 'with_alerts': sum(1 for c in cards if c['alerts'])}


def card_alerts(card, settings, now, is_today=True):
    """[{code, level, text}] of one card. Every threshold is a setting (0 = off). The time-based ones (no activity,
    visits behind) are for today only, inside the working hours."""
    import datetime
    alerts = []
    cash_limit = Decimal(str(getattr(settings, 'rep_cash_alert_amount', 0) or 0))
    if cash_limit > 0 and card['cash'] > cash_limit:
        alerts.append({'code': 'cash', 'level': 'red', 'text': f'فلوس كتير معاه: {card["cash"]:,.2f}'})
    if card['credit_limit'] is not None and card['credit_limit'] > 0 and card['credit_pct'] >= 90:
        alerts.append({'code': 'credit', 'level': 'yellow', 'text': f'الآجل قرّب يخلص: {card["credit_pct"]}%'})
    block = int(getattr(settings, 'credit_overdue_block_days', 0) or 0)
    if block > 0 and card['oldest_late'] > block:
        alerts.append({'code': 'late', 'level': 'red', 'text': f'عنده عميل متأخر {card["oldest_late"]} يوم'})
    if not is_today:
        return alerts
    start = int(getattr(settings, 'rep_work_start_hour', 9))
    end = int(getattr(settings, 'rep_work_end_hour', 17))
    day_start = now.replace(hour=start, minute=0, second=0, microsecond=0)
    working = start <= now.hour < end
    idle = int(getattr(settings, 'rep_idle_alert_minutes', 0) or 0)
    if idle > 0 and working:
        since = max(card['last_activity'], day_start) if card['last_activity'] else day_start
        if now - since > datetime.timedelta(minutes=idle):
            minutes = int((now - since).total_seconds() // 60)
            alerts.append({'code': 'idle', 'level': 'yellow', 'text': f'مفيش حركة من {minutes} دقيقة'})
    half = day_start + (now.replace(hour=min(end, 23), minute=0, second=0, microsecond=0) - day_start) / 2
    if end > start and now >= half and card['planned'] and card['visited'] * 2 < card['planned']:
        alerts.append({'code': 'visits', 'level': 'yellow',
                       'text': f'الزيارات متأخرة: {card["visited"]} من {card["planned"]} بعد نص اليوم'})
    return alerts


def _totals(cards):
    keys = ('planned', 'visited', 'sales_n', 'sales_cash', 'sales_credit', 'collected', 'cash', 'credit_used',
            'overdue', 'pending_loading', 'pending_unloading')
    return {k: sum((c[k] for c in cards), ZERO if k not in ('planned', 'visited', 'sales_n', 'pending_loading',
                                                             'pending_unloading') else 0) for k in keys}


def as_json(data):
    """The cards and totals for the auto-refresh endpoint (numbers as strings, times as HH:MM)."""
    def plain(v):
        if isinstance(v, Decimal):
            return str(v)
        if hasattr(v, 'strftime'):
            from django.utils import timezone
            return timezone.localtime(v).strftime('%H:%M')
        return v
    cards = []
    for c in data['cards']:
        row = {k: plain(v) for k, v in c.items() if k != 'rep'}
        row['rep_id'], row['rep'] = c['rep'].pk, str(c['rep'])
        cards.append(row)
    return {'cards': cards, 'totals': {k: plain(v) for k, v in data['totals'].items()},
            'with_alerts': data.get('with_alerts', 0)}
