"""فاتورة البيع من المكتب (source = OFFICE): a SALE draft created / edited by save_office_sale, posted by
post_office_sale. Prices come from the pricing engine at the customer's price list (no POS margin); a hand-typed
price needs invoicing.change_office_sale_price. Discounts within the same cap as the POS and the quotation.
Payment: CASH (a treasury of the user), CREDIT, or SPLIT (cash + credit = the total exactly). Posting goes through
confirm_invoice (stock, rep credit limit, a suspended customer, bonus) plus the customer's credit limit (credit_control).
The POS never comes here."""
import datetime
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.tenant.core.money import line_amounts, money, unit

from .models import Invoice, InvoiceLine

ZERO = Decimal('0')
HUNDRED = Decimal('100')
PRICE_TOLERANCE = Decimal('0.005')
PAYMENTS = (Invoice.CASH, Invoice.CREDIT, Invoice.SPLIT)


def _check_perm(user):
    if user is None or not user.has_perm('invoicing.add_office_sale'):
        raise ValidationError('فاتورة البيع من المكتب محتاجة صلاحية «فاتورة بيع من المكتب».')


def _dec(value, label, default=None):
    if value is None or value == '':
        if default is not None:
            return default
        raise ValidationError(f'اكتب {label}.')
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        raise ValidationError(f'قيمة غير صالحة في {label}.')
    if not d.is_finite():
        raise ValidationError(f'قيمة غير صالحة في {label}.')
    return d


def _date(value, label):
    if value in (None, ''):
        return None
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    try:
        return datetime.date.fromisoformat(str(value).strip())
    except ValueError:
        raise ValidationError(f'{label} مش تاريخ صحيح.')


def office_sale_warehouses(user):
    """The warehouses the user may sell from at the office: active, of his branch scope (the working branch inside a
    request), never a damaged-goods warehouse nor a rep's van (or its «توالف العربية»)."""
    from apps.tenant.accounting.forms import _branch_scope
    from apps.tenant.inventory.models import Warehouse
    from .models import SalesRep
    vans = set(SalesRep.objects.exclude(van_warehouse=None).values_list('van_warehouse_id', flat=True))
    vans |= set(SalesRep.objects.exclude(van_damaged_warehouse=None).values_list('van_damaged_warehouse_id', flat=True))
    qs = Warehouse.objects.filter(is_active=True, is_damaged=False).exclude(pk__in=vans).select_related('branch')
    restricted, branch = _branch_scope(user)
    if restricted:
        qs = qs.filter(branch=branch) if branch else qs.none()
    return qs


def office_sale_reps(user):
    """The active reps the user may put on an office invoice: of his branch scope only (like the routes screen)."""
    from apps.tenant.accounting.forms import _branch_scope
    from apps.tenant.core.modules import module_enabled
    from .models import SalesRep
    if not module_enabled('sales_reps'):
        return SalesRep.objects.none()
    qs = SalesRep.objects.filter(is_active=True).select_related('employee__user', 'employee__branch')
    restricted, branch = _branch_scope(user)
    if restricted:
        qs = qs.filter(employee__branch=branch) if branch else qs.none()
    return qs


def office_sale_quotation(user, quotation_id):
    """The quotation ``quotation_id`` if the user may see it (his branch scope), else None."""
    from apps.tenant.accounting.forms import _branch_scope
    from .models import Quotation
    qs = Quotation.objects.select_related('partner', 'warehouse', 'converted_invoice')
    restricted, branch = _branch_scope(user)
    if restricted:
        qs = qs.filter(branch=branch) if branch else qs.none()
    return qs.filter(pk=quotation_id or 0).first() if str(quotation_id or '').isdigit() else None


def check_quotation_open(quotation):
    """A quotation may be opened as an office invoice once: never cancelled, converted, or already open as a draft."""
    from .models import Quotation
    if quotation.status == Quotation.CANCELLED:
        raise ValidationError(f'عرض السعر {quotation.quotation_number} ملغى.')
    if quotation.status == Quotation.CONVERTED:
        raise ValidationError(f'عرض السعر {quotation.quotation_number} اتحوّل لفاتورة قبل كده.')
    inv = quotation.converted_invoice
    if inv is not None and inv.status == Invoice.DRAFT:
        raise ValidationError(f'عرض السعر {quotation.quotation_number} متفتح بالفعل كمسودة فاتورة '
                              f'{inv.invoice_number}.')


