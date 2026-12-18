"""
فاتورة عجز المندوب.

The warehouse counts the rep's van (or his «توالف العربية») and something is missing: the accountant sells the
missing goods to the «عجز مبيعات» cash customer, from that store, at the normal sale price — the branch's or the
product's, never a price list's (never below cost).
It is an ordinary SALE confirmed through confirm_invoice: the goods leave at their FIFO cost (COGS), the money
lands in the rep's cash box and stays his to hand over — or is charged to him on the existing hand-over screen
(Dr 1135, a loan deducted from his salary). One invoice per store. A count shortage of an unloading
(UnloadingOrderLine.shortage_qty) can be settled by it: once linked it is no longer shown.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.tenant.core.money import money, unit
from apps.tenant.inventory.cost import cost_of

ZERO = Decimal('0')
VAN, DAMAGED = 'VAN', 'DAMAGED'
SOURCES = {VAN: 'العربية', DAMAGED: 'توالف العربية'}
CORRECTION_REASON = 'RET_VAN_COUNT'


def net_amount(field):
    """``field`` of shortage documents added up: an invoice as it is, its correction (a return) taken off."""
    from django.db.models import Case, DecimalField, When
    from .models import Invoice
    return Case(When(invoice_type=Invoice.RETURN_SALE, then=-1 * F(field)), default=F(field),
                output_field=DecimalField(max_digits=18, decimal_places=2))


def source_warehouse(rep, source):
    warehouse = rep.van_damaged_warehouse if source == DAMAGED else rep.van_warehouse if source == VAN else None
    if warehouse is None:
        raise ValidationError('اختار المخزن: العربية أو توالف العربية.')
    return warehouse


def open_shortages(rep, product_ids=None):
    """Count shortages of the rep's received unloadings not settled by a shortage invoice yet."""
    from .models import UnloadingOrder, UnloadingOrderLine
    qs = UnloadingOrderLine.objects.filter(order__rep=rep, order__status=UnloadingOrder.RECEIVED, shortage_qty__gt=0,
                                           shortage_invoice__isnull=True).select_related('order', 'product')
    if product_ids is not None:
        qs = qs.filter(product_id__in=list(product_ids))
    return qs.order_by('order__received_at', 'id')


def stock_rows(rep, source):
    """[{product, qty, price, cost}] of the chosen store, at the normal sale price (sale_rules.shortage_unit_price)."""
    from apps.tenant.inventory.models import Product
    from .van_services import van_stock
    from .sale_rules import shortage_unit_price
    warehouse = source_warehouse(rep, source)
    stock = van_stock(warehouse)
    rows = []
    for p in Product.objects.filter(pk__in=list(stock)).order_by('name'):
        price = shortage_unit_price(p, warehouse.branch)
        rows.append({'product': p, 'qty': stock[p.id], 'price': money(price),
                     'cost': unit(cost_of(p, warehouse))})
    return rows


def create_shortage_invoice(rep, source, rows, user=None, unloading_line_ids=()):
    """rows: [{'product_id', 'qty', 'price' (optional: the normal sale price)}]. Returns the confirmed invoice."""
    from apps.tenant.inventory.models import Product
    from apps.tenant.partners.models import rep_shortage_partner
    from apps.tenant.services.invoice_service import confirm_invoice
    from .models import Invoice, InvoiceLine, SalesRep, UnloadingOrderLine
    from .van_services import _dec, rep_name, van_stock
    from .sale_rules import shortage_unit_price
    warehouse = source_warehouse(rep, source)
    if not rep.treasury_id:
        raise ValidationError('المندوب مالوش خزنة.')
    partner = rep_shortage_partner()
    ids = [int(r['product_id']) for r in rows if str(r.get('product_id') or '').isdigit()]
    products = Product.objects.in_bulk(ids)
    with transaction.atomic():
        SalesRep.objects.select_for_update().filter(pk=rep.pk).first()
        stock = van_stock(warehouse, ids)
        lines = []
        for r in rows:
            product = products.get(int(r['product_id'])) if str(r.get('product_id') or '').isdigit() else None
            if product is None:
                continue
            qty = _dec(r.get('qty'), product.name)
            if qty <= 0:
                continue
            if qty > (stock.get(product.id) or ZERO):
                raise ValidationError(f'"{product.name}": الكمية ({qty.normalize():f}) أكبر من رصيد '
                                      f'{warehouse.name} ({(stock.get(product.id) or ZERO).normalize():f}).')
            normal = shortage_unit_price(product, warehouse.branch)
            price = money(_dec(r.get('price'), product.name)) if r.get('price') not in (None, '') else money(normal)
            cost = unit(cost_of(product, warehouse))
            if price < cost:
                raise ValidationError(f'"{product.name}": السعر ({price:.2f}) أقل من التكلفة ({cost:.2f}).')
            lines.append((product, qty, price))
        if not lines:
            raise ValidationError('اكتب كمية لصنف واحد على الأقل.')
        label = ('فاتورة عجز توالف عربية' if source == DAMAGED else 'فاتورة عجز عربية') + f' {rep_name(rep)}'
        invoice = Invoice.objects.create(
            source=Invoice.SOURCE_REP_SHORTAGE,               # never a bonus
            invoice_type=Invoice.SALE, payment_type=Invoice.CASH, partner=partner, sales_rep=rep,
            branch=warehouse.branch, warehouse=warehouse, treasury=rep.treasury, status=Invoice.DRAFT,
            date=timezone.localdate(),
            cashier=user, notes=label, rounding_amount=ZERO)
        for product, qty, price in lines:
            InvoiceLine.objects.create(invoice=invoice, product=product, quantity=qty, unit_price=price)
        from .line_taxes import apply_invoice_taxes
        apply_invoice_taxes(invoice)                     # the shortage customer is never taxable: none
        invoice.paid_cash = invoice.total_amount
        invoice.save(update_fields=['paid_cash', 'updated_at'])
        invoice = confirm_invoice(invoice.id)
        if unloading_line_ids:
            settle_shortages(invoice, unloading_line_ids)
    return invoice


