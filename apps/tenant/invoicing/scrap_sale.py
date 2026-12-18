"""«بيع تالف / خردة»: the one sale a damaged-goods warehouse may make (an ordinary sale from it stays refused —
invoice_service). A SALE invoice of source SCRAP, posted at once through confirm_invoice — so its taxes and the
e-invoice are those of any sale — with a revenue of its own («إيرادات بيع تالف وخردة», 4150) and its cost on
«مصاريف تالف وهالك» (5250, not cost of sales), the goods leaving 1141 (SCRAP_OUT movements).

    scrap_warehouses(user)      the damaged warehouses of the user's branch scope (never a rep's «توالف العربية»)
    create_scrap_sale(data, user)   data: warehouse_id, partner_id (empty = the cash customer), date, payment
                                (CASH / CREDIT), treasury_id, notes, idempotency_key, lines [{product_id, qty, price}]
Needs inventory.sell_damaged.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.tenant.core.money import money, unit

from .models import Invoice, InvoiceLine

PERM = 'inventory.sell_damaged'
ZERO = Decimal('0')


def check_perm(user):
    if user is None or not user.has_perm(PERM):
        raise ValidationError('«بيع تالف / خردة» محتاج صلاحية «بيع تالف / خردة من مخزن التالف».')


def scrap_warehouses(user):
    from apps.tenant.accounting.forms import _branch_scope
    from apps.tenant.inventory.models import Warehouse
    from .models import SalesRep
    vans = SalesRep.objects.exclude(van_damaged_warehouse=None).values('van_damaged_warehouse')
    qs = Warehouse.objects.filter(is_active=True, is_damaged=True).exclude(pk__in=vans).select_related('branch')
    restricted, branch = _branch_scope(user)
    if restricted:
        qs = qs.filter(branch=branch) if branch else qs.none()
    return qs


def _lines(rows, partner):
    from apps.tenant.accounting.taxes import DEFAULT
    from apps.tenant.inventory.models import Product, ProductUoM
    from .line_taxes import engine_amounts
    from .office_sale import _dec
    rows = [r for r in (rows or []) if r and str(r.get('product_id') or '').isdigit()]
    if not rows:
        raise ValidationError('ضيف صنف واحد على الأقل.')
    products = Product.objects.in_bulk({int(r['product_id']) for r in rows})
    base = {u.product_id: u for u in ProductUoM.objects.filter(product_id__in=list(products), is_base=True)}
    out = []
    for r in rows:
        p = products.get(int(r['product_id']))
        if p is None:
            raise ValidationError(f'الصنف رقم {r["product_id"]} مش موجود.')
        if p.product_type != 'PRODUCT':
            raise ValidationError(f'"{p.name}": بيع الخردة للأصناف المخزنية العادية بس.')
        qty = _dec(r.get('qty'), f'كمية "{p.name}"')
        price = _dec(r.get('price'), f'سعر "{p.name}"')
        if qty <= 0:
            raise ValidationError(f'"{p.name}": الكمية لازم تكون أكبر من صفر.')
        if price < 0:
            raise ValidationError(f'"{p.name}": السعر مينفعش يكون بالسالب.')
        engine_amounts(p, partner, 'SALE', money(qty * price), deduct_tax=DEFAULT)     # a tax setup error shows here
        out.append({'product': p, 'uom': base.get(p.pk), 'quantity': qty, 'unit_price': unit(price),
                    'list_price': unit(price)})
    return out


def create_scrap_sale(data, user):
    """The scrap sale, POSTED. ValidationError (nothing saved) on any wrong figure or missing stock."""
    from apps.tenant.core.idempotency import find_by_idempotency_key, parse_idempotency_key, run_idempotent
    from apps.tenant.core.settings_helpers import is_date_locked, lock_error_message
    from apps.tenant.services.invoice_service import confirm_invoice
    from .line_taxes import apply_invoice_taxes
    from .office_sale import _date, _partner, _payment
    check_perm(user)
    payment = data.get('payment') or Invoice.CASH
    if payment not in (Invoice.CASH, Invoice.CREDIT):
        raise ValidationError('طريقة سداد غير معروفة.')
    key = parse_idempotency_key(data.get('idempotency_key'))
    if key is not None:
        existing = find_by_idempotency_key(Invoice, key)
        if existing is not None:
            return existing
    warehouse = scrap_warehouses(user).filter(pk=data.get('warehouse_id') or 0).first()
    if warehouse is None:
        raise ValidationError('اختار مخزن تالف من مخازن فرعك.')
    partner = _partner(data.get('partner_id'), payment)
    date = _date(data.get('date'), 'التاريخ') or timezone.localdate()
    if is_date_locked(date):
        raise ValidationError(lock_error_message(date))
    lines = _lines(data.get('lines'), partner)

    def _write(idem_key=None):
        with transaction.atomic():
            inv = Invoice.objects.create(source=Invoice.SOURCE_SCRAP, invoice_type=Invoice.SALE, status=Invoice.DRAFT,
                                         cashier=user, idempotency_key=idem_key, branch=warehouse.branch,
                                         warehouse=warehouse, partner=partner, date=date,
                                         notes=(data.get('notes') or '').strip())
            for line in lines:
                InvoiceLine.objects.create(invoice=inv, **line)
            apply_invoice_taxes(inv)                      # the engine: like any sale
            ptype, treasury, cash, credit = _payment(data, user, money(inv.total_amount))
            inv.payment_type, inv.treasury, inv.paid_cash, inv.paid_credit = ptype, treasury, cash, credit
            inv.paid_card = inv.paid_ewallet = inv.paid_bank = ZERO
            inv.save()
            try:
                confirm_invoice(inv.pk, user=user)
            except ValueError as e:                       # stock messages of the FIFO engine
                raise ValidationError(str(e))
            return inv

    if key is not None:
        inv, _ = run_idempotent(Invoice, key, _write)
    else:
        inv = _write()
    return Invoice.objects.get(pk=inv.pk)