def quotation_prices(quotation, date, partner):
    """({(product_id, uom_id or None): unit price}, reason) — the quoted prices that go through on the quotation's
    invoice without the price permission. ``quotation`` is ALWAYS the one the server linked (the draft's, from the
    database; on a new invoice the one being linked to it), never a number trusted from the screen. Only while the
    quotation holds: confirmed (POSTED), not past its valid_until on the invoice ``date``, and for the SAME customer;
    otherwise ({}, the reason) — the customer's price list applies, an old price needs the permission. A changed
    customer keeps the link (CONVERTED is still marked, no second conversion) — only the prices stop."""
    from .models import Quotation
    if quotation is None:
        return {}, None
    number = quotation.quotation_number
    if quotation.status != Quotation.POSTED:
        return {}, f'عرض السعر {number} مش متأكد'
    if quotation.valid_until and date and date > quotation.valid_until:
        return {}, f'عرض السعر {number} انتهى في {quotation.valid_until:%Y-%m-%d}'
    if partner is None or partner.pk != quotation.partner_id:
        return {}, f'عرض السعر {number} لعميل تاني'
    return {(l.product_id, l.uom_id): l.unit_price for l in quotation.lines.all()}, None


def _warehouse(user, warehouse_id):
    from apps.tenant.inventory.models import Warehouse
    w = office_sale_warehouses(user).filter(pk=warehouse_id or 0).first()
    if w is not None:
        return w
    other = Warehouse.objects.filter(pk=warehouse_id or 0).first()
    if other is None:
        raise ValidationError('اختار المخزن.')
    if other.is_damaged:
        raise ValidationError(f'مينفعش البيع من مخزن التوالف "{other.name}".')
    from .models import SalesRep
    from django.db.models import Q
    if SalesRep.objects.filter(Q(van_warehouse=other) | Q(van_damaged_warehouse=other)).exists():
        raise ValidationError(f'"{other.name}" مخزن عربية مندوب — البيع منه من تطبيق المندوب بس.')
    raise ValidationError(f'المخزن "{other.name}" مش من مخازن البيع بتاعتك.')


def _partner(partner_id, payment):
    from apps.tenant.partners.models import Partner
    from .sale_rules import is_generic_cash_customer
    if not partner_id:
        if payment != Invoice.CASH:
            raise ValidationError('البيع الآجل لازم يكون لعميل مسجّل.')
        from .van_services import _cash_customer
        return _cash_customer()
    partner = Partner.objects.filter(pk=partner_id, partner_type__in=['CUSTOMER', 'BOTH']).first()
    if partner is None:
        raise ValidationError('اختار العميل.')
    if not partner.is_active:
        raise ValidationError(f'العميل "{partner.name}" موقوف.')
    if partner.is_rep_shortage:
        raise ValidationError('«عجز مبيعات» مش عميل تبيع له — فواتير العجز بيعملها المحاسب من شاشتها.')
    if payment != Invoice.CASH and is_generic_cash_customer(partner):
        raise ValidationError('البيع الآجل لازم يكون لعميل مسجّل.')
    return partner


def _deduct(data):
    """The «الخصم والإضافة» the screen chose: absent → the customer's default (DEFAULT); '' → none; else an active
    «تُخصم» type (ValidationError)."""
    from apps.tenant.accounting.taxes import DEFAULT, deduct_tax_choice
    if 'deduct_tax_id' not in data:
        return DEFAULT
    return deduct_tax_choice(data.get('deduct_tax_id'))


