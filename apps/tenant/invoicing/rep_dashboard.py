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


def rep_dashboard(reps, date):
    """{'cards': [...], 'totals': {...}} for ``reps`` on ``date``. Each card: rep, planned / visited, sales
    (count, cash, credit — shortage invoices left out), collected, cash in hand, credit (limit / used / available /
    percent) and its overdue part, pending loading / unloading orders, and the time of the last activity of the day
    (an invoice, a receipt or a «مفيش بيع»)."""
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
    cash = cash_balances(reps)
    open_rows = rep_open_rows(reps)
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
        })
    return {'cards': cards, 'totals': _totals(cards)}


def _totals(cards):
    keys = ('planned', 'visited', 'sales_n', 'sales_cash', 'sales_credit', 'collected', 'cash', 'credit_used',
            'overdue', 'pending_loading', 'pending_unloading')
    return {k: sum((c[k] for c in cards), ZERO if k not in ('planned', 'visited', 'sales_n', 'pending_loading',
                                                             'pending_unloading') else 0) for k in keys}