def settle_shortages(invoice, unloading_line_ids):
    """Link unloading count shortages to this shortage invoice (same rep, a product the invoice sold)."""
    from .models import UnloadingOrderLine
    sold = set(invoice.lines.values_list('product_id', flat=True))
    lines = list(open_shortages(invoice.sales_rep).filter(pk__in=list(unloading_line_ids)).select_for_update(
        of=('self',)))
    if len(lines) != len(set(unloading_line_ids)):
        raise ValidationError('فرق تفريغ مش موجود أو اتحسم قبل كده أو مش للمندوب ده.')
    wrong = [l.product.name for l in lines if l.product_id not in sold]
    if wrong:
        raise ValidationError('فرق التفريغ لأصناف مش في الفاتورة: ' + '، '.join(wrong))
    UnloadingOrderLine.objects.filter(pk__in=[l.pk for l in lines]).update(shortage_invoice=invoice)
    return lines


# ---------------------------------------------------------------------------
# تصحيح فاتورة عجز
# ---------------------------------------------------------------------------

def correction_reasons():
    """Why a shortage is taken back: «غلط في جرد العربية» and the company's own reasons — not the customers' ones."""
    from apps.tenant.core import reasons
    reasons.system(CORRECTION_REASON)
    theirs = {code for code, _, _ in reasons.DEFAULTS} - {CORRECTION_REASON}
    return [r for r in reasons.choices(reasons.RETURN, own_screens=True) if r.code not in theirs]


def shortage_day(invoice):
    """The rep's day a shortage invoice (or a correction of it) belongs to: the one whose close made it, else the day
    of its date; None when he has no such day."""
    from .models import Invoice, RepDay, RepDayEvent
    if invoice.invoice_type == Invoice.RETURN_SALE and invoice.parent_invoice_id:
        invoice = invoice.parent_invoice
    event = RepDayEvent.objects.filter(kind=RepDayEvent.SHORTAGE_INVOICE, invoice=invoice).select_related('day').first()
    return event.day if event else RepDay.objects.filter(rep=invoice.sales_rep_id, date=invoice.date).first()


def _charged_loans(rep, since):
    """The loans the rep's hand-overs since then charged him with (post_handover), oldest first, locked."""
    from django.db.models import Q
    from apps.tenant.hr.models import EmployeeLoan
    from .models import RepCashHandover
    numbers = list(RepCashHandover.objects.filter(rep=rep, created_at__gte=since, shortage_charged__gt=0)
                   .order_by('id').values_list('number', flat=True))
    mine = Q(pk__in=[])
    for number in numbers:
        label = f'عجز توريد المندوب {number}'
        mine |= Q(reason=label) | Q(reason__startswith=label + ' ')
    return list(EmployeeLoan.objects.select_for_update(of=('self',)).filter(
        mine, employee=rep.employee, source=EmployeeLoan.SHORTAGE, status=EmployeeLoan.ACTIVE).order_by('id'))


