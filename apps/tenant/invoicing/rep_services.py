"""
مناديب المبيعات: أداء الشهر (صافي المبيعات، التارجت، العمولة) واعتماد العمولة.
Net sales = posted sales - posted sales returns tagged with the rep, summed by the database
for all reps at once. An approved commission is added to the rep's payroll of that month.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import Case, Count, DecimalField, F, Q, Sum, Value, When
from django.db.models.functions import Coalesce

from .models import Invoice, RepCommission, SalesRep
from apps.tenant.core.money import money

ZERO = Decimal('0')
MONEY = DecimalField(max_digits=18, decimal_places=2)


def rep_credit_exposure(reps, open_rows=None):
    """{rep_id: {'limit', 'used', 'available'}} for a list of reps at once.

    used = what the rep's posted credit sales still owe: open_invoices() of every customer the reps sold to on
    credit, keeping the rows whose invoice is the rep's — returns and settled receipts already taken off (a collection
    not settled yet is not: rep_unsettled_collections shows it beside). available = max(limit - used, 0); None when
    the rep has no limit. A fixed number of queries whatever the number of reps or customers (rep shortage invoices are cash, so
    they never count)."""
    reps = list(reps)
    if not reps:
        return {}
    open_rows = open_rows if open_rows is not None else rep_open_rows(reps)   # rows already read: reuse them
    out = {}
    for rep in reps:
        limit = money(rep.credit_limit) if rep.credit_limit is not None else None
        u = money(sum((r['outstanding'] for r in open_rows[rep.pk]), ZERO))
        out[rep.pk] = {'limit': limit, 'used': u,
                       'available': None if limit is None else money(max(limit - u, ZERO))}
    return out


def rep_open_rows(reps, as_of=None):
    """{rep_id: [open_invoices() rows of the rep's credit sales still owed]} — ONE open_invoices() call for all the
    customers the reps sold to on credit (returns and settled receipts already taken off). Each row also carries 'partner'. The one source of «what the rep's credit
    sales still owe»: the credit limit, «مستحق التحصيل» and the reps' aging all read it."""
    from apps.tenant.accounting.allocation_services import open_invoices
    from apps.tenant.partners.models import Partner
    ids = [r.pk for r in reps]
    out = {i: [] for i in ids}
    if not ids:
        return out
    on_credit = (Invoice.objects.filter(status=Invoice.POSTED, invoice_type=Invoice.SALE, sales_rep_id__in=ids)
                 .filter(Q(payment_type=Invoice.CREDIT) | Q(payment_type=Invoice.SPLIT, paid_credit__gt=0)))
    customers = Partner.objects.filter(pk__in=on_credit.values('partner_id'))
    for data in open_invoices(customers, 'SALE', as_of=as_of).values():
        for row in data['rows']:
            rep_id = row['invoice'].sales_rep_id
            if rep_id in out and row['outstanding'] > 0:
                row['partner'] = data['partner']
                out[rep_id].append(row)
    return out


def rep_unsettled_collections(reps, as_of=None):
    """«تحصيلات مستنية تسوية»: {rep_id: {'total', 'customers': {partner_id: amount}}} — what is still «تحت الحساب» of
    the receipts in each rep's cash box. Shown beside what a customer owes, so that the rep does not collect twice, and
    to the supervisor, so that the accountant knows there is something to settle. One query for all the reps."""
    from apps.tenant.accounting.allocation_services import unallocated_sources
    reps = list(reps)
    out = {r.pk: {'total': ZERO, 'customers': {}} for r in reps}
    rep_of_box = {r.treasury_id: r.pk for r in reps if r.treasury_id}
    if not rep_of_box:
        return out
    for s in unallocated_sources('SALE', as_of=as_of, treasury_ids=list(rep_of_box)):
        mine = out[rep_of_box[s['source'].treasury_id]]
        mine['total'] += s['unallocated']
        mine['customers'][s['partner_id']] = mine['customers'].get(s['partner_id'], ZERO) + s['unallocated']
    return out


def rep_receivables(rep, open_rows=None, unsettled=None):
    """«مستحق التحصيل»: per customer of the rep — open total, overdue part, oldest delay (days) — most overdue first,
    and the totals; beside it his «تحصيلات مستنية تسوية» of that customer (on_account). From rep_open_rows and
    rep_unsettled_collections (pass ``open_rows`` / ``unsettled`` to reuse them)."""
    waiting = (unsettled if unsettled is not None else rep_unsettled_collections([rep]))[rep.pk]
    by_customer = {}
    rows = open_rows if open_rows is not None else rep_open_rows([rep])
    for row in rows[rep.pk]:
        c = by_customer.setdefault(row['partner'].pk, {'partner': row['partner'], 'total': ZERO, 'overdue': ZERO,
                                                       'days': 0, 'invoices': 0})
        c['total'] += row['outstanding']
        c['invoices'] += 1
        if row['days_overdue'] > 0:
            c['overdue'] += row['outstanding']
            c['days'] = max(c['days'], row['days_overdue'])
    rows = sorted(by_customer.values(), key=lambda c: (-c['days'], -c['overdue'], -c['total'], c['partner'].name))
    for c in rows:
        c['total'], c['overdue'] = money(c['total']), money(c['overdue'])
        c['on_account'] = waiting['customers'].get(c['partner'].pk, ZERO)
    return {'rows': rows, 'on_account': waiting['total'], 'total': money(sum((c['total'] for c in rows), ZERO)),
            'overdue': money(sum((c['overdue'] for c in rows), ZERO))}


def rep_aging(reps):
    """أعمار ديون المناديب: per rep, what his credit sales still owe split on AGE_BUCKETS (days past the due date;
    not yet due counts in the first bucket), with the detail per customer. From rep_open_rows (one open_invoices
    call), so the buckets of a rep always add up to his «used» of rep_credit_exposure."""
    from apps.tenant.accounting.allocation_services import AGE_BUCKETS
    reps = list(reps)
    open_rows = rep_open_rows(reps)

    def bucket(days):
        for i, (lo, hi, _) in enumerate(AGE_BUCKETS):
            if days >= lo and (hi is None or days <= hi):
                return i
        return 0

    result = []
    for rep in reps:
        rep_b = [ZERO] * len(AGE_BUCKETS)
        customers = {}
        for row in open_rows[rep.pk]:
            i = bucket(row['days_overdue'])
            rep_b[i] += row['outstanding']
            c = customers.setdefault(row['partner'].pk, {'partner': row['partner'],
                                                         'buckets': [ZERO] * len(AGE_BUCKETS), 'oldest': 0})
            c['buckets'][i] += row['outstanding']
            c['oldest'] = max(c['oldest'], row['days_overdue'])
        detail = []
        for c in customers.values():
            c['buckets'] = [money(x) for x in c['buckets']]
            c['total'] = money(sum(c['buckets'], ZERO))
            detail.append(c)
        detail.sort(key=lambda c: (-c['oldest'], -c['total'], c['partner'].name))
        rep_b = [money(x) for x in rep_b]
        result.append({'rep': rep, 'buckets': rep_b, 'total': money(sum(rep_b, ZERO)), 'customers': detail})
    result.sort(key=lambda r: (-r['total'], str(r['rep'])))
    return result


def credit_part(invoice):
    """The part of a sale left on credit: the whole total for CREDIT, paid_credit for SPLIT, 0 otherwise."""
    if invoice.payment_type == Invoice.CREDIT:
        return money(invoice.total_amount or ZERO)
    if invoice.payment_type == Invoice.SPLIT:
        return money(invoice.paid_credit or ZERO)
    return ZERO


def check_rep_credit(rep, new_credit):
    """Refuse a sale whose credit part would take the rep's open credit sales past his limit. Locks the rep's
    row first (inside the caller's transaction): two credit sales of one rep at the same moment are counted one
    after the other, never both against the same room. No limit, or nothing on credit: nothing to check."""
    new_credit = money(new_credit or ZERO)
    if new_credit <= 0:
        return
    rep = SalesRep.objects.select_for_update().get(pk=rep.pk)          # the lock, and the limit as it is now
    if rep.credit_limit is None:
        return
    e = rep_credit_exposure([rep])[rep.pk]
    if e['used'] + new_credit > e['limit']:
        waiting = rep_unsettled_collections([rep])[rep.pk]['total']
        raise ValidationError(f'حد الآجل {e["limit"]:,.2f} — المستخدم {e["used"]:,.2f} — المتاح '
                              f'{e["available"]:,.2f}. ' + (f'فيه تحصيلات مستنية تسوية {waiting:,.2f} — كلّم الحسابات تسوّيها.'
                                                            if waiting > 0 else 'حصّل من العملاء الأول.'))


def rep_for_user(user):
    emp = getattr(user, 'employee_profile', None) if getattr(user, 'is_authenticated', False) else None
    if emp is None:
        return None
    return SalesRep.objects.filter(employee=emp, is_active=True).first()


def month_performance(reps, year, month):
    reps = list(reps)
    rows = {r['sales_rep']: r for r in Invoice.objects.filter(
        sales_rep__in=reps, status=Invoice.POSTED, date__year=year, date__month=month,
        invoice_type__in=[Invoice.SALE, Invoice.RETURN_SALE]).exclude(
        partner__is_rep_shortage=True).order_by().values('sales_rep').annotate(   # shortage invoices are no sales
        # before tax: subtotal = after the discounts, before VAT and withholding — the commission is never paid
        # on the tax collected for the government (an approved RepCommission keeps the figure it was approved at)
        sales=Coalesce(Sum('subtotal', filter=Q(invoice_type=Invoice.SALE)), Value(ZERO), output_field=MONEY),
        returns=Coalesce(Sum('subtotal', filter=Q(invoice_type=Invoice.RETURN_SALE)), Value(ZERO),
                         output_field=MONEY),
        count=Count('id', filter=Q(invoice_type=Invoice.SALE)),
        customers=Count('partner', filter=Q(invoice_type=Invoice.SALE), distinct=True),
    )}
    approved = {c.rep_id: c for c in RepCommission.objects.filter(rep__in=reps, year=year, month=month)}
    out = {}
    for rep in reps:
        r = rows.get(rep.id, {})
        net = (r.get('sales') or ZERO) - (r.get('returns') or ZERO)
        target = rep.monthly_target or ZERO
        out[rep.id] = {
            'rep': rep, 'sales': r.get('sales') or ZERO, 'returns': r.get('returns') or ZERO, 'net': net,
            'invoices': r.get('count') or 0, 'customers': r.get('customers') or 0, 'target': target,
            'achievement': round(net * 100 / target) if target > 0 else None,
            'commission': money(max(net, ZERO) * (rep.commission_rate or ZERO) / 100),
            'approved': approved.get(rep.id),
        }
    return out


def approve_commission(rep, year, month, user=None):
    from apps.tenant.hr.attendance_services import payroll_locked
    import datetime
    if payroll_locked(rep.employee, datetime.date(year, month, 1)):
        raise ValidationError('مسير الشهر ده اتعمد — مينفعش تغيير العمولة.')
    perf = month_performance([rep], year, month)[rep.id]
    obj, _ = RepCommission.objects.update_or_create(rep=rep, year=year, month=month, defaults={
        'net_sales': perf['net'], 'rate': rep.commission_rate or ZERO, 'amount': perf['commission'],
        'approved_by': user})
    return obj


def commissions_for_payroll(employees, year, month):
    """{employee_id: approved commission amount} for the payroll of a month (one query)."""
    return dict(RepCommission.objects.filter(rep__employee__in=employees, year=year, month=month)
                .values_list('rep__employee_id', 'amount'))