def _lines(user, rows, partner, warehouse, header_pct, quoted=None, quoted_reason=None, deduct=None, quoting=False):
    """The priced lines (dicts ready for InvoiceLine), one per serial for a serialized product. Every price is
    checked against the engine, every discount against the user's cap, every net price against the minimum."""
    from apps.tenant.inventory.models import Product, ProductUoM, SerialItem
    from .sale_rules import discount_cap_error, unit_price_for
    rows = [r for r in (rows or []) if r and r.get('product_id')]
    if not rows:
        raise ValidationError('ضيف صنف واحد على الأقل.')
    products = Product.objects.in_bulk({int(r['product_id']) for r in rows if str(r['product_id']).isdigit()})
    uom_ids = {int(r['uom_id']) for r in rows if str(r.get('uom_id') or '').isdigit()}
    uoms = ProductUoM.objects.select_related('uom').in_bulk(uom_ids)
    base_uoms = {u.product_id: u for u in ProductUoM.objects.select_related('uom').filter(
        product_id__in=list(products), is_base=True)}
    serial_ids = {int(s) for r in rows for s in (r.get('serial_ids') or []) if str(s).isdigit()}
    serials = SerialItem.objects.in_bulk(serial_ids)
    can_price = user.has_perm('invoicing.change_office_sale_price')
    below_min = user.has_perm('inventory.sell_below_min_price')
    from apps.tenant.core import reasons
    reason_above = reasons.discount_threshold()      # a line's discount above it says why
    branch = warehouse.branch
    used_serials, out, caps = set(), [], []
    for row_no, r in enumerate(rows):
        p = products.get(int(r['product_id'])) if str(r['product_id']).isdigit() else None
        if p is None or not p.is_active:
            raise ValidationError(f'الصنف رقم {r["product_id"]} مش موجود أو موقوف.')
        puom = uoms.get(int(r['uom_id'])) if str(r.get('uom_id') or '').isdigit() else None
        if puom is not None and puom.product_id != p.pk:
            raise ValidationError(f'"{p.name}": الوحدة مش وحدة الصنف ده.')
        puom = puom or base_uoms.get(p.pk)
        qty = _dec(r.get('qty'), f'كمية "{p.name}"')
        if qty <= 0:
            raise ValidationError(f'"{p.name}": الكمية لازم تكون أكبر من صفر.')
        engine, min_price = unit_price_for(p, puom, partner, branch, qty)
        asked = _dec(r.get('price'), f'سعر "{p.name}"', default=engine)
        if asked < 0:
            raise ValidationError(f'"{p.name}": السعر مينفعش يكون بالسالب.')
        quoted_price = None
        if quoted:
            quoted_price = quoted.get((p.pk, puom.pk if puom else None))
            if quoted_price is None and (puom is None or puom.is_base):
                quoted_price = quoted.get((p.pk, None))
        if abs(asked - engine) > PRICE_TOLERANCE:
            if not can_price and not (quoted_price is not None and abs(asked - quoted_price) <= PRICE_TOLERANCE):
                why = f' ({quoted_reason} — أسعاره مبتعدّيش)' if quoted_reason else ''
                raise ValidationError(f'"{p.name}": السعر ({asked:.2f}) لازم يكون سعر العميل ({engine:.2f}) — '
                                      f'تعديل السعر محتاج صلاحية{why}.')
            price = unit(asked)
        else:
            price = engine
        own_pct = _dec(r.get('discount_pct'), f'خصم "{p.name}"', default=ZERO)
        if own_pct < 0 or own_pct > HUNDRED:
            raise ValidationError(f'"{p.name}": الخصم لازم يكون بين 0 و 100%.')
        from apps.tenant.accounting.taxes import DEFAULT
        from .line_taxes import engine_amounts

        if p.product_type == 'SERIALIZED':
            picked = [int(s) for s in (r.get('serial_ids') or []) if str(s).isdigit()]
            if qty != len(picked) or not picked:
                raise ValidationError(f'"{p.name}" بالسيريال: اختار سيريال لكل قطعة ({qty.normalize():f}).')
            if puom is not None and (puom.conversion_factor or 1) != 1:
                raise ValidationError(f'"{p.name}" بالسيريال بيتباع بالوحدة الأساسية بس.')
            pieces = []
            for sid in picked:
                s = serials.get(sid)
                if s is None or s.product_id != p.pk or s.is_sold or s.warehouse_id != warehouse.pk:
                    raise ValidationError(f'سيريال من "{p.name}" مش متاح في المخزن "{warehouse.name}".')
                if sid in used_serials:
                    raise ValidationError(f'السيريال نفسه متكرر في الفاتورة ("{p.name}").')
                used_serials.add(sid)
                pieces.append((Decimal('1'), s))
        else:
            if r.get('serial_ids'):
                raise ValidationError(f'"{p.name}" مش صنف بالسيريال.')
            pieces = [(qty, None)]
        for q, serial in pieces:
            gross = q * price
            own = money(gross * own_pct / HUNDRED)
            share = money((gross - own) * header_pct / HUNDRED)
            disc = min(own + share, money(gross))
            eff = unit(disc * HUNDRED / gross) if gross else ZERO
            caps.append((p.name, eff))
            a = line_amounts(q, price, discount_fixed=disc)            # the net; the taxes are the engine's
            tax_rate, a['tax'], wht_rate, a['wht'] = engine_amounts(p, partner, 'SALE', a['subtotal'],
                                                                    deduct_tax=DEFAULT if deduct is None else deduct)
            a['total'] = a['subtotal'] + a['tax'] - a['wht']
            if (min_price > 0 and not below_min and a['subtotal'] / q < min_price - PRICE_TOLERANCE):
                raise ValidationError(f'"{p.name}": السعر بعد الخصم أقل من أدنى سعر بيع ({min_price:.2f}).')
            discount_reason = None
            if reasons.discount_needs_reason(eff, reason_above) and not quoting:     # the preview never asks
                discount_reason = reasons.required(reasons.DISCOUNT, r.get('discount_reason_id'),
                                                   f'سبب خصم "{p.name}" ({eff.normalize():f}%)')
            out.append({'product': p, 'uom': puom, 'quantity': q, 'unit_price': price, 'list_price': engine,
                        'discount_reason': discount_reason, 'discount_pct': own_pct,
                        'discount_fixed': disc, 'tax_rate': tax_rate, 'wht_rate': wht_rate, 'serial_item': serial,
                        'row': row_no, 'amounts': a})
    error = discount_cap_error(user, header_pct, caps)
    if error:
        raise ValidationError(error)
    return out


