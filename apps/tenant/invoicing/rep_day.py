"""
قفل يوم المندوب.

    OPEN     made by itself with the rep's first operation of the date (gate → get_or_open_day)
    CLOSING  the rep pressed «إنهاء اليوم» (end_day): nothing more is sold, returned, collected or cancelled that
             day — a supervisor may return it open (return_to_open)
    CLOSED   the supervisor counted the van and confirmed (close_rep_day): what is missing became a shortage invoice,
             what is over a stock surplus, the figures are kept in ``summary``

The goods stay in the van and the cash in the rep's box: closing moves neither. Tomorrow's day opens by itself, and a
day never closed is an alert only (unclosed_days). Every change locks the rep's row first, then the day.
The figures of a day come from one place, day_summary — the close, the printed sheet, the list and the rep's «يوميتي».
"""
import datetime
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, DecimalField, F, Max, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.tenant.core.money import money, unit

from . import rep_shortage
from .models import Invoice, LoadingOrder, RepCashHandover, RepDay, RepDayEvent, SalesRep, UnloadingOrder

ZERO = Decimal('0')
VAN, DAMAGED = rep_shortage.VAN, rep_shortage.DAMAGED
IN_CLOSING = 'اليوم في القفل — كلّم المشرف.'
STALE = 'في حركة جديدة بعد ما فتحت الجرد — حدّث الصفحة.'
SURPLUS_REASON = 'ADJ_VAN_SURPLUS'
_MONEY = DecimalField(max_digits=18, decimal_places=2)
_QTY = DecimalField(max_digits=20, decimal_places=4)


class StaleCount(ValidationError):
    """Something moved after the count sheet was shown."""


def _lock_rep(rep_id):
    SalesRep.objects.select_for_update().filter(pk=rep_id).first()
    return SalesRep.objects.select_related('employee__user', 'employee__branch', 'treasury', 'van_warehouse__branch',
                                           'van_damaged_warehouse__branch').get(pk=rep_id)


def _lock_day(day):
    """(rep, day) re-read and locked — the rep first, as every operation of his does."""
    rep = _lock_rep(day.rep_id)
    locked = RepDay.objects.select_for_update().get(pk=day.pk)
    locked.rep = rep
    return rep, locked


def log(day, kind, user=None, note='', invoice=None, adjustment=None):
    return RepDayEvent.objects.create(day=day, kind=kind, note=(note or '')[:500], invoice=invoice,
                                      adjustment=adjustment, created_by=user)


# ---------------------------------------------------------------------------
# The day and its gate
# ---------------------------------------------------------------------------

def get_or_open_day(rep, date=None):
    day, _ = RepDay.objects.get_or_create(rep=rep, date=date or timezone.localdate())
    return day


def gate(rep, date=None):
    """Called inside the transaction of every operation of the rep's app: locks the rep, opens the day if this is its
    first operation, and refuses when the day is being closed or is closed."""
    SalesRep.objects.select_for_update().filter(pk=rep.pk).first()
    day = get_or_open_day(rep, date)
    if day.status == RepDay.CLOSING:
        raise ValidationError(IN_CLOSING)
    if day.status == RepDay.CLOSED:
        raise ValidationError(f'يوم {day.date:%d/%m/%Y} اتقفل — كلّم المشرف.')
    return day


def end_day(rep, date=None, user=None):
    """«إنهاء اليوم»: by the rep, or by the supervisor for a rep who forgot. Today's day may have had no operation;
    an older one must exist."""
    today = timezone.localdate()
    date = date or today
    with transaction.atomic():
        _lock_rep(rep.pk)
        day = get_or_open_day(rep, date) if date == today else RepDay.objects.filter(rep=rep, date=date).first()
        if day is None:
            raise ValidationError('مفيش شغل متسجّل في اليوم ده.')
        if day.status == RepDay.CLOSED:
            raise ValidationError('اليوم ده مقفول.')
        if day.status == RepDay.OPEN:
            day.status = RepDay.CLOSING
            day.save(update_fields=['status'])
            log(day, RepDayEvent.ENDED, user)
    return day