def _lower_debt(rep, shortage_invoice, correction, user):
    """The correction gives its value back out of the rep's cash box. When he handed cash over since the shortage, the
    money is not there: what was charged to him is taken off his loan (Cr 1135), and the rest — what he had paid in
    cash — becomes his credit «تحت الحساب» (rep_credit: Cr his account under 2168), never a voucher by itself; both
    brought to the box by one entry before the return takes it. Before any hand-over the box pays it (what the box does
    not hold becomes his credit too). Returns {'loan', 'credit'}."""
    from django.db.models import Sum
    from apps.tenant.accounting.posting import post_entry
    from apps.tenant.hr.loan_services import EMPLOYEES_ACCOUNT_CODE
    from apps.tenant.hr.models import EmployeeLoan
    from apps.tenant.services.journal_service import _get_system_account
    from . import rep_credit
    from .van_services import cash_balance, cash_left_since, posted_at, rep_name
    total, out = correction.total_amount, {'loan': ZERO, 'credit': ZERO}
    handed_over = cash_left_since(rep, shortage_invoice)
    if handed_over:
        for loan in _charged_loans(rep, posted_at(shortage_invoice)):
            # a draft payroll's instalment counts too: it may be approved as it is
            room = loan.amount - (loan.deductions.aggregate(s=Sum('amount'))['s'] or ZERO)
            part = min(room, total - out['loan'])
            if part <= 0:
                continue
            loan.amount -= part
            loan.monthly_installment = min(loan.monthly_installment, loan.amount)
            loan.reason = f'{loan.reason} (نزل {part:.2f} بالتصحيح {correction.invoice_number})'[:255]
            if loan.remaining <= 0:
                loan.status = EmployeeLoan.SETTLED
            loan.save(update_fields=['amount', 'monthly_installment', 'reason', 'status'])
            out['loan'] += part
    left = total - out['loan']
    out['credit'] = left if handed_over else max(left - max(money(cash_balance(rep)), ZERO), ZERO)
    if out['loan'] + out['credit'] > 0:
        label = f'تصحيح فاتورة العجز {shortage_invoice.invoice_number} — مديونية المندوب {rep_name(rep)}'
        lines = []
        if out['loan'] > 0:
            lines += [(rep.treasury.ensure_account(), out['loan'], ZERO, label),
                      (_get_system_account(EMPLOYEES_ACCOUNT_CODE), ZERO, out['loan'], label)]
        if out['credit'] > 0:
            lines += rep_credit.credit_lines(rep, out['credit'], f'{label} (كان دافعه كاش: رصيده تحت الحساب)')
        # its own entry, the rep's: cancelling the correction later leaves the debt in his box (the money it returns)
        post_entry(date=timezone.localdate(), reference=f'{correction.invoice_number}-REP', description=label,
                   lines=lines, user=user, source=rep, kind=rep_credit.KIND if not out['loan'] else 'EMPLOYEE_LOAN',
                   branch=shortage_invoice.branch_id)
    return out


def correct_shortage_invoice(invoice, quantities, reason, user=None):
    """«تصحيح فاتورة عجز»: a return on a posted shortage invoice — ``quantities`` {line id: how many}, at most what is
    left on the line, at the line's own price. The goods come back to the store the invoice took them from at the cost
    they left at, and the rep owes that much less (_lower_debt) — after a hand-over too, and without opening the day:
    it is written on the invoice's day as a change after the close. Returns (the return, what _lower_debt says)."""
    from apps.tenant.accounting.models import Treasury
    from apps.tenant.core import reasons
    from apps.tenant.inventory.stock_value import stock_operation
    from apps.tenant.services.invoice_service import confirm_invoice
    from .line_taxes import apply_invoice_taxes
    from .models import Invoice, RepDay, RepDayEvent, SalesRep, UnloadingOrderLine
    from .rep_day import log
    from .return_rules import add_return_line
    from .van_services import _dec
    reasons.check(reasons.RETURN, reason, f'تصحيح فاتورة العجز {invoice.invoice_number}')
    try:
        with transaction.atomic(), stock_operation(reference=f'correct shortage invoice #{invoice.pk}'):
            SalesRep.objects.select_for_update().filter(pk=invoice.sales_rep_id).first()     # his row first, always
            invoice = Invoice.objects.select_for_update(of=('self',)).select_related(
                'partner', 'sales_rep__employee', 'sales_rep__treasury').get(pk=invoice.pk)
            rep = invoice.sales_rep
            if not is_shortage(invoice) or invoice.invoice_type != Invoice.SALE or invoice.status != Invoice.POSTED:
                raise ValidationError('التصحيح لفاتورة عجز مندوب مرحّلة بس.')
            Treasury.objects.select_for_update().filter(pk=rep.treasury_id).first()          # no hand-over meanwhile
            back = Invoice.objects.create(
                source=invoice.source, invoice_type=Invoice.RETURN_SALE, payment_type=Invoice.CASH,
                partner=invoice.partner, sales_rep=rep, branch=invoice.branch, warehouse=invoice.warehouse,
                treasury=rep.treasury, status=Invoice.DRAFT, date=timezone.localdate(), cashier=user,
                parent_invoice=invoice, discount_percentage=invoice.discount_percentage, return_reason=reason,
                notes=f'تصحيح فاتورة العجز {invoice.invoice_number}', rounding_amount=ZERO)
            products = []
            for line_id, raw in quantities.items():
                qty = _dec(raw, 'كمية التصحيح')
                if qty:
                    products.append(add_return_line(back, line_id, qty).product)
            if not products:
                raise ValidationError('اكتب كمية لصنف واحد على الأقل.')
            apply_invoice_taxes(back)                           # each line copies its original line's
            back.paid_cash = back.total_amount
            back.save(update_fields=['paid_cash', 'updated_at'])
            lowered = _lower_debt(rep, invoice, back, user)
            back = confirm_invoice(back.id)
            # nothing of the product is missing any more: the unloading shortage it settled is open again
            gone = [p.pk for p in products if not invoice.lines.filter(
                product=p, quantity__gt=F('returned_quantity')).exists()]
            UnloadingOrderLine.objects.filter(shortage_invoice=invoice, product__in=gone).update(shortage_invoice=None)
            day = shortage_day(invoice)
            if day is not None and day.status == RepDay.CLOSED:
                log(day, RepDayEvent.AFTER_CLOSE, user,
                    f'تصحيح فاتورة العجز {invoice.invoice_number} بالمرتجع {back.invoice_number} بمبلغ '
                    f'{back.total_amount:.2f} ({reason.name}): ' + '، '.join(
                        f'{ln.product.name} × {ln.quantity.normalize():f}'
                        for ln in back.lines.select_related('product')), invoice=back)
    except ValueError as e:
        raise ValidationError(str(e))
    return back, lowered


