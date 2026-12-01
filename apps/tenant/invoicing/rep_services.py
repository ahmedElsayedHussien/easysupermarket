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


def rep_credit_exposure(reps):
    """{rep_id: {'limit', 'used', 'available'}} for a list of reps at once.

    used = what the rep's posted credit sales still owe: open_invoices() of every customer the reps sold to on
    credit, keeping the rows whose invoice is the rep's — returns, allocated receipts and (oldest first) the
    customer's unallocated payments already taken off. available = max(limit - used, 0); None when the rep has no
    limit. A fixed number of queries whatever the number of reps or customers (rep shortage invoices are cash, so
    they never count)."""
    from apps.tenant.accounting.allocation_services import open_invoices
    from apps.tenant.partners.models import Partner
    reps = list(reps)
    if not reps:
        return {}
    ids = [r.pk for r in reps]
    on_credit = (Invoice.objects.filter(status=Invoice.POSTED, invoice_type=Invoice.SALE, sales_rep_id__in=ids)
                 .filter(Q(payment_type=Invoice.CREDIT) | Q(payment_type=Invoice.SPLIT, paid_credit__gt=0)))
    customers = Partner.objects.filter(pk__in=on_credit.values('partner_id'))
    used = {i: ZERO for i in ids}
    for data in open_invoices(customers, 'SALE').values():
        for row in data['rows']:
            rep_id = row['invoice'].sales_rep_id
            if rep_id in used:
                used[rep_id] += row['outstanding']
    out = {}
    for rep in reps:
        limit = money(rep.credit_limit) if rep.credit_limit is not None else None
        u = money(used[rep.pk])
        out[rep.pk] = {'limit': limit, 'used': u,
                       'available': None if limit is None else money(max(limit - u, ZERO))}
    return out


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
        raise ValidationError(f'حد الآجل {e["limit"]:,.2f} — المستخدم {e["used"]:,.2f} — المتاح '
                              f'{e["available"]:,.2f}. حصّل من العملاء الأول.')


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