def return_to_open(day, user=None):
    with transaction.atomic():
        _, day = _lock_day(day)
        if day.status != RepDay.CLOSING:
            raise ValidationError('اليوم مش في القفل.')
        day.status = RepDay.OPEN
        day.save(update_fields=['status'])
        log(day, RepDayEvent.RETURNED_OPEN, user)
    return day


def unclosed_days(today=None):
    """Days whose date passed and were never closed — an alert only, they block nothing."""
    return RepDay.objects.filter(date__lt=today or timezone.localdate()).exclude(status=RepDay.CLOSED)


# ---------------------------------------------------------------------------
# The figures
# ---------------------------------------------------------------------------

_FIGURES = {**{k: ZERO for k in ('sales', 'sales_cash', 'sales_credit', 'ret', 'ret_cash', 'cancelled',
                                 'shortage_invoices', 'shortage_cash', 'collected')},
            **{k: 0 for k in ('sales_n', 'customers', 'ret_n', 'cancelled_n', 'shortage_invoices_n', 'collected_n')}}


def _figures(reps, dates):
    """{(rep_id, date): sales / returns / cancellations / collections} of the reps on the dates — two queries."""
    from apps.tenant.accounting.models import Voucher
    normal, posted = ~Q(partner__is_rep_shortage=True), Q(status=Invoice.POSTED)
    sale = posted & normal & Q(invoice_type=Invoice.SALE)
    back = posted & normal & Q(invoice_type=Invoice.RETURN_SALE)
    short = posted & Q(partner__is_rep_shortage=True)
    void = normal & Q(status=Invoice.CANCELLED)

    def total(field, flt):
        return Coalesce(Sum(field, filter=flt), ZERO, output_field=_MONEY)
    owed = rep_shortage.net_amount                   # a shortage less its corrections
    out = {}
    for r in Invoice.objects.filter(
            sales_rep__in=reps, date__in=dates, invoice_type__in=[Invoice.SALE, Invoice.RETURN_SALE],
            status__in=[Invoice.POSTED, Invoice.CANCELLED]).order_by().values('sales_rep_id', 'date').annotate(
            sales=total('total_amount', sale), sales_n=Count('id', filter=sale),
            sales_cash=total('paid_cash', sale), sales_credit=total('paid_credit', sale),
            customers=Count('partner', filter=sale, distinct=True),
            ret=total('total_amount', back), ret_n=Count('id', filter=back),
            ret_cash=total('total_amount', back & Q(payment_type='CASH')),
            cancelled=total('total_amount', void), cancelled_n=Count('id', filter=void),
            shortage_invoices=total(owed('total_amount'), short), shortage_invoices_n=Count('id', filter=short),
            shortage_cash=total(owed('paid_cash'), short)):
        out[(r.pop('sales_rep_id'), r.pop('date'))] = r
    boxes = {rep.treasury_id: rep.pk for rep in reps if rep.treasury_id}
    for r in Voucher.objects.filter(voucher_type=Voucher.RECEIPT, status=Voucher.POSTED, date__in=dates,
                                    treasury_id__in=list(boxes)).order_by().values('treasury_id', 'date').annotate(
            total=Sum('amount'), n=Count('id')):
        out.setdefault((boxes[r['treasury_id']], r['date']), {}).update(collected=r['total'], collected_n=r['n'])
    return out