def _factor(line):
    return (line['uom'].conversion_factor or Decimal('1')) if line['uom'] is not None else Decimal('1')


def _office_bonus(lines, warehouse, partner, date, asked=None, kept=None):
    """«🎁 بونص» the priced ``lines`` earn — the office channel, the invoice's date, the warehouse's branch — computed
    HERE (the screen never sends bonus lines, only the quantity it lowered or removed per promotion: ``asked``
    {promotion_id: qty}; more than earned is refused). Never more than the warehouse holds after the sold quantities:
    a shortfall lowers the bonus with a note. ``kept`` {promotion_id: qty}: the bonus a reopened draft was saved with
    (None for a new invoice) — it never grows by itself (a promotion missing from it gives 0; «↺ المستحق» asks for
    more), but it is LOWERED by itself, with a note, when the quantities went down and less is earned now.
    Returns ([{promotion, product, qty, max, earned, price, stock}], notes)."""
    from apps.tenant.inventory.availability import available_map, global_negative_stock_allowed, negative_allowed
    from apps.tenant.pricing.promotions import OFFICE, compute_bonus
    from .sale_rules import unit_price_for
    sold, paid_price = {}, {}
    for l in lines:
        pid = l['product'].pk
        sold[pid] = sold.get(pid, ZERO) + l['quantity'] * _factor(l)
        paid_price.setdefault(pid, l['unit_price'] / _factor(l))
    earned = compute_bonus([{'product_id': pid, 'base_qty': q} for pid, q in sold.items()],
                           warehouse.branch_id, OFFICE, date)
    asked = {str(k): v for k, v in (asked or {}).items()}
    known = {str(e['promotion'].pk) for e in earned}
    for pid, qty in asked.items():
        if pid not in known and _dec(qty, 'كمية البونص') > 0:
            raise ValidationError('مينفعش تزوّد بونص الفاتورة مش مستحقاه — راجع الأصناف.')
    if not earned:
        return [], []
    stock = available_map([e['free_product'] for e in earned], warehouse)
    negative_ok = global_negative_stock_allowed()
    used = dict(sold)
    out, notes = [], []
    for e in earned:
        promo, product = e['promotion'], e['free_product']
        if product.product_type == 'SERIALIZED':
            notes.append(f'بونص «{promo.name}» صنف بالسيريال ({product.name}) — مبيتعملش من الشاشة دي.')
            top = ZERO
        elif negative_allowed(product, negative_ok):
            top = e['free_qty']
        else:
            room = max((stock.get(product.pk) or ZERO) - used.get(product.pk, ZERO), ZERO)
            top = min(e['free_qty'], room)
            if top < e['free_qty']:
                notes.append(f'البونص المستحق {e["free_qty"].normalize():f} — الموجود في المخزن بعد المباع '
                             f'{room.normalize():f} ({product.name}).')
        qty = top
        if kept is not None and str(promo.pk) not in asked:
            had = _dec(kept.get(str(promo.pk)), 'كمية البونص', default=ZERO)
            qty = min(had, top)
            if had > top:
                notes.append(f'بونص «{promo.name}» اتقلل لـ {top.normalize():f} بدل {had.normalize():f} '
                             'لأن الكمية قلّت.')
        if str(promo.pk) in asked:
            qty = _dec(asked[str(promo.pk)], 'كمية البونص')
            if qty < 0:
                raise ValidationError('كمية البونص مينفعش تكون بالسالب.')
            if qty > top:
                raise ValidationError(f'مينفعش تزوّد البونص: «{promo.name}» أقصاه {top.normalize():f}.')
        used[product.pk] = used.get(product.pk, ZERO) + qty
        price = paid_price.get(product.pk)
        if price is None:
            price = unit_price_for(product, None, partner, warehouse.branch, Decimal('1'))[0]
        out.append({'promotion': promo, 'product': product, 'qty': qty, 'max': top, 'earned': e['free_qty'],
                    'price': unit(price), 'stock': stock.get(product.pk) or ZERO})
    return out, notes