def is_shortage(invoice):
    return bool(invoice.partner_id and invoice.partner.is_rep_shortage and invoice.sales_rep_id)


def report(date_from, date_to, reps=None):
    """Shortage invoices per rep in [date_from, date_to], van and damaged store apart, less their corrections (at the
    correction's date) — ONE grouped query.
    [{rep, van_n, van_total, damaged_n, damaged_total, n, total}] ordered by the total, largest first."""
    from django.db.models import Count, DecimalField, Q, Sum, Value
    from django.db.models.functions import Coalesce
    from .models import Invoice, SalesRep
    money_field = DecimalField(max_digits=18, decimal_places=2)
    qs = Invoice.objects.filter(status=Invoice.POSTED, invoice_type__in=[Invoice.SALE, Invoice.RETURN_SALE],
                                partner__is_rep_shortage=True, sales_rep__isnull=False, date__gte=date_from,
                                date__lte=date_to)
    if reps is not None:
        qs = qs.filter(sales_rep__in=reps)
    damaged = Q(warehouse_id=F('sales_rep__van_damaged_warehouse_id'))
    sale, net = Q(invoice_type=Invoice.SALE), net_amount('total_amount')
    rows = list(qs.order_by().values('sales_rep').annotate(
        damaged_n=Count('id', filter=damaged & sale),
        damaged_total=Coalesce(Sum(net, filter=damaged), Value(ZERO), output_field=money_field),
        n=Count('id', filter=sale),
        total=Coalesce(Sum(net), Value(ZERO), output_field=money_field)))
    by_id = SalesRep.objects.select_related('employee__user').in_bulk([r['sales_rep'] for r in rows])
    out = []
    for r in rows:
        out.append({'rep': by_id.get(r['sales_rep']), 'n': r['n'], 'total': r['total'],
                    'damaged_n': r['damaged_n'], 'damaged_total': r['damaged_total'],
                    'van_n': r['n'] - r['damaged_n'], 'van_total': r['total'] - r['damaged_total']})
    return sorted(out, key=lambda x: -x['total'])


def before_cancel(invoice):
    """A shortage invoice is not cancelled once the rep handed cash over after it was posted (its money may be
    gone — handed over or charged to him), whatever his box holds now."""
    from .models import Invoice
    if not is_shortage(invoice) or invoice.invoice_type != Invoice.SALE:
        return                                   # a correction cancelled brings its money back into his box
    from apps.tenant.accounting.models import Treasury
    from .van_services import cash_left_since
    rep = invoice.sales_rep
    Treasury.objects.select_for_update().filter(pk=rep.treasury_id).first()       # no hand-over meanwhile
    if cash_left_since(rep, invoice):
        raise ValueError(f'مينفعش إلغاء فاتورة العجز {invoice.invoice_number}: فلوسها مش في خزنة المندوب — '
                         'اتعمل توريد بعدها (اتورّدت أو اتحمّلت عليه).')


def after_cancel(invoice):
    from .models import UnloadingOrderLine
    UnloadingOrderLine.objects.filter(shortage_invoice=invoice).update(shortage_invoice=None)