def day_summary(rep, date):
    """The figures of a rep's day, all from where they are kept: the invoices, the receipts into his box, the
    loading / unloading orders, the hand-overs, the box's ledger balance (cash_balances) and the van's batches.
    Shortage invoices are never sales: their own item. ``van_*`` / ``damaged_*`` are what is there NOW."""
    from .van_services import cash_balance, cash_balances, van_stock
    s = {**_FIGURES, **_figures([rep], [date]).get((rep.pk, date), {})}
    s['ret_credit'], s['net'] = s['ret'] - s['ret_cash'], s['sales'] - s['ret']
    handed = RepCashHandover.objects.filter(rep=rep, date=date).aggregate(
        n=Count('id'), total=Coalesce(Sum('amount'), ZERO, output_field=_MONEY),
        charged=Coalesce(Sum('shortage_charged'), ZERO, output_field=_MONEY))
    s.update(handed_n=handed['n'], handed=handed['total'], handed_charged=handed['charged'])
    s['opening'] = cash_balances([rep], as_of=date - datetime.timedelta(days=1)).get(rep.pk, ZERO)
    s['closing'] = cash_balances([rep], as_of=date).get(rep.pk, ZERO)
    s['cash_now'] = money(cash_balance(rep))
    s['loads'] = list(LoadingOrder.objects.filter(
        rep=rep, status=LoadingOrder.ISSUED, issued_at__date=date, lines__approved_qty__gt=0).order_by('id').values(
        'id', 'number').annotate(
        items=Count('lines__product', distinct=True),
        qty=Coalesce(Sum(F('lines__approved_qty') * F('lines__conversion_factor'), output_field=_QTY), ZERO,
                     output_field=_QTY)))
    s['unloads'] = list(UnloadingOrder.objects.filter(
        rep=rep, status=UnloadingOrder.RECEIVED, received_at__date=date).order_by('id').values('id', 'number').annotate(
        items=Count('lines__product', distinct=True),
        qty=Coalesce(Sum(F('lines__sound_qty') + F('lines__damaged_qty'), output_field=_QTY), ZERO, output_field=_QTY),
        shortage=Coalesce(Sum('lines__shortage_qty'), ZERO, output_field=_QTY)))
    for prefix, warehouse in (('van', rep.van_warehouse), ('damaged', rep.van_damaged_warehouse)):
        stock = van_stock(warehouse)
        s[f'{prefix}_items'], s[f'{prefix}_qty'] = len(stock), sum(stock.values(), ZERO)
    return s


def _plain(value):
    """JSON for RepDay.summary: numbers with a fraction are kept as exact text."""
    if isinstance(value, Decimal):
        return f'{value.normalize():f}' if value else '0'
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def list_rows(days):
    """«يوميات المناديب»: a closed day from what was kept when it was closed, an open one from its figures now."""
    from .van_services import cash_balances
    live = [d for d in days if d.status != RepDay.CLOSED]
    reps = list({d.rep_id: d.rep for d in live}.values())
    dates = {d.date for d in live}
    figures = _figures(reps, dates) if live else {}
    cash = {date: cash_balances(reps, as_of=date) for date in dates}
    out = []
    for d in days:
        s = d.summary if d.status == RepDay.CLOSED else {**figures.get((d.rep_id, d.date), {}),
                                                        'closing': cash[d.date].get(d.rep_id, ZERO)}
        out.append({'day': d, **{k: money(Decimal(str(s.get(k) or 0))) for k in (
            'sales', 'sales_cash', 'sales_credit', 'ret', 'collected', 'shortage', 'surplus', 'closing')}})
    return out


# ---------------------------------------------------------------------------
# The count and the close
# ---------------------------------------------------------------------------

def _stores(rep):
    return [(k, w) for k, w in ((VAN, rep.van_warehouse), (DAMAGED, rep.van_damaged_warehouse)) if w is not None]