def _payment(data, user, total):
    """(payment_type, treasury, paid_cash, paid_credit) for the invoice's total."""
    from apps.tenant.accounting.forms import scoped_treasuries
    payment = data.get('payment') or Invoice.CASH
    treasury = None
    if payment != Invoice.CREDIT:
        treasury = scoped_treasuries(user).filter(pk=data.get('treasury_id') or 0).first()
        if treasury is None:
            raise ValidationError('اختار الخزنة اللي هتستلم الكاش (من خزن فرعك).')
    if payment == Invoice.CASH:
        return payment, treasury, total, ZERO
    if payment == Invoice.CREDIT:
        return payment, None, ZERO, total
    cash = money(_dec(data.get('paid_cash'), 'المدفوع كاش'))
    credit = money(_dec(data.get('paid_credit'), 'الآجل', default=total - cash))
    if cash <= 0 or credit <= 0:
        raise ValidationError('في الدفع على الاتنين لازم الكاش والآجل يكونوا أكبر من صفر — وإلا اختار كاش أو آجل.')
    if cash + credit != total:
        raise ValidationError(f'الكاش ({cash:.2f}) + الآجل ({credit:.2f}) لازم يساووا إجمالي الفاتورة ({total:.2f}) بالظبط.')
    return payment, treasury, cash, credit


def save_office_sale(data, user, invoice=None):
    """Create (invoice=None) or edit a SALE draft from the office. ``data``: partner_id, warehouse_id, date,
    sales_rep_id, lines [{product_id, uom_id, qty, price, discount_pct, serial_ids}], discount_pct (the invoice's),
    payment (CASH / CREDIT / SPLIT), treasury_id, paid_cash, paid_credit, due_date, notes, idempotency_key.
    Returns the draft; a ValidationError (nothing saved) on any wrong figure."""
    from apps.tenant.core.idempotency import find_by_idempotency_key, parse_idempotency_key, run_idempotent
    from apps.tenant.core.settings_helpers import is_date_locked, lock_error_message
    from .models import SalesRep
    _check_perm(user)
    payment = data.get('payment') or Invoice.CASH
    if payment not in PAYMENTS:
        raise ValidationError('طريقة سداد غير معروفة.')
    key = parse_idempotency_key(data.get('idempotency_key')) if invoice is None else None
    if key is not None:
        existing = find_by_idempotency_key(Invoice, key)
        if existing is not None:
            return existing
    from apps.tenant.core.modules import require_module
    warehouse = _warehouse(user, data.get('warehouse_id'))
    partner = _partner(data.get('partner_id'), payment)
    date = _date(data.get('date'), 'التاريخ') or timezone.localdate()
    if is_date_locked(date):
        raise ValidationError(lock_error_message(date))
    rep = None
    if data.get('sales_rep_id') and not (invoice is not None
                                         and str(invoice.sales_rep_id) == str(data['sales_rep_id'])):
        require_module('sales_reps')             # a draft keeps the rep it had
    if data.get('sales_rep_id'):
        rep = office_sale_reps(user).filter(pk=data['sales_rep_id']).first()
        if rep is None:
            if SalesRep.objects.filter(pk=data['sales_rep_id'], is_active=True).exists():
                raise ValidationError('المندوب ده مش من فروعك.')
            raise ValidationError('المندوب ده مش موجود أو موقوف.')
    header_pct = _dec(data.get('discount_pct'), 'خصم الفاتورة', default=ZERO)
    if header_pct < 0 or header_pct > HUNDRED:
        raise ValidationError('خصم الفاتورة لازم يكون بين 0 و 100%.')
    from .models import Quotation
    if invoice is None:
        quotation = None
        if data.get('quotation_id'):
            require_module('quotations')
            quotation = office_sale_quotation(user, data['quotation_id'])
            if quotation is None:
                raise ValidationError('عرض السعر مش موجود أو مش من فرعك.')
            check_quotation_open(quotation)
    else:
        quotation = Quotation.objects.filter(converted_invoice=invoice).first()
    quoted, quoted_reason = quotation_prices(quotation, date, partner)
    lines = _lines(user, data.get('lines'), partner, warehouse, header_pct, quoted, quoted_reason, _deduct(data))
    from .van_services import _check_bonus_seen
    kept = data.get('bonus_kept')
    bonus, _notes = _office_bonus(lines, warehouse, partner, date, data.get('bonus'), kept)
    # the bonus shown on the screen when «حفظ» was pressed must still be there (a promotion stopped since → refused);
    # a kept bonus lowered because the quantities went down is no surprise
    _check_bonus_seen(bonus, data.get('bonus_seen'), {**(kept or {}), **(data.get('bonus') or {})})
    due_date = _date(data.get('due_date'), 'تاريخ الاستحقاق')
    if due_date and due_date < date:
        raise ValidationError('تاريخ الاستحقاق قبل تاريخ الفاتورة.')
    notes = (data.get('notes') or '').strip()

    def _write(idem_key=None):
        with transaction.atomic():
            if invoice is None:
                inv = Invoice.objects.create(source=Invoice.SOURCE_OFFICE, invoice_type=Invoice.SALE,
                                             status=Invoice.DRAFT, cashier=user, idempotency_key=idem_key,
                                             branch=warehouse.branch, warehouse=warehouse, partner=partner, date=date)
                if quotation is not None:
                    # the quotation points at its draft (marked CONVERTED when the draft is posted)
                    q = Quotation.objects.select_for_update(of=('self',)).select_related('converted_invoice').get(
                        pk=quotation.pk)
                    check_quotation_open(q)
                    q.converted_invoice = inv
                    q.save(update_fields=['converted_invoice', 'updated_at'])
            else:
                inv = Invoice.objects.select_for_update(of=('self',)).get(pk=invoice.pk)
                if (inv.status != Invoice.DRAFT or inv.invoice_type != Invoice.SALE
                        or inv.source != Invoice.SOURCE_OFFICE):
                    raise ValidationError('دي مش مسودة فاتورة بيع من المكتب — مينفعش تتعدّل.')
                if not office_sale_warehouses(user).filter(pk=inv.warehouse_id).exists():
                    raise ValidationError('المسودة دي على مخزن مش من مخازنك.')
                inv.lines.all().delete()
            for l in lines:                                       # save() computes each line's figures
                InvoiceLine.objects.create(invoice=inv, **{k: v for k, v in l.items() if k not in ('row', 'amounts', 'tax_rate', 'wht_rate')})
            from .bonus import make_bonus_line
            for b in bonus:                                       # check_bonus_lines (posting) has the last word
                if b['qty'] > 0:
                    make_bonus_line(inv, b['promotion'], b['qty'])
            inv.branch, inv.warehouse, inv.partner, inv.date, inv.sales_rep = (warehouse.branch, warehouse, partner,
                                                                              date, rep)
            inv.discount_percentage, inv.notes = header_pct, notes
            inv.save()
            from .line_taxes import apply_invoice_taxes
            apply_invoice_taxes(inv, deduct_tax=_deduct(data))      # the engine: every line's taxes, then the totals
            ptype, treasury, cash, credit = _payment(data, user, money(inv.total_amount))
            inv.payment_type, inv.treasury, inv.paid_cash, inv.paid_credit = ptype, treasury, cash, credit
            inv.paid_card = inv.paid_ewallet = inv.paid_bank = ZERO
            inv.due_date = due_date if credit > 0 else None
            inv.save()
            return inv

    if invoice is None and key is not None:
        inv, _ = run_idempotent(Invoice, key, _write)
    else:
        inv = _write()
    return Invoice.objects.get(pk=inv.pk)


def post_office_sale(invoice, user):
    """Post an office draft through confirm_invoice — the customer's credit limit (overridable by
    invoicing.override_overdue_block, logged), stock, the rep's credit limit, a suspended customer («إيقاف»), the bonus. Returns the posted invoice."""
    from apps.tenant.core.settings_helpers import is_date_locked, lock_error_message
    from apps.tenant.services.invoice_service import confirm_invoice
    _check_perm(user)
    with transaction.atomic():
        inv = Invoice.objects.select_for_update(of=('self',)).select_related('partner').get(pk=invoice.pk)
        if inv.invoice_type != Invoice.SALE or inv.source != Invoice.SOURCE_OFFICE:
            raise ValidationError('دي مش فاتورة بيع من المكتب.')
        if inv.status != Invoice.DRAFT:
            raise ValidationError(f'الفاتورة {inv.invoice_number} مش مسودة — اترحّلت أو اتلغت.')
        if is_date_locked(inv.date):
            raise ValidationError(lock_error_message(inv.date))
        from .models import Quotation
        quotation = Quotation.objects.select_for_update(of=('self',)).filter(converted_invoice=inv).first()
        if quotation is not None and quotation.status in (Quotation.CANCELLED, Quotation.CONVERTED):
            raise ValidationError(f'عرض السعر {quotation.quotation_number} '
                                  f'{"ملغى" if quotation.status == Quotation.CANCELLED else "اتحوّل قبل كده"}.')
        try:
            confirm_invoice(inv.pk, user=user)
        except ValueError as e:                                   # stock / serial messages of the FIFO engine
            raise ValidationError(str(e))
        if quotation is not None:                                 # the same mark as the old «تحويل»
            quotation.status = Quotation.CONVERTED
            quotation.save(update_fields=['status', 'updated_at'])
    return Invoice.objects.get(pk=inv.pk)