def version(rep):
    """Where the rep's work stands: the last movement of his van and its damaged store, his last invoice and
    receipt, and how many were cancelled. Taken with the count sheet and compared at «تأكيد القفل» — a hand-over
    does not change it (the cash is no condition of the close)."""
    from apps.tenant.accounting.models import Voucher
    from apps.tenant.inventory.models import StockMovement
    moved = StockMovement.objects.filter(warehouse__in=[w.pk for _, w in _stores(rep)]).aggregate(m=Max('id'))['m']
    inv = Invoice.objects.filter(sales_rep=rep).aggregate(
        m=Max('id'), c=Count('id', filter=Q(status=Invoice.CANCELLED)))
    rec = Voucher.objects.filter(voucher_type=Voucher.RECEIPT, treasury_id=rep.treasury_id or 0).aggregate(
        m=Max('id'), c=Count('id', filter=Q(status=Voucher.CANCELLED)))
    return '-'.join(str(x or 0) for x in (moved, inv['m'], inv['c'], rec['m'], rec['c']))


def count_sheet(rep):
    """{'version', 'rows': [{source, product, system}]}: the books of the van and of «توالف العربية», apart. The
    version is read FIRST: a movement in between makes it old, never unnoticed."""
    from apps.tenant.inventory.models import Product
    from .van_services import van_stock
    token, rows = version(rep), []
    for source, warehouse in _stores(rep):
        stock = van_stock(warehouse)
        rows += [{'source': source, 'product': p, 'system': stock[p.pk]} for p in Product.objects.filter(
            pk__in=list(stock)).prefetch_related('uoms__uom').order_by('name')]
    return {'version': token, 'rows': rows}


def surplus_reasons():
    """What may explain goods above the books: «زيادة جرد عربية» / «زيادة جرد» and the company's own reasons — not
    the built-in ones of a loss."""
    from apps.tenant.core import reasons
    reasons.system(SURPLUS_REASON)
    losses = {code for code, _, _ in reasons.DEFAULTS} - {SURPLUS_REASON, 'ADJ_SURPLUS'}
    return [r for r in reasons.choices(reasons.STOCK_ADJ) if r.code not in losses]


def _counted(rep, sheet, counts):
    """The sheet with what was counted: ``counts`` {(source, product_id): {'actual', 'reason'}} — a row not given is
    as in the books; a product the books do not have in that store is added."""
    from apps.tenant.inventory.models import Product
    from .van_services import _dec
    rows = [dict(r) for r in sheet['rows']]
    known = {(r['source'], r['product'].pk) for r in rows}
    sources = {k for k, _ in _stores(rep)}
    extra = [key for key in counts if key not in known]
    products = Product.objects.in_bulk([pid for _, pid in extra])
    for source, pid in extra:
        p = products.get(pid)
        if source not in sources or p is None or not p.is_active or p.product_type in ('SERVICE', 'SERIALIZED'):
            raise ValidationError('صنف في الجرد مينفعش يتسجّل في العربية.')
        rows.append({'source': source, 'product': p, 'system': ZERO})
    allowed = {str(r.pk): r for r in surplus_reasons()}
    for r in rows:
        given = counts.get((r['source'], r['product'].pk))
        r['reason'] = None
        if given is None:
            r['actual'] = r['system']
        else:
            if str(given.get('actual') if given.get('actual') is not None else '').strip() == '':
                raise ValidationError(f'"{r["product"].name}": اكتب الكمية الفعلية (صفر لو مفيش).')
            r['actual'] = unit(_dec(given['actual'], r['product'].name))
        r['diff'] = r['actual'] - r['system']
        if r['diff'] > 0:
            r['reason'] = allowed.get(str(given.get('reason') or ''))
            if r['reason'] is None:
                raise ValidationError(f'"{r["product"].name}": اختار سبب الزيادة — مفيش زيادة من غير سبب.')
    return rows


def _settled_by(rep, rows):
    """The open unloading shortages («فرق تفريغ») this count settles: of the products short in the van, as far as
    what is missing covers them — the same goods are not shown as open any more."""
    left = {r['product'].pk: -r['diff'] for r in rows}
    ids = []
    for line in rep_shortage.open_shortages(rep, list(left)):
        if line.shortage_qty <= left[line.product_id]:
            left[line.product_id] -= line.shortage_qty
            ids.append(line.pk)
    return ids