def quote_office_sale(data, user):
    """What the screen shows, from the very rules of save_office_sale, nothing saved: per row (in the order sent)
    the price, discount, net, tax and total, the base quantity and the warehouse stock; the invoice totals. The
    figures the saved invoice will have, to the piaster."""
    from apps.tenant.inventory.availability import available_map, global_negative_stock_allowed, negative_allowed
    _check_perm(user)
    payment = data.get('payment') or Invoice.CASH
    warehouse = _warehouse(user, data.get('warehouse_id'))
    # no customer chosen yet: priced for the cash customer (the payment is judged at saving)
    partner = _partner(data.get('partner_id'), payment if data.get('partner_id') else Invoice.CASH)
    header_pct = _dec(data.get('discount_pct'), 'خصم الفاتورة', default=ZERO)
    if header_pct < 0 or header_pct > HUNDRED:
        raise ValidationError('خصم الفاتورة لازم يكون بين 0 و 100%.')
    date = _date(data.get('date'), 'التاريخ') or timezone.localdate()
    # display only (saving takes the quotation from the database): the quoted prices the screen may show
    quotation = office_sale_quotation(user, data.get('quotation_id')) if data.get('quotation_id') else None
    quoted, quoted_reason = quotation_prices(quotation, date, partner)
    lines = _lines(user, data.get('lines'), partner, warehouse, header_pct, quoted, quoted_reason, _deduct(data),
                   quoting=True)
    bonus, bonus_notes = _office_bonus(lines, warehouse, partner, date, data.get('bonus'), data.get('bonus_kept'))
    products = {l['product'].pk: l['product'] for l in lines}
    stock = available_map(list(products.values()), warehouse)          # expired batches left out
    negative_ok = global_negative_stock_allowed()
    rows, t = {}, {k: ZERO for k in ('gross', 'discount', 'subtotal', 'tax', 'wht')}
    needed = {}
    for l in lines:
        a = l['amounts']
        r = rows.setdefault(l['row'], {'row': l['row'], 'product_id': l['product'].pk, 'price': l['unit_price'],
                                       'qty': ZERO, 'base_qty': ZERO, 'gross': ZERO, 'discount': ZERO,
                                       'subtotal': ZERO, 'tax': ZERO, 'wht': ZERO, 'total': ZERO})
        factor = _factor(l)
        r['qty'] += l['quantity']
        r['base_qty'] += l['quantity'] * factor
        for k in ('gross', 'discount', 'subtotal', 'tax', 'wht', 'total'):
            r[k] += a[k]
        for k in t:
            t[k] += a[k]
        if l['product'].product_type != 'SERVICE':
            needed[l['product'].pk] = needed.get(l['product'].pk, ZERO) + l['quantity'] * factor
    for b in bonus:                                       # the stock must hold the sold goods AND the bonus
        needed[b['product'].pk] = needed.get(b['product'].pk, ZERO) + b['qty']
    for r in rows.values():
        p = products[r['product_id']]
        r['service'] = p.product_type == 'SERVICE'
        r['stock'] = stock.get(p.pk, ZERO)
        r['short'] = needed.get(p.pk, ZERO) > r['stock'] and not negative_allowed(p, negative_ok)
    bonus_rows = []
    for b in bonus:
        p = b['product']
        short = needed.get(p.pk, ZERO) > b['stock'] and not negative_allowed(p, negative_ok)
        bonus_rows.append({'promotion_id': b['promotion'].pk, 'name': b['promotion'].name, 'product_id': p.pk,
                           'product_name': p.name, 'qty': b['qty'], 'max': b['max'], 'earned': b['earned'],
                           'price': b['price'], 'stock': b['stock'], 'short': short})
    from apps.tenant.accounting.taxes import DEFAULT
    from .line_taxes import resolve_deduct
    chosen = resolve_deduct(partner, _deduct(data), False)
    return {'rows': [rows[k] for k in sorted(rows)], **t, 'total': t['subtotal'] + t['tax'] - t['wht'],
            'bonus': bonus_rows, 'bonus_notes': bonus_notes, 'quotation_note': quoted_reason or '',
            'deduct_tax_id': chosen.pk if chosen is not None else '',
            'tax_note': (f'«{partner.name}» خاضع للضريبة — الضرايب حسب الصنف.' if partner.is_taxable else
                         f'«{partner.name}» مش خاضع للضريبة — الفاتورة من غير ضرايب.')}


def customer_panel(partner):
    """The customer panel of the screen — display only (the judgement is post_office_sale's, under the lock):
    balance, credit limit and what is left, the most overdue open invoice, the payment terms."""
    from .credit_control import worst_overdue
    balance = money(Decimal(str(partner.customer_balance or 0)))
    limit = money(partner.credit_limit or ZERO)
    late = worst_overdue(partner, 0)
    return {'id': partner.pk, 'name': partner.name, 'balance': balance, 'credit_limit': limit,
            'available': (max(limit - balance, ZERO) if limit > 0 else None),
            'overdue_days': late[0] if late else 0, 'overdue_invoice': late[1].invoice_number if late else '',
            'overdue_amount': late[2] if late else ZERO,
            'payment_terms_days': int(partner.payment_terms_days or 0),
            'payment_terms_basis': partner.payment_terms_basis,
            'payment_terms_label': partner.get_payment_terms_days_display() + (
                ' من نهاية الشهر' if partner.payment_terms_basis == 'MONTH_END' else '')}


CONVERT_HINT = ' — تقدر تفتحه كفاتورة بيع من المكتب وتغيّر طريقة السداد.'


def convert_quotation(quotation, user, discount_reason=None):
    """«تحويل» a quotation: the office invoice's own path, on credit, in one transaction — save_office_sale with its
    lines and quoted prices (linked to it), then post_office_sale. So every rule of a sale applies: the credit limit
    and a suspended customer («إيقاف»), no credit to the walk-in customer, a quotation confirmed, valid and for that customer,
    the discount cap, no van, the bonus earned.
    ``discount_reason``: the confirmation's «سبب الخصم», for the lines discounted above the setting.
    Returns the posted invoice; ValidationError (nothing saved) with a hint to open it as an office sale."""
    from .models import Quotation
    try:
        with transaction.atomic():
            q = Quotation.objects.select_for_update(of=('self',)).select_related('partner').get(pk=quotation.pk)
            check_quotation_open(q)
            _prices, reason = quotation_prices(q, timezone.localdate(), q.partner)
            if reason:
                raise ValidationError(f'{reason}.')
            data = {
                'partner_id': q.partner_id, 'warehouse_id': q.warehouse_id, 'quotation_id': q.pk,
                'payment': Invoice.CREDIT, 'discount_pct': q.discount_percentage,
                'notes': f'من عرض السعر رقم {q.quotation_number}',
                'deduct_tax_id': q.deduct_tax_id or '',             # the quotation's «الخصم والإضافة»
                # «سبب الخصم»: chosen once on the confirmation — kept on the lines discounted above the setting
                'lines': [{'product_id': l.product_id, 'uom_id': l.uom_id, 'qty': l.quantity, 'price': l.unit_price,
                           'discount_pct': l.discount_pct,
                           'discount_reason_id': discount_reason.pk if discount_reason else None}
                          for l in q.lines.order_by('id')],
            }
            _check_quotation_tax(q, data, user)
            draft = save_office_sale(data, user)
            return post_office_sale(draft, user)
    except ValidationError as e:
        if getattr(e, 'code', None) == 'quotation_tax':              # its own advice already
            raise
        raise ValidationError(' '.join(e.messages) + CONVERT_HINT)


def _check_quotation_tax(quotation, data, user):
    """The quotation's tax lines against the engine's for the same customer now (a rate or a type changed since, a
    customer no longer taxable): what the customer was quoted would change — refused, with the product, both rates
    and both totals."""
    from apps.tenant.accounting.taxes import compute_line_taxes
    off = None
    for l in quotation.lines.select_related('product').prefetch_related('taxes__tax_type').order_by('id'):
        had = sorted((t.tax_type_id, t.rate) for t in l.taxes.all())
        now = sorted((t.tax_type.pk, t.rate) for t in compute_line_taxes(
            l.product, quotation.partner, 'SALE', l.subtotal or ZERO, deduct_tax=quotation.deduct_tax))
        if had != now:
            off = (l, sum((r for _t, r in had), ZERO), sum((r for _t, r in now), ZERO))
            break
    if off is None:
        return
    after = money(quote_office_sale(data, user)['total'])
    before = money(quotation.total_amount or ZERO)
    line, was, rate = off
    raise ValidationError(
        f'العرض اتعمل بضريبة {was.normalize():f}% والصنف «{line.product.name}» عليه '
        f'{rate.normalize():f}% — الإجمالي هيبقى {after:,.2f} بدل {before:,.2f}. افتحه كفاتورة بيع وراجع السعر '
        f'مع العميل.', code='quotation_tax')