def close_rep_day(day, counts, seen_version, user=None):
    """«تأكيد القفل»: the count against the books. Missing goods become a shortage invoice per store
    (create_shortage_invoice, at the normal sale price), extra goods a stock surplus per store at cost with its
    reason; both are dated today. All or nothing."""
    from apps.tenant.inventory.adjustment_services import surplus_adjustment
    from apps.tenant.inventory.stock_value import stock_operation
    from .van_services import rep_name
    try:
        with transaction.atomic(), stock_operation(reference=f'rep day close #{day.pk}'):
            rep, day = _lock_day(day)
            if day.status == RepDay.CLOSED:
                raise ValidationError('اليوم ده اتقفل قبل كده.')
            if day.status != RepDay.CLOSING:
                raise ValidationError('اليوم لسه مفتوح — ابدأ القفل الأول عشان المندوب يقف.')
            sheet = count_sheet(rep)
            if seen_version != sheet['version']:
                raise StaleCount(STALE)
            rows = _counted(rep, sheet, counts)
            shortage = surplus = ZERO
            for source, warehouse in _stores(rep):
                mine = [r for r in rows if r['source'] == source]
                short, over = [r for r in mine if r['diff'] < 0], [r for r in mine if r['diff'] > 0]
                if short:
                    inv = rep_shortage.create_shortage_invoice(
                        rep, source, [{'product_id': r['product'].pk, 'qty': -r['diff']} for r in short], user,
                        unloading_line_ids=_settled_by(rep, short) if source == VAN else ())
                    shortage += inv.total_amount
                    log(day, RepDayEvent.SHORTAGE_INVOICE, user, f'{inv.notes} — يوم {day.date:%d/%m/%Y}', invoice=inv)
                if over:
                    adj = surplus_adjustment(
                        warehouse, [(r['product'], r['diff'], r['reason']) for r in over],
                        f'زيادة جرد {rep_shortage.SOURCES[source]} — {rep_name(rep)} — يوم {day.date:%d/%m/%Y}', user)
                    surplus += sum((ln.quantity * ln.unit_cost for ln in adj.lines.all()), ZERO)
                    log(day, RepDayEvent.SURPLUS_ADJUSTMENT, user, adj.reason, adjustment=adj)
            day.summary = _plain({
                **day_summary(rep, day.date), 'shortage': money(shortage), 'surplus': money(surplus),
                'count': [{'source': r['source'], 'product_id': r['product'].pk, 'name': r['product'].name,
                           'barcode': r['product'].barcode or '', 'unit': r['product'].pos_unit_name,
                           'system': r['system'], 'actual': r['actual'], 'diff': r['diff'],
                           'reason': r['reason'].name if r['reason'] else ''} for r in rows]})
            day.status, day.closed_by, day.closed_at = RepDay.CLOSED, user, timezone.now()
            day.save()
            log(day, RepDayEvent.CLOSED, user)
    except ValueError as e:
        raise ValidationError(str(e))
    return day


# ---------------------------------------------------------------------------
# After the close
# ---------------------------------------------------------------------------

def live_documents(day):
    """The documents the close made that still stand: they are cancelled (a shortage invoice may be corrected whole)
    before the day is opened again."""
    from apps.tenant.inventory.models import StockAdjustment
    return [e for e in day.events.select_related('invoice', 'adjustment')
            if (e.kind == RepDayEvent.SHORTAGE_INVOICE and e.invoice.status == Invoice.POSTED
                and e.invoice.lines.filter(quantity__gt=F('returned_quantity')).exists())
            or (e.kind == RepDayEvent.SURPLUS_ADJUSTMENT and e.adjustment.status == StockAdjustment.POSTED)]


def reopen_day(day, reason, user=None):
    from .van_services import _reason
    reason = _reason(reason)
    with transaction.atomic():
        _, day = _lock_day(day)
        if day.status != RepDay.CLOSED:
            raise ValidationError('اليوم مش مقفول.')
        left = [f'فاتورة العجز {e.invoice.invoice_number}' if e.invoice_id else f'تسوية الزيادة #{e.adjustment_id}'
                for e in live_documents(day)]
        if left:
            raise ValidationError('الغي الأول المستندات اللي اتعملت من القفل (فاتورة العجز ينفع تتصحّح بالكامل): '
                                  + '، '.join(left) + '.')
        day.status, day.close_reason, day.closed_by, day.closed_at = RepDay.OPEN, reason, None, None
        day.save(update_fields=['status', 'close_reason', 'closed_by', 'closed_at'])
        log(day, RepDayEvent.REOPENED, user, reason)
    return day


def cancel_surplus(day, adjustment_id, reason, user=None):
    """Cancel a surplus the close made (the goods leave from its own batches), so the day can be opened again."""
    from apps.tenant.inventory.adjustment_services import cancel_surplus as cancel
    from apps.tenant.inventory.stock_value import stock_operation
    from .van_services import _reason
    reason = _reason(reason)
    event = day.events.filter(kind=RepDayEvent.SURPLUS_ADJUSTMENT, adjustment_id=adjustment_id).select_related(
        'adjustment').first()
    if event is None:
        raise ValidationError('التسوية دي مش من قفل اليوم ده.')
    try:
        with transaction.atomic(), stock_operation(reference=f'cancel adjustment #{event.adjustment_id}'):
            _, day = _lock_day(day)
            adj = cancel(event.adjustment, user, reason)
            log(day, RepDayEvent.AFTER_CLOSE, user, f'إلغاء تسوية الزيادة #{adj.pk}: {reason}', adjustment=adj)
    except ValueError as e:
        raise ValidationError(str(e))
    return adj


def lock_invoice_rep(invoice):
    """Before an invoice of a rep is cancelled: his row first, as a close in progress holds it."""
    if invoice.sales_rep_id:
        SalesRep.objects.select_for_update().filter(pk=invoice.sales_rep_id).first()


def _after_close(days, user, note, invoice=None):
    for day in days.filter(status=RepDay.CLOSED):
        log(day, RepDayEvent.AFTER_CLOSE, user, note, invoice=invoice)


def invoice_changed(invoice, what, user=None):
    """«تعديل بعد القفل»: a posted invoice of a closed day was cancelled (or its payment changed) at the office. A
    shortage invoice a close made belongs to the day it closed, whatever its own date."""
    if not invoice.sales_rep_id or invoice.invoice_type not in (Invoice.SALE, Invoice.RETURN_SALE):
        return
    if invoice.invoice_type == Invoice.RETURN_SALE and rep_shortage.is_shortage(invoice):
        day = rep_shortage.shortage_day(invoice)
        _after_close(RepDay.objects.filter(pk=day.pk if day else None), user,
                     f'{what} تصحيح العجز {invoice.invoice_number} بمبلغ {invoice.total_amount:.2f}', invoice)
        return
    made_by = RepDay.objects.filter(pk__in=RepDayEvent.objects.filter(
        kind=RepDayEvent.SHORTAGE_INVOICE, invoice=invoice).values('day_id'))
    by_close = made_by.exists()
    days = made_by if by_close else RepDay.objects.filter(rep=invoice.sales_rep_id, date=invoice.date)
    kind = 'فاتورة العجز' if by_close else 'المرتجع' if invoice.invoice_type == Invoice.RETURN_SALE else 'الفاتورة'
    _after_close(days, user, f'{what} {kind} {invoice.invoice_number} بمبلغ {invoice.total_amount:.2f}', invoice)


def receipt_cancelled(voucher, user=None):
    if voucher.treasury_id:
        _after_close(RepDay.objects.filter(rep__treasury=voucher.treasury_id, date=voucher.date), user,
                     f'إلغاء سند التحصيل {voucher.voucher_number} بمبلغ {voucher.amount:.2f}')
