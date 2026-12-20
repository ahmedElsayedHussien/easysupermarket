"""
بيع المناديب (عربيات التوزيع).

Each rep (SalesRep) has a van warehouse, a cash box (Treasury) and a source warehouse he loads from.

  طلب تحميل   PENDING → approve (approved quantities, stock checked) → APPROVED → issue → ISSUED
              (issue = one StockTransfer source → van, FIFO cost; nothing posts to the GL: same inventory account)
  طلب تفريغ   PENDING → receive (actual sound / damaged quantities) → RECEIVED
              (sound → source warehouse, damaged → the damaged warehouse when chosen)
  بيع         SALE invoice from the van warehouse; cash lands in the rep's cash box, credit on the customer
  تحصيل       receipt voucher: Dr rep cash box / Cr customer
  توريد       Dr receiving treasury/bank / Cr rep cash box; a shortage charged to the rep:
              Dr 1135 / Cr rep cash box + a shortage loan deducted from his next payroll
"""
from collections import OrderedDict
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from . import rep_day
from .models import (Invoice, InvoiceLine, LoadingOrder, LoadingOrderLine, RepCashHandover, SalesRep,
                     UnloadingOrder, UnloadingOrderLine)

from apps.tenant.core.money import line_amounts, money, unit

ZERO = Decimal('0')
CENT = Decimal('0.01')
EMPLOYEES_ACCOUNT_CODE = '1135'


def _dec(value, label):
    try:
        d = Decimal(str(value).strip().replace(',', '')) if value not in (None, '') else ZERO
    except (InvalidOperation, ValueError):
        raise ValidationError(f'{label}: رقم غير صالح.')
    if not d.is_finite() or d < 0:
        raise ValidationError(f'{label}: لازم رقم موجب.')
    return d


def rep_name(rep):
    u = rep.employee.user
    return u.get_full_name() or u.username


# ---------------------------------------------------------------------------
# Setup & balances
# ---------------------------------------------------------------------------

def default_source_warehouse(rep):
    from apps.tenant.inventory.models import Warehouse
    if rep.source_warehouse_id:
        return rep.source_warehouse
    vans = SalesRep.objects.exclude(van_warehouse=None).values('van_warehouse')
    qs = Warehouse.objects.filter(is_active=True, is_damaged=False).exclude(pk__in=vans)
    branch_id = rep.van_warehouse.branch_id if rep.van_warehouse_id else rep.employee.branch_id
    return (qs.filter(branch_id=branch_id).order_by('pk').first() if branch_id else None) or qs.order_by('pk').first()


def ensure_rep_setup(rep, create_van=False, create_treasury=False):
    """Create the rep's van warehouse and/or cash box when asked and missing."""
    from apps.tenant.accounting.models import Treasury
    from apps.tenant.core.models import Branch
    from apps.tenant.inventory.models import Warehouse
    branch = rep.employee.branch or Branch.objects.order_by('pk').first()
    changed = []
    if create_van and not rep.van_warehouse_id and branch:
        code = f'VAN-{rep.pk}'
        n = 1
        while Warehouse.objects.filter(code=code).exists():
            n += 1
            code = f'VAN-{rep.pk}-{n}'
        rep.van_warehouse = Warehouse.objects.create(branch=branch, name=f'عربية {rep_name(rep)}', code=code,
                                                     description='مخزن عربية مندوب')
        changed.append('van_warehouse')
    if rep.van_warehouse_id:
        # every van has its «توالف العربية» (damaged returns, never sold), in the van's branch
        van_branch_id = Warehouse.objects.filter(pk=rep.van_warehouse_id).values_list('branch_id', flat=True).first()
        if not rep.van_damaged_warehouse_id:
            code = f'VDMG-{rep.pk}'
            n = 1
            while Warehouse.objects.filter(code=code).exists():
                n += 1
                code = f'VDMG-{rep.pk}-{n}'
            rep.van_damaged_warehouse = Warehouse.objects.create(
                branch_id=van_branch_id, name=f'توالف عربية {rep_name(rep)}', code=code, is_damaged=True,
                description='مرتجعات تالفة مع المندوب — لحد ما تتسلّم لمخزن التوالف وتتعدم')
            changed.append('van_damaged_warehouse')
        else:
            Warehouse.objects.filter(pk=rep.van_damaged_warehouse_id).exclude(branch_id=van_branch_id).update(
                branch_id=van_branch_id)                                  # follows the van to its branch
    if create_treasury and not rep.treasury_id and branch:
        t = Treasury.objects.create(branch=branch, name=f'خزنة المندوب {rep_name(rep)}')
        t.ensure_account()
        rep.treasury = t
        changed.append('treasury')
    if changed:
        rep.save(update_fields=changed)
    return rep


def sync_rep_branch(rep):
    """The rep works in his van's branch: his employee branch follows it (set automatically when the
    van is in another branch or he has none). Returns that branch (None when nothing is set)."""
    target = rep.van_warehouse.branch if rep.van_warehouse_id else rep.employee.branch
    emp = rep.employee
    if target is not None and emp.branch_id != target.id:
        emp.branch = target
        emp.save(update_fields=['branch'])
    return target


def van_stock(warehouse, product_ids=None, sellable=False):
    """{product_id: quantity on hand (base unit)} — one query. ``sellable``: expired batches left out."""
    from django.db.models import Q
    from apps.tenant.inventory.models import InventoryBatch
    if warehouse is None:
        return {}
    qs = InventoryBatch.objects.filter(warehouse=warehouse, quantity_remaining__gt=0)
    if sellable:
        qs = qs.filter(Q(expiry_date__isnull=True) | Q(expiry_date__gte=timezone.localdate()))
    if product_ids is not None:
        qs = qs.filter(product_id__in=list(product_ids))
    return dict(qs.order_by().values('product_id').annotate(q=Sum('quantity_remaining')).values_list('product_id', 'q'))


def cash_balance(rep):
    if not rep.treasury_id:
        return ZERO
    acc = rep.treasury.ensure_account()
    return (acc.current_balance if acc else ZERO) or ZERO


def cash_balances(reps, as_of=None):
    """{rep_id: cash-box balance} for many reps in ONE query (cash-box accounts are leaf, debit-normal);
    ``as_of``: the balance at the end of that day."""
    from django.db.models import DecimalField, F
    from django.db.models.functions import Coalesce
    from apps.tenant.accounting.models import JournalEntry, JournalItem
    by_acc = {r.treasury.account_id: r.id for r in reps if r.treasury_id and r.treasury.account_id}
    items = JournalItem.objects.filter(account_id__in=list(by_acc), entry__status=JournalEntry.POSTED)
    if as_of is not None:
        items = items.filter(entry__date__lte=as_of)
    sums = dict(items.order_by().values('account_id').annotate(
                    b=Coalesce(Sum(F('debit') - F('credit'), output_field=DecimalField(max_digits=18, decimal_places=2)),
                               ZERO)).values_list('account_id', 'b'))
    return {rep_id: money(sums.get(acc) or ZERO) for acc, rep_id in by_acc.items()}


# ---------------------------------------------------------------------------
# Lines
# ---------------------------------------------------------------------------

def _product_rows(rows, allow_service=False):
    """[{'product_id','uom_id','qty'}] → OrderedDict {(product_id, uom_id): item} with product, uom, factor,
    qty, base_qty (duplicates merged)."""
    from apps.tenant.inventory.models import Product, ProductUoM
    ids = [int(r['product_id']) for r in rows if str(r.get('product_id') or '').isdigit()]
    products = Product.objects.in_bulk(ids)
    uom_ids = [int(r['uom_id']) for r in rows if str(r.get('uom_id') or '').isdigit()]
    uoms = ProductUoM.objects.select_related('uom').in_bulk(uom_ids)
    out = OrderedDict()
    for r in rows:
        if not str(r.get('product_id') or '').isdigit():
            continue
        product = products.get(int(r['product_id']))
        if product is None or not product.is_active:
            raise ValidationError('صنف غير موجود أو غير نشط.')
        qty = _dec(r.get('qty'), product.name)
        if qty <= 0:
            continue
        if product.product_type == 'SERIALIZED':
            raise ValidationError(f'"{product.name}" صنف بالسيريال — مش متاح في عربية المندوب.')
        if product.product_type == 'SERVICE' and not allow_service:
            raise ValidationError(f'"{product.name}" خدمة ومالهاش مخزون.')
        uom = uoms.get(int(r['uom_id'])) if str(r.get('uom_id') or '').isdigit() else None
        if uom is not None and uom.product_id != product.id:
            raise ValidationError(f'الوحدة مش بتاعة "{product.name}".')
        if uom is not None and uom.is_base:
            uom = None
        factor = (uom.conversion_factor if uom else Decimal('1')) or Decimal('1')
        condition = 'DAMAGED' if r.get('condition') == 'DAMAGED' else 'SOUND'
        key = (product.id, uom.id if uom else None, condition)
        if key in out:
            out[key]['qty'] += qty
            out[key]['base_qty'] += qty * factor
        else:
            out[key] = {'product': product, 'uom': uom, 'factor': factor, 'qty': qty, 'base_qty': qty * factor,
                        'condition': condition,
                        'disc': _dec(r.get('disc'), product.name),
                        'disc_type': 'amt' if r.get('disc_type') == 'amt' else 'pct',
                        'asked_price': _dec(r.get('price'), product.name) if r.get('price') not in (None, '') else None,
                        'reason_id': r.get('reason_id') or None}
    if not out:
        raise ValidationError('ضيف صنف واحد على الأقل بكمية.')
    return out


def held_in(warehouse_id, product_ids=None):
    """{product_id: base qty} in ``warehouse_id`` already promised by PENDING unloading requests: their sound
    lines when it is the van they unload, their damaged lines when it is where the damaged come from
    (damaged_from_warehouse; an old request without one takes its damaged from the van)."""
    from django.db.models import Q
    if not warehouse_id:
        return {}
    qs = UnloadingOrderLine.objects.filter(order__status=UnloadingOrder.PENDING)
    if product_ids is not None:
        qs = qs.filter(product_id__in=list(product_ids))
    out = {}
    sound = qs.filter(order__from_warehouse_id=warehouse_id)
    damaged = qs.filter(Q(order__damaged_from_warehouse_id=warehouse_id)
                        | Q(order__damaged_from_warehouse__isnull=True, order__from_warehouse_id=warehouse_id))
    for rows in (sound.order_by().values('product_id').annotate(q=Sum('sound_qty')).values_list('product_id', 'q'),
                 damaged.order_by().values('product_id').annotate(q=Sum('damaged_qty')).values_list('product_id', 'q')):
        for pid, q in rows:
            out[pid] = out.get(pid, ZERO) + (q or ZERO)
    return out


def held_by_unloading(rep, product_ids=None):
    """What open unloading requests hold in the rep's van (not in his «توالف العربية»)."""
    return held_in(rep.van_warehouse_id, product_ids)


def _free(warehouse, product_ids=None):
    """The whole stock of ``warehouse`` (expired too) minus what open unloading requests hold in it."""
    if warehouse is None:
        return {}
    have = van_stock(warehouse, product_ids)
    held = held_in(warehouse.pk, list(have))
    return {pid: q - (held.get(pid) or ZERO) for pid, q in have.items() if q - (held.get(pid) or ZERO) > 0}


def sellable_van_stock(rep, product_ids=None):
    """What the rep can still sell = min(the unexpired stock, the whole stock − what open (PENDING) unloading
    requests hold in the van). 10 in the van, 4 of them expired and held for unloading -> 6 can be sold. His
    «توالف العربية» is another warehouse and never counts. receive_unloading still checks the real stock.
    The one rule: inventory.availability (exclude_expired, minus_reserved)."""
    from apps.tenant.inventory.availability import available_map
    from apps.tenant.inventory.models import Product
    if not rep.van_warehouse_id:
        return {}
    ids = list(van_stock(rep.van_warehouse, product_ids))
    if not ids:
        return {}
    have = available_map(list(Product.objects.filter(pk__in=ids)), rep.van_warehouse, exclude_expired=True,
                         minus_reserved=True)
    return {pid: q for pid, q in have.items() if q > 0}


def unloadable_van_stock(rep, product_ids=None):
    """What the rep can still ask to unload as SOUND: the van's whole stock (expired too) minus what open
    requests already hold in it."""
    return _free(rep.van_warehouse, product_ids) if rep.van_warehouse_id else {}


def unloadable_damaged_stock(rep, product_ids=None):
    """What the rep can still ask to unload as DAMAGED: his «توالف العربية» minus what open requests hold there."""
    return _free(rep.van_damaged_warehouse, product_ids) if rep.van_damaged_warehouse_id else {}


def _check_stock(warehouse, needed, label, sellable=False, have=None):
    """needed: {product: base qty}. Raises when the warehouse (or the given ``have``) doesn't have it."""
    from apps.tenant.inventory.availability import available_map
    if have is None:
        have = available_map(list(needed), warehouse, exclude_expired=sellable)
    # a service has no stock (inventory.availability); goods move only out of what is really there — a van or a
    # warehouse never goes below zero, whatever «البيع بالسالب» says
    short = [f'"{p.name}" (المطلوب {q.normalize():f} — المتاح {(have.get(p.id) or ZERO).normalize():f})'
             for p, q in needed.items() if p.product_type != 'SERVICE' and q > (have.get(p.id) or ZERO)]
    if short:
        raise ValidationError(f'{label}: ' + '، '.join(short))


def _by_product(items):
    out = OrderedDict()
    for i in items:
        out[i['product']] = out.get(i['product'], ZERO) + i['base_qty']
    return out


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def create_loading_request(rep, rows, user=None, notes=''):
    if not rep.van_warehouse_id:
        raise ValidationError('المندوب مالوش مخزن عربية — حدده من شاشة المندوب.')
    source = default_source_warehouse(rep)
    if source is None or source.pk == rep.van_warehouse_id:
        raise ValidationError('حدد المخزن اللي المندوب بيحمّل منه.')
    items = _product_rows(rows)
    with transaction.atomic():
        order = LoadingOrder.objects.create(rep=rep, from_warehouse=source, to_warehouse=rep.van_warehouse,
                                            notes=(notes or '').strip(), requested_by=user)
        LoadingOrderLine.objects.bulk_create([
            LoadingOrderLine(order=order, product=i['product'], uom=i['uom'], conversion_factor=i['factor'],
                             requested_qty=i['qty']) for i in items.values()])
    return order


def _locked(model, pk):
    return model.objects.select_for_update(of=('self',)).get(pk=pk)


def approve_loading(order, approved, user=None):
    """approved: {line_id: qty in the line's unit} (missing = as requested)."""
    with transaction.atomic():
        order = _locked(LoadingOrder, order.pk)
        if order.status != LoadingOrder.PENDING:
            raise ValidationError('الطلب مش مستني اعتماد.')
        lines = list(order.lines.select_related('product', 'uom__uom'))
        needed = OrderedDict()
        for line in lines:
            qty = _dec(approved.get(line.id, line.requested_qty), line.product.name)
            if qty > line.requested_qty:
                raise ValidationError(f'"{line.product.name}": المعتمد أكبر من المطلوب.')
            line.approved_qty = qty
            if qty > 0:
                needed[line.product] = needed.get(line.product, ZERO) + qty * line.conversion_factor
        if not needed:
            raise ValidationError('اعتمد كمية لصنف واحد على الأقل، أو الغي الطلب.')
        _check_stock(order.from_warehouse, needed, f'الرصيد الصالح (غير المنتهي) في {order.from_warehouse.name} مش كفاية',
                     sellable=True)
        LoadingOrderLine.objects.bulk_update(lines, ['approved_qty'])
        order.status, order.approved_by, order.approved_at = LoadingOrder.APPROVED, user, timezone.now()
        order.save(update_fields=['status', 'approved_by', 'approved_at'])
    return order


def issue_loading(order, user=None):
    from apps.tenant.inventory.transfer_services import post_van_transfer as post_transfer
    with transaction.atomic():
        order = _locked(LoadingOrder, order.pk)
        if order.status != LoadingOrder.APPROVED:
            raise ValidationError('الطلب لازم يتعمد الأول قبل الصرف.')
        SalesRep.objects.select_for_update().filter(pk=order.rep_id).first()     # never during his day's close
        items = [{'product': l.product, 'uom': l.uom, 'factor': l.conversion_factor, 'qty': l.approved_qty,
                  'base_qty': l.approved_qty * l.conversion_factor}
                 for l in order.lines.select_related('product', 'uom') if (l.approved_qty or ZERO) > 0]
        try:
            doc = post_transfer(order.from_warehouse, order.to_warehouse, items, user=user,
                                notes=f'طلب تحميل {order.number} — المندوب {rep_name(order.rep)}',
                                skip_expired=True)
        except ValueError as e:
            raise ValidationError(str(e))
        order.status, order.issued_by, order.issued_at, order.transfer = LoadingOrder.ISSUED, user, timezone.now(), doc
        order.save(update_fields=['status', 'issued_by', 'issued_at', 'transfer'])
    return order


def cancel_loading(order, user=None):
    with transaction.atomic():
        order = _locked(LoadingOrder, order.pk)
        if order.status not in (LoadingOrder.PENDING, LoadingOrder.APPROVED):
            raise ValidationError('الطلب اتصرف أو اتلغى قبل كده.')
        order.status = LoadingOrder.CANCELLED
        order.save(update_fields=['status'])
    return order


# ---------------------------------------------------------------------------
# Unloading
# ---------------------------------------------------------------------------

def create_unloading_request(rep, rows, user=None, notes=''):
    """rows: [{'product_id', 'sound', 'damaged'}] in base units."""
    from apps.tenant.inventory.models import Product
    if not rep.van_warehouse_id:
        raise ValidationError('المندوب مالوش مخزن عربية.')
    target = default_source_warehouse(rep)
    if target is None or target.pk == rep.van_warehouse_id:
        raise ValidationError('حدد المخزن اللي المندوب بيحمّل منه (هيرجّع له).')
    products = Product.objects.in_bulk([int(r['product_id']) for r in rows if str(r.get('product_id') or '').isdigit()])
    lines, sound_need, damaged_need = [], OrderedDict(), OrderedDict()
    for r in rows:
        product = products.get(int(r['product_id'])) if str(r.get('product_id') or '').isdigit() else None
        if product is None:
            continue
        sound, damaged = _dec(r.get('sound'), product.name), _dec(r.get('damaged'), product.name)
        if sound + damaged <= 0:
            continue
        lines.append((product, sound, damaged))
        if sound > 0:
            sound_need[product] = sound_need.get(product, ZERO) + sound
        if damaged > 0:
            damaged_need[product] = damaged_need.get(product, ZERO) + damaged
    if not lines:
        raise ValidationError('اكتب كمية لصنف واحد على الأقل.')
    if damaged_need and not rep.van_damaged_warehouse_id:
        raise ValidationError('المندوب مالوش «توالف عربية» — كلّم الإدارة.')
    with transaction.atomic():
        SalesRep.objects.select_for_update().filter(pk=rep.pk).first()     # one reservation at a time per rep
        # sound from the van, damaged from «توالف العربية» — never what another open request already holds there
        if sound_need:
            _check_stock(rep.van_warehouse, sound_need,
                         'رصيد العربية مش كفاية (بعد اللي محجوز في طلبات تفريغ مفتوحة)',
                         have=unloadable_van_stock(rep, [p.id for p in sound_need]))
        if damaged_need:
            _check_stock(rep.van_damaged_warehouse, damaged_need,
                         'التالف اللي معاك مش كفاية (التالف بيتفرّغ من «توالف العربية» — سجّله تالف الأول)',
                         have=unloadable_damaged_stock(rep, [p.id for p in damaged_need]))
        order = UnloadingOrder.objects.create(rep=rep, from_warehouse=rep.van_warehouse, to_warehouse=target,
                                              damaged_from_warehouse=rep.van_damaged_warehouse if damaged_need else None,
                                              notes=(notes or '').strip(), requested_by=user)
        UnloadingOrderLine.objects.bulk_create([UnloadingOrderLine(order=order, product=p, sound_qty=s, damaged_qty=d,
                                                                   requested_sound=s, requested_damaged=d)
                                                for p, s, d in lines])
    return order


def receive_unloading(order, actual, user=None, damaged_warehouse=None):
    """actual: {line_id: (sound, damaged)} as counted in the warehouse (missing = as requested)."""
    from apps.tenant.inventory.transfer_services import post_van_transfer as post_transfer
    with transaction.atomic():
        order = _locked(UnloadingOrder, order.pk)
        if order.status != UnloadingOrder.PENDING:
            raise ValidationError('الطلب مش مستني استلام.')
        SalesRep.objects.select_for_update().filter(pk=order.rep_id).first()     # never during his day's close
        if damaged_warehouse is not None and damaged_warehouse.pk == order.from_warehouse_id:
            raise ValidationError('مخزن التوالف لازم يكون غير عربية المندوب.')
        lines = list(order.lines.select_related('product'))
        damaged_from = order.damaged_from_warehouse or order.from_warehouse
        needed, needed_damaged = OrderedDict(), OrderedDict()
        for line in lines:
            asked = ((line.requested_sound if line.requested_sound is not None else line.sound_qty)
                     + (line.requested_damaged if line.requested_damaged is not None else line.damaged_qty))
            s, d = actual.get(line.id, (line.sound_qty, line.damaged_qty))
            line.sound_qty, line.damaged_qty = _dec(s, line.product.name), _dec(d, line.product.name)
            counted = line.sound_qty + line.damaged_qty
            if counted > asked:
                raise ValidationError(f'"{line.product.name}": المعدود ({counted.normalize():f}) أكتر من اللي المندوب '
                                      f'طلب يفرّغه ({asked.normalize():f}) — الزيادة تتعمل بطلب تفريغ تاني.')
            # counted less: the rest stays in the van (no entry, nothing charged here — the rep's day close)
            line.shortage_qty = asked - counted
            same_store = damaged_from.pk == order.from_warehouse_id
            if line.sound_qty + (line.damaged_qty if same_store else ZERO) > 0:
                needed[line.product] = needed.get(line.product, ZERO) + line.sound_qty + (
                    line.damaged_qty if same_store else ZERO)
            if not same_store and line.damaged_qty > 0:
                needed_damaged[line.product] = needed_damaged.get(line.product, ZERO) + line.damaged_qty
        if not needed and not needed_damaged:
            raise ValidationError('مفيش كميات اتستلمت — الغي الطلب بدل كده.')
        # damaged goods never go back with the sound ones: they need their own (damaged) warehouse
        if any(l.damaged_qty > 0 for l in lines):
            if damaged_warehouse is None:
                raise ValidationError('فيه بضاعة تالفة — اختار مخزن التوالف اللي هتتسجّل فيه.')
            if damaged_warehouse.pk == order.to_warehouse_id:
                raise ValidationError('مخزن التوالف لازم يكون غير المخزن اللي السليم راجع له.')
            if not damaged_warehouse.is_damaged:
                raise ValidationError(f'"{damaged_warehouse.name}" مش مخزن توالف — اختار مخزن معلّم «مخزن توالف».')
            if SalesRep.objects.filter(van_damaged_warehouse=damaged_warehouse).exists():
                raise ValidationError(f'"{damaged_warehouse.name}" توالف عربية مندوب — التالف يتسلّم لمخزن التوالف.')
        if needed:
            _check_stock(order.from_warehouse, needed, 'رصيد العربية مش كفاية')
        if needed_damaged:
            _check_stock(damaged_from, needed_damaged, f'رصيد {damaged_from.name} مش كفاية')
        UnloadingOrderLine.objects.bulk_update(lines, ['sound_qty', 'damaged_qty', 'shortage_qty'])
        note = f'طلب تفريغ {order.number} — المندوب {rep_name(order.rep)}'

        def items(field):
            return [{'product': l.product, 'uom': None, 'factor': Decimal('1'), 'qty': getattr(l, field),
                     'base_qty': getattr(l, field)} for l in lines if getattr(l, field) > 0]
        try:
            if items('sound_qty'):
                order.transfer = post_transfer(order.from_warehouse, order.to_warehouse, items('sound_qty'),
                                               user=user, notes=note + ' (سليم)')
            if items('damaged_qty'):
                order.damaged_transfer = post_transfer(damaged_from, damaged_warehouse, items('damaged_qty'),
                                                       user=user, notes=note + ' (تالف)')
        except ValueError as e:
            raise ValidationError(str(e))
        order.damaged_warehouse = damaged_warehouse if order.damaged_transfer_id else None
        order.status, order.received_by, order.received_at = UnloadingOrder.RECEIVED, user, timezone.now()
        order.save(update_fields=['status', 'received_by', 'received_at', 'transfer', 'damaged_transfer',
                                  'damaged_warehouse'])
    return order


def _one_product_qty(product_id, qty):
    from apps.tenant.inventory.models import Product
    product = Product.objects.filter(pk=product_id if str(product_id or '').isdigit() else 0).first()
    if product is None:
        raise ValidationError('اختار الصنف.')
    q = _dec(qty, product.name)
    if q <= 0:
        raise ValidationError('اكتب الكمية.')
    return product, q


def _reason(reason):
    reason = (reason or '').strip()
    if len(reason) < 3:
        raise ValidationError('اكتب السبب.')
    return reason[:255]


def mark_damaged(rep, product_id, qty, reason, user=None):
    """«سجّله تالف»: goods broken in the van move to the rep's «توالف العربية» right away (never sold again
    unless a supervisor approves bringing them back). A reason is required; shown in the rep's day."""
    from apps.tenant.core.modules import require_module
    from apps.tenant.inventory.transfer_services import post_van_transfer as post_transfer
    from .models import VanConditionChange
    require_module('damaged')
    product, q = _one_product_qty(product_id, qty)
    reason = _reason(reason)
    if not rep.van_warehouse_id or not rep.van_damaged_warehouse_id:
        raise ValidationError('المندوب لازم يكون ليه عربية و«توالف عربية» — كلّم الإدارة.')
    with transaction.atomic():
        rep_day.gate(rep)                          # locks the rep; refused while his day is being closed
        _check_stock(rep.van_warehouse, {product: q}, 'رصيد العربية مش كفاية (بعد اللي محجوز في طلبات تفريغ مفتوحة)',
                     have=unloadable_van_stock(rep, [product.id]))
        try:
            transfer = post_transfer(rep.van_warehouse, rep.van_damaged_warehouse, [
                {'product': product, 'uom': None, 'factor': Decimal('1'), 'qty': q, 'base_qty': q}],
                user=user, notes=f'سجّله تالف — {rep_name(rep)}: {reason}')
        except ValueError as e:
            raise ValidationError(str(e))
        return VanConditionChange.objects.create(
            rep=rep, kind=VanConditionChange.MARK_DAMAGED, status=VanConditionChange.DONE, product=product,
            quantity=q, reason=reason, transfer=transfer, requested_by=user, decided_by=user,
            decided_at=timezone.now())


def _restorable(rep, product):
    """Damaged goods the rep can still ask to bring back: «توالف العربية» minus what open unloading requests
    and other open «رجّعه للسليم» requests already hold."""
    from .models import VanConditionChange
    free = unloadable_damaged_stock(rep, [product.id]).get(product.id) or ZERO
    asked = VanConditionChange.objects.filter(rep=rep, product=product, kind=VanConditionChange.RESTORE_SOUND,
                                              status=VanConditionChange.PENDING).aggregate(q=Sum('quantity'))['q']
    return free - (asked or ZERO)


def request_restore(rep, product_id, qty, reason, user=None):
    """«رجّعه للسليم»: the rep asks; nothing moves until a supervisor approves."""
    from .models import VanConditionChange
    product, q = _one_product_qty(product_id, qty)
    reason = _reason(reason)
    if not rep.van_damaged_warehouse_id:
        raise ValidationError('المندوب مالوش «توالف عربية».')
    with transaction.atomic():
        SalesRep.objects.select_for_update().filter(pk=rep.pk).first()
        left = _restorable(rep, product)
        if q > left:
            raise ValidationError(f'"{product.name}": التالف اللي معاك ينفع يرجع منه {max(left, ZERO).normalize():f} بس.')
        return VanConditionChange.objects.create(rep=rep, kind=VanConditionChange.RESTORE_SOUND, product=product,
                                                 quantity=q, reason=reason, requested_by=user)


def decide_restore(change, approve, user=None):
    """A supervisor approves (the goods move back into the van, sellable) or rejects a «رجّعه للسليم» request."""
    from apps.tenant.inventory.transfer_services import post_van_transfer as post_transfer
    from .models import VanConditionChange
    with transaction.atomic():
        change = VanConditionChange.objects.select_for_update().select_related('rep', 'product').get(pk=change.pk)
        if change.kind != VanConditionChange.RESTORE_SOUND or change.status != VanConditionChange.PENDING:
            raise ValidationError('الطلب ده اتقرر قبل كده.')
        rep = SalesRep.objects.select_for_update().get(pk=change.rep_id)
        if approve:
            free = unloadable_damaged_stock(rep, [change.product_id]).get(change.product_id) or ZERO
            if change.quantity > free:
                raise ValidationError(f'التالف اللي مع المندوب من "{change.product.name}" دلوقتي {free.normalize():f} بس.')
            try:
                change.transfer = post_transfer(rep.van_damaged_warehouse, rep.van_warehouse, [
                    {'product': change.product, 'uom': None, 'factor': Decimal('1'), 'qty': change.quantity,
                     'base_qty': change.quantity}], user=user,
                    notes=f'رجّعه للسليم — {rep_name(rep)}: {change.reason}')
            except ValueError as e:
                raise ValidationError(str(e))
        change.status = VanConditionChange.DONE if approve else VanConditionChange.REJECTED
        change.decided_by, change.decided_at = user, timezone.now()
        change.save(update_fields=['status', 'transfer', 'decided_by', 'decided_at'])
    return change


def cancel_unloading(order, user=None):
    with transaction.atomic():
        order = _locked(UnloadingOrder, order.pk)
        if order.status != UnloadingOrder.PENDING:
            raise ValidationError('الطلب اتستلم أو اتلغى قبل كده.')
        order.status = UnloadingOrder.CANCELLED
        order.save(update_fields=['status'])
    return order


# ---------------------------------------------------------------------------
# Selling & collecting (rep app)
# ---------------------------------------------------------------------------

def _cash_customer():
    from apps.tenant.partners.models import Partner
    return Partner.cash_customer()


def price_cart(rep, user, rows, partner=None, invoice_disc=ZERO, invoice_disc_type='pct', bonus=None):
    """Server prices for the cart — used by the on-screen quote AND by saving, so both always agree.

    Discounts may be a % or a fixed amount (EGP), per line and on the whole invoice. Everything is turned
    into one exact discount AMOUNT per line (InvoiceLine.discount_fixed); a fixed invoice discount is spread
    over the lines by their value (the last line takes the rounding rest, so the sum is exact). VAT per line
    from the product; withholding tax (خصم وإضافة) when the customer is subject to it. (A return: price_return.)"""
    from apps.tenant.core.models import SystemSetting
    from .sale_rules import max_discount_pct_for, unit_price_for
    Q4, HUNDRED = Decimal('0.0001'), Decimal('100')
    invoice_disc = _dec(invoice_disc, 'خصم الفاتورة')
    if invoice_disc_type == 'pct' and invoice_disc > HUNDRED:
        raise ValidationError('خصم الفاتورة لازم يكون بين 0 و 100%.')
    setting = SystemSetting.get_settings()
    cap = max_discount_pct_for(user, setting)
    can_edit_price = bool(getattr(setting, 'rep_allow_price_edit', False))
    margin = Decimal(str(getattr(setting, 'rep_price_margin_percent', 0) or 0))
    items = list((_product_rows(rows, allow_service=True) if rows else {}).values())
    branch = rep.van_warehouse.branch if rep.van_warehouse_id else None
    customer = partner or _cash_customer()
    # the taxes: the engine's (accounting.taxes) — the customer «خاضع» or not, his default «الخصم والإضافة»
    with_wht = bool(customer.is_taxable and customer.default_deduct_tax_id)

    # 1) price & the line's own discount
    for i in items:
        p = i['product']
        i['price'], i['min_price'] = unit_price_for(p, i['uom'], customer, branch, i['qty'])
        i['list_price'] = i['price']
        asked = i.get('asked_price')
        if asked is not None and can_edit_price and asked != i['price']:      # the rep typed his own price
            if margin > 0 and i['price'] > 0 and abs(asked - i['price']) * HUNDRED / i['price'] > margin + Decimal('0.01'):
                raise ValidationError(f'"{p.name}": السعر ({asked:.2f}) خارج الهامش المسموح '
                                      f'(±{margin.normalize():f}% من {i["price"]:.2f}).')
            i['price'] = asked
        i['gross'] = i['qty'] * i['price']                 # exact: money is rounded once, per figure (below)
        val = i.get('disc') or ZERO
        if i.get('disc_type') == 'amt':
            if val > i['gross']:
                raise ValidationError(f'"{p.name}": الخصم ({val:.2f}) أكبر من قيمة الصنف ({i["gross"]:.2f}).')
            i['line_disc'] = money(val)
        else:
            if val > HUNDRED:
                raise ValidationError(f'"{p.name}": الخصم لازم يكون بين 0 و 100%.')
            i['line_disc'] = money(i['gross'] * val / HUNDRED)
    # 2) the invoice discount on what is left of each line
    rest = [i['gross'] - i['line_disc'] for i in items]
    base = sum(rest, ZERO)
    if invoice_disc_type == 'amt':
        if invoice_disc > base:
            raise ValidationError(f'خصم الفاتورة ({invoice_disc:.2f}) أكبر من قيمتها ({base:.2f}).')
        invoice_disc = money(invoice_disc)
        shares, left = [], invoice_disc
        for n, r in enumerate(rest):
            s = left if n == len(rest) - 1 else money(invoice_disc * r / base) if base else ZERO
            shares.append(s)
            left -= s
    else:
        shares = [money(r * invoice_disc / HUNDRED) for r in rest]

    lines, t = [], {k: ZERO for k in ('gross', 'discount', 'subtotal', 'tax', 'wht')}
    taxes = {}
    for i, share in zip(items, shares):
        p = i['product']
        disc = min(i['line_disc'] + share, money(i['gross']))
        eff = unit(disc * HUNDRED / i['gross']) if i['gross'] else ZERO
        if cap is not None and eff > cap + Decimal('0.01'):
            raise ValidationError(f'"{p.name}": الخصم ({eff:.2f}%) أكبر من المسموح لك ({cap.normalize():f}%).')
        # the net as InvoiceLine.save() makes it (discount_fixed=disc); the taxes are the engine's — the rep sees the
        # figures the invoice is saved with (line_taxes.apply_invoice_taxes)
        a = line_amounts(i['qty'], i['price'], discount_fixed=disc)
        disc, sub = a['discount'], a['subtotal']
        from .line_taxes import engine_amounts
        rate, tax, wht_rate, wht = engine_amounts(p, customer, 'SALE', sub)
        if (i['min_price'] > 0 and i['qty'] and sub / i['qty'] < i['min_price'] - Decimal('0.005')
                and not user.has_perm('inventory.sell_below_min_price')):
            raise ValidationError(f'"{p.name}": السعر بعد الخصم أقل من أدنى سعر بيع ({i["min_price"]:.2f}).')
        lines.append({**i, 'disc_amount': disc, 'disc_pct': eff, 'discount': disc, 'subtotal': sub, 'tax_rate': rate,
                      'tax': tax, 'wht_rate': wht_rate, 'wht': wht, 'total': sub + tax - wht})
        for k, v in (('gross', i['gross']), ('discount', disc), ('subtotal', sub), ('tax', tax), ('wht', wht)):
            t[k] += v
        if rate:
            taxes[rate] = taxes.get(rate, ZERO) + tax
    bonus_lines, bonus_notes = _cart_bonus(rep, items, customer, branch, bonus)
    return {'lines': lines, **t, 'taxes': sorted(taxes.items()), 'with_wht': with_wht,
            'total': t['subtotal'] + t['tax'] - t['wht'],             # sums of 2-place figures: exact
            'invoice_disc': invoice_disc if invoice_disc_type == 'pct' else ZERO,
            'bonus': bonus_lines, 'bonus_notes': bonus_notes}


def _cart_bonus(rep, items, customer, branch, asked=None):
    """«🎁 بونص» the cart earns (promotions of the rep app, his branch, today), never more than the van holds after
    the sold quantities: a shortfall lowers the bonus with a note. ``asked`` {promotion_id: qty}: the rep may lower
    or remove a bonus (0), never raise it — the server refuses. Prices: the paid line's (per base unit) else the
    customer's sale price. Free in any case (discount 100%)."""
    from apps.tenant.pricing.promotions import REP_APP, compute_bonus
    from .sale_rules import unit_price_for
    if not rep.van_warehouse_id or not items:
        return [], []
    earned = compute_bonus([{'product_id': i['product'].pk, 'base_qty': i['base_qty']} for i in items],
                           branch.pk if branch else None, REP_APP, timezone.localdate())
    if not earned:
        return [], []
    asked = {str(k): v for k, v in (asked or {}).items()}
    have = sellable_van_stock(rep, [e['free_product'].pk for e in earned])
    used = {}
    for i in items:
        used[i['product'].pk] = used.get(i['product'].pk, ZERO) + i['base_qty']
    lines, notes = [], []
    for e in earned:
        promo, product = e['promotion'], e['free_product']
        room = max((have.get(product.pk) or ZERO) - used.get(product.pk, ZERO), ZERO)
        top = min(e['free_qty'], room)
        if top < e['free_qty']:
            notes.append(f'البونص المستحق {e["free_qty"].normalize():f} — الموجود في العربية {room.normalize():f} '
                         f'({product.name}).')
        qty = top
        if str(promo.pk) in asked:
            qty = _dec(asked[str(promo.pk)], 'كمية البونص')
            if qty < 0:
                raise ValidationError('كمية البونص مينفعش تكون بالسالب.')
            if qty > top:
                raise ValidationError(f'مينفعش تزوّد البونص: «{promo.name}» أقصاه {top.normalize():f}.')
        used[product.pk] = used.get(product.pk, ZERO) + qty
        paid = next((i for i in items if i['product'].pk == product.pk), None)
        if paid is not None:
            price = paid['price'] / (paid['base_qty'] / paid['qty']) if paid['qty'] else paid['price']
        else:
            price = unit_price_for(product, None, customer, branch, Decimal('1'))[0]
        lines.append({'promotion': promo, 'product': product, 'qty': qty, 'max': top, 'earned': e['free_qty'],
                      'price': unit(price)})
    return lines, notes


def returnable_for(partner, product_ids=None, rep=None):
    """{product_id: base qty the customer can still return} = bought − already returned. For display (and before a
    rep cancels a sale); a return itself is judged line by line (return_rules).
    With ``rep``: only that rep's own invoices (never POS or another rep's sales). Goods only."""
    from django.db.models import Case, DecimalField, When
    from django.db.models.functions import Coalesce
    qs = InvoiceLine.objects.filter(is_bonus=False, invoice__partner=partner, invoice__status=Invoice.POSTED,
                                    invoice__invoice_type__in=[Invoice.SALE, Invoice.RETURN_SALE]).exclude(
        product__product_type__in=['SERVICE', 'SERIALIZED'])
    if rep is not None:
        qs = qs.filter(invoice__sales_rep=rep)
    if product_ids is not None:
        qs = qs.filter(product_id__in=list(product_ids))
    base = F('quantity') * Coalesce(F('conversion_factor'), F('uom__conversion_factor'), Decimal('1'))
    money_field = DecimalField(max_digits=20, decimal_places=4)
    rows = qs.order_by().values('product_id').annotate(
        sold=Coalesce(Sum(Case(When(invoice__invoice_type=Invoice.SALE, then=base), default=0, output_field=money_field)), ZERO),
        back=Coalesce(Sum(Case(When(invoice__invoice_type=Invoice.RETURN_SALE, then=base), default=0,
                               output_field=money_field)), ZERO))
    return {r['product_id']: max(r['sold'] - r['back'], ZERO) for r in rows if r['sold'] - r['back'] > 0}


def returnable_invoices(rep, partner):
    """The rep's own posted sales to this customer that still have something to give back, newest first: [{'invoice',
    'lines': [InvoiceLine with .left]}] — what he picks the invoice of a return from. Goods only; a bonus goes back
    by itself with its goods."""
    from .return_rules import left_to_return
    lines = (InvoiceLine.objects.filter(invoice__sales_rep=rep, invoice__partner=partner, invoice__status=Invoice.POSTED,
                                        invoice__invoice_type=Invoice.SALE, is_bonus=False,
                                        quantity__gt=F('returned_quantity'))
             .exclude(product__product_type__in=['SERVICE', 'SERIALIZED'])
             .select_related('invoice', 'product__category', 'uom__uom').order_by('-invoice__date', '-invoice_id', 'id'))
    out = OrderedDict()
    for line in lines:
        line.left = left_to_return(line)
        out.setdefault(line.invoice_id, {'invoice': line.invoice, 'lines': []})['lines'].append(line)
    return list(out.values())


def _return_invoice(rep, partner, invoice):
    """The invoice the rep chose (an Invoice or its id): his own posted sale to this customer, or refused."""
    pk = getattr(invoice, 'pk', invoice)
    if not str(pk or '').isdigit():
        raise ValidationError('اختار الفاتورة اللي العميل بيرجّع منها، أو «بدون فاتورة».')
    found = Invoice.objects.filter(pk=int(pk), sales_rep=rep, partner=partner, invoice_type=Invoice.SALE,
                                   status=Invoice.POSTED).first()
    if found is None:
        raise ValidationError('الفاتورة دي مش من فواتيرك المرحّلة للعميل ده.')
    return found


def _invoice_return_items(rows, invoice):
    """The cart rows matched to the lines of ``invoice``: each row by its 'line_id', or by its product when the invoice
    has one line of it in that unit. A product that is not in the invoice is refused. Quantities are in the line's own
    unit (as the office return); the same line and condition twice is one row."""
    from .return_rules import check_left_to_return
    own = list(invoice.lines.filter(is_bonus=False).select_related('product', 'uom'))
    by_id = {str(ln.pk): ln for ln in own}
    items, asked = OrderedDict(), {}
    for r in rows:
        if r.get('line_id'):
            line = by_id.get(str(r['line_id']))
        else:
            mine = [ln for ln in own if str(ln.product_id) == str(r.get('product_id') or '')]
            unit_id = str(r.get('uom_id') or '')
            same = [ln for ln in mine if (str(ln.uom_id) == unit_id if unit_id else ln.factor == 1)]
            if mine and len(same) != 1:
                raise ValidationError(f'"{mine[0].product.name}": اختار سطر الفاتورة اللي بيرجع منه.')
            line = same[0] if same else None
        if line is None:
            raise ValidationError('الصنف ده مش في الفاتورة دي — اختار فاتورة تانية أو مرتجع بدون فاتورة.')
        if line.product.product_type == 'SERVICE':
            raise ValidationError('الخدمات مالهاش مرتجع.')
        if line.product.product_type == 'SERIALIZED':
            raise ValidationError('الأصناف بالسيريال مرتجعها من الإدارة.')
        qty = _dec(r.get('qty'), line.product.name)
        if qty <= 0:
            continue
        condition = InvoiceLine.DAMAGED if r.get('condition') == 'DAMAGED' else InvoiceLine.SOUND
        before = asked.get(line.pk, line.returned_quantity)
        check_left_to_return(line, qty, already=before)
        asked[line.pk] = before + qty
        key = (line.pk, condition)
        if key in items:
            items[key]['qty'] += qty
        else:
            items[key] = {'original_line': line, 'product': line.product, 'uom': line.uom, 'factor': line.factor,
                          'qty': qty, 'condition': condition}
    return list(items.values())


def price_return(rep, rows, partner, invoice=None):
    """Server prices of what a customer gives back to the rep — the on-screen quote AND the saving. ``invoice``: the
    one chosen (each row against its line, at the line's price and taxes); None = without invoice. Every price is
    sale_rules.return_unit_price: a price or a discount sent by the phone is ignored."""
    from .line_taxes import engine_amounts
    from .sale_rules import return_unit_price
    branch = rep.van_warehouse.branch if rep.van_warehouse_id else None
    customer = partner or _cash_customer()
    if invoice is not None:
        items = _invoice_return_items(rows, invoice)
    else:
        items = list(_product_rows(rows, allow_service=True).values()) if rows else []
    if not items:
        raise ValidationError('ضيف صنف واحد على الأقل بكمية.')
    lines, t, taxes, given = [], {k: ZERO for k in ('gross', 'discount', 'subtotal', 'tax', 'wht')}, {}, {}
    for i in items:
        line, before = i.get('original_line'), None
        if line is not None:
            before = given.get(line.pk, line.returned_quantity)
            given[line.pk] = before + i['qty']
        price, fixed, pct = return_unit_price(i['product'], i['uom'], customer, branch, i['qty'], original_line=line,
                                              already=before)
        a = line_amounts(i['qty'], price, discount_pct=pct, discount_fixed=fixed)
        sub = a['subtotal']
        rate, tax, wht_rate, wht = engine_amounts(i['product'], customer, 'RETURN_SALE', sub, original_line=line)
        lines.append({**i, 'base_qty': i['qty'] * i['factor'], 'price': price, 'list_price': price, 'gross': a['gross'],
                      'disc_amount': a['discount'],
                      'disc_pct': unit(a['discount'] * 100 / a['gross']) if a['gross'] else ZERO,
                      'discount': a['discount'], 'subtotal': sub, 'tax_rate': rate, 'tax': tax, 'wht_rate': wht_rate,
                      'wht': wht, 'total': sub + tax - wht})
        for k, v in (('gross', a['gross']), ('discount', a['discount']), ('subtotal', sub), ('tax', tax), ('wht', wht)):
            t[k] += v
        if rate:
            taxes[rate] = taxes.get(rate, ZERO) + tax
    return {'lines': lines, **t, 'taxes': sorted(taxes.items()), 'total': t['subtotal'] + t['tax'] - t['wht'],
            'invoice_disc': invoice.discount_percentage if invoice is not None else ZERO, 'bonus': [], 'bonus_notes': []}


def _new_invoice(rep, user, kind, partner, cart, notes, **extra):
    """A draft of the rep app with its lines and taxes. A return's rows carrying their invoice line go through
    return_rules.add_return_line — the office return's own function."""
    from apps.tenant.services.invoice_service import confirm_invoice
    from .return_rules import add_return_line
    invoice = Invoice.objects.create(
        source=Invoice.SOURCE_REP_APP,                        # the rep app: sales and returns (with or without invoice)
        invoice_type=kind, branch=rep.van_warehouse.branch, warehouse=rep.van_warehouse, partner=partner,
        date=timezone.localdate(), status=Invoice.DRAFT, cashier=user, sales_rep=rep,
        discount_percentage=cart['invoice_disc'], notes=(notes or '').strip()[:500] or
        f'{"بيع" if kind == Invoice.SALE else "مرتجع"} مندوب — {rep_name(rep)}', **extra)
    from apps.tenant.core import reasons
    reason_above = reasons.discount_threshold()
    for l in cart['lines']:
        if l.get('original_line') is not None:
            add_return_line(invoice, l['original_line'].pk, l['qty'], l.get('condition'))
            continue
        discount_reason = None
        if kind == Invoice.SALE and reasons.discount_needs_reason(l['disc_pct'], reason_above):   # أسباب الحركات
            discount_reason = reasons.required(reasons.DISCOUNT, l.get('reason_id'),
                                               f'سبب خصم "{l["product"].name}" ({l["disc_pct"]:.2f}%)')
        InvoiceLine.objects.create(invoice=invoice, product=l['product'], quantity=l['qty'], unit_price=l['price'],
                                   discount_reason=discount_reason,
                                   list_price=l.get('list_price') if kind == Invoice.SALE else None,
                                   discount_fixed=l['disc_amount'], discount_pct=money(min(l['disc_pct'], Decimal('100'))),
                                   uom=l['uom'],
                                   return_condition=(l.get('condition') or InvoiceLine.SOUND)
                                   if kind == Invoice.RETURN_SALE else InvoiceLine.SOUND)
    from .line_taxes import apply_invoice_taxes
    apply_invoice_taxes(invoice)                     # the engine: the customer's taxes and «الخصم والإضافة»
    return invoice, confirm_invoice


def _assigned_only():
    from apps.tenant.core.models import SystemSetting
    return bool(getattr(SystemSetting.get_settings(), 'rep_sell_assigned_only', False))


def check_rep_customer(rep, partner, action='sale'):
    """«المندوب يبيع لعملائه بس» (SystemSetting.rep_sell_assigned_only), for the rep app's services only — never the
    POS, the shop or confirm_invoice. A customer of ANOTHER rep is refused; his own, an unassigned customer and the
    walk-in «عميل نقدي» are allowed. A collection is also allowed from anyone owing on this rep's invoices."""
    if partner is None or not partner.sales_rep_id or partner.sales_rep_id == rep.pk or not _assigned_only():
        return
    if action == 'collect':
        from apps.tenant.accounting.allocation_services import open_invoices
        rows = (open_invoices([partner], 'SALE').get(partner.pk) or {}).get('rows') or []
        if any(r['invoice'].sales_rep_id == rep.pk and r['outstanding'] > 0 for r in rows):
            return
    raise ValidationError(f'العميل ده تبع المندوب {partner.sales_rep}.')


def _check_bonus_seen(current, seen, asked):
    """The bonus the rep SAW on his screen when he pressed «حفظ» ({promotion_id: qty}) must still be there: a
    promotion stopped (or a van that no longer holds the bonus) since the quote must not save the invoice without
    it unnoticed — refused with a message to review it."""
    if not seen:
        return
    from apps.tenant.pricing.models import Promotion
    asked = {str(k): v for k, v in (asked or {}).items()}
    now = {str(b['promotion'].pk): b for b in current}
    for pid, qty in seen.items():
        shown = _dec(qty, 'كمية البونص')
        if shown <= 0:
            continue
        b = now.get(str(pid))
        if b is None:
            name = Promotion.objects.filter(pk=pid).values_list('name', flat=True).first() or 'البونص'
            raise ValidationError(f'العرض «{name}» مبقاش شغّال — البونص اتشال، راجع الفاتورة واحفظ تاني.')
        if b['qty'] < shown and str(pid) not in asked:
            raise ValidationError(f'بونص «{b["promotion"].name}» اتغيّر ({b["qty"].normalize():f} بدل '
                                  f'{shown.normalize():f}) — راجع الفاتورة واحفظ تاني.')


def rep_sale(rep, user, rows, partner=None, payment='CASH', paid_amount=None, discount_pct=ZERO, notes='',
             due_date=None, discount_type='pct', idempotency_key=None, bonus=None, bonus_seen=None):
    """Sell from the van. payment: CASH | CREDIT | PARTIAL (paid_amount cash, the rest on credit).
    Prices come from the pricing engine (never from the phone); stock must be in the van."""
    from apps.tenant.core.idempotency import find_by_idempotency_key, parse_idempotency_key, run_idempotent
    from .sale_rules import is_generic_cash_customer
    parsed_key = parse_idempotency_key(idempotency_key)
    existing = find_by_idempotency_key(Invoice, parsed_key)
    if existing is not None:
        return existing
    if not rep.van_warehouse_id or not rep.treasury_id:
        raise ValidationError('المندوب لازم يكون ليه مخزن عربية وخزنة — كلّم الإدارة.')
    if payment not in ('CASH', 'CREDIT', 'PARTIAL'):
        raise ValidationError('طريقة دفع غير معروفة.')
    if partner is not None and partner.is_rep_shortage:
        raise ValidationError('«عجز مبيعات» مش عميل تبيع له — فواتير العجز بيعملها المحاسب.')
    real_customer = partner is not None and not is_generic_cash_customer(partner)
    if payment != 'CASH' and not real_customer:
        raise ValidationError('البيع الآجل لازم يكون لعميل مسجّل.')
    if real_customer:
        check_rep_customer(rep, partner, 'sale')
    partner = partner or _cash_customer()
    cart = price_cart(rep, user, rows, partner, discount_pct, discount_type, bonus=bonus)
    if not cart['lines']:
        raise ValidationError('ضيف صنف واحد على الأقل بكمية.')
    goods = _by_product([l for l in cart['lines'] if l['product'].product_type != 'SERVICE'])
    _check_bonus_seen(cart['bonus'], bonus_seen, bonus)
    for b in cart['bonus']:                                       # the van must hold the sold goods AND the bonus
        if b['qty'] > 0:
            goods[b['product']] = goods.get(b['product'], ZERO) + b['qty']
    _check_stock(rep.van_warehouse, goods, 'رصيد العربية مش كفاية (بعد اللي محجوز في طلبات تفريغ مفتوحة)',
                 have=sellable_van_stock(rep, [p.id for p in goods]))
    total = cart['total']
    if payment == 'CASH':
        cash = total
    elif payment == 'CREDIT':
        cash = ZERO
    else:
        cash = money(_dec(paid_amount, 'المدفوع'))
        if cash >= total:
            raise ValidationError('المدفوع مغطّي الفاتورة كلها — اختار نقدي.')
    credit = total - cash

    def _create_sale(idem_key):
        with transaction.atomic():
            # the same lock as create_unloading_request: a sale and an unloading request at the same moment
            # cannot both count the same goods. Opens the rep's day, or refuses while it is being closed (قفل اليوم)
            rep_day.gate(rep)
            _check_stock(rep.van_warehouse, goods, 'رصيد العربية مش كفاية (بعد اللي محجوز في طلبات تفريغ مفتوحة)',
                         have=sellable_van_stock(rep, [p.id for p in goods]))
            # حد الآجل and حد ائتمان العميل: checked by confirm_invoice below, under this same lock (no user passed:
            # never overridden from the van)
            invoice, confirm = _new_invoice(rep, user, Invoice.SALE, partner, cart, notes, treasury=rep.treasury,
                                            payment_type='CASH', due_date=due_date if credit > 0 else None,
                                            idempotency_key=idem_key)
            invoice.payment_type = 'CASH' if credit == 0 else ('CREDIT' if cash == 0 else 'SPLIT')
            invoice.paid_cash, invoice.paid_credit = cash, credit
            invoice.save(update_fields=['payment_type', 'paid_cash', 'paid_credit', 'updated_at'])
            from .bonus import make_bonus_line
            for b in cart['bonus']:                               # check_bonus_lines (confirm) has the last word
                if b['qty'] > 0:
                    make_bonus_line(invoice, b['promotion'], b['qty'])
            if cart['bonus']:
                from .line_taxes import apply_invoice_taxes
                apply_invoice_taxes(invoice)                 # the bonus lines' taxes too (0: their net is 0)
            return confirm(invoice.id)

    obj, _ = run_idempotent(Invoice, parsed_key, _create_sale)
    return obj


def rep_return(rep, user, rows, partner, refund='CREDIT', notes='', invoice=None, without_invoice=False,
               idempotency_key=None, customer_has_bonus=True, reason=None):
    """A customer gives goods back to the rep: they go back into the van. Only a registered customer.

    ``invoice``: the rep's own posted sale to him that the goods come back from (never picked by itself): each line
    against its invoice line, never more than what is left on it, at the invoice's price and taxes — the office
    return's rules (return_rules.add_return_line). Or ``without_invoice`` (when the setting allows it): at the last
    price he bought at. The refund: in cash from the rep's box (if it holds enough, and never more than what was paid
    on the invoice) or off the customer's balance."""
    from apps.tenant.core.idempotency import find_by_idempotency_key, parse_idempotency_key, run_idempotent
    from .sale_rules import is_generic_cash_customer
    parsed_key = parse_idempotency_key(idempotency_key)
    existing = find_by_idempotency_key(Invoice, parsed_key)
    if existing is not None:
        return existing
    if not rep.van_warehouse_id or not rep.treasury_id:
        raise ValidationError('المندوب لازم يكون ليه مخزن عربية وخزنة — كلّم الإدارة.')
    if partner is None or is_generic_cash_customer(partner):
        raise ValidationError('المرتجع لازم يكون لعميل مسجّل.')
    if refund not in ('CASH', 'CREDIT'):
        raise ValidationError('طريقة الرد غير معروفة.')
    parent = None if without_invoice else _return_invoice(rep, partner, invoice)
    cart = price_return(rep, rows, partner, parent)
    if any(l['product'].product_type == 'SERVICE' for l in cart['lines']):
        raise ValidationError('الخدمات مالهاش مرتجع.')
    if any(l.get('condition') == 'DAMAGED' for l in cart['lines']):
        from apps.tenant.core.modules import require_module
        require_module('damaged')
    if any(l.get('condition') == 'DAMAGED' for l in cart['lines']) and not rep.van_damaged_warehouse_id:
        raise ValidationError('المندوب مالوش «توالف عربية» للمرتجع التالف — كلّم الإدارة تفتح شاشة المندوب وتحفظها.')
    if without_invoice:
        # no original invoice to prove it is his: another rep's customer is refused (with an invoice, it is his own)
        check_rep_customer(rep, partner, 'return')
        from apps.tenant.core.models import SystemSetting
        setting = SystemSetting.get_settings()
        if not getattr(setting, 'rep_allow_return_without_invoice', False):
            raise ValidationError('المرتجع بدون فاتورة مقفول — كلّم الإدارة.')
        cap = Decimal(str(getattr(setting, 'rep_return_without_invoice_max', 0) or 0))
        if cap > 0 and cart['total'] > cap:
            raise ValidationError(f'المرتجع بدون فاتورة حده الأقصى {cap:.2f} — ده {cart["total"]:.2f}.')
        notes = ('مرتجع بدون فاتورة — ' + (notes or '').strip()).strip(' —')
    if refund == 'CASH' and cash_balance(rep) < cart['total']:
        raise ValidationError(f'خزنتك فيها {cash_balance(rep):.2f} بس — مش كفاية ترد {cart["total"]:.2f} نقدي. '
                              'اختار «خصم من حساب العميل».')

    def _create_return(idem_key):
        with transaction.atomic():
            rep_day.gate(rep)
            if parent is not None:                  # returns of one invoice wait for each other (as the office's)
                locked = Invoice.objects.select_for_update(of=('self',)).get(pk=parent.pk)
                if locked.status != Invoice.POSTED:
                    raise ValidationError('الفاتورة الأصلية لم تعد مرحّلة.')
                if refund == 'CASH':
                    from .return_rules import money_refund_allowance
                    allowed = money_refund_allowance(locked)
                    if cart['total'] > allowed + Decimal('0.01'):
                        raise ValidationError(f'المدفوع على الفاتورة دي والمتاح يترد نقدي {allowed:.2f} بس — '
                                              'اختار «خصم من حساب العميل».')
            ret, confirm = _new_invoice(rep, user, Invoice.RETURN_SALE, partner, cart, notes, payment_type=refund,
                                        treasury=rep.treasury if refund == 'CASH' else None, parent_invoice=parent,
                                        idempotency_key=idem_key, return_reason=reason)
            from .bonus import add_required_bonus_returns       # the bonus that must come back with it
            add_required_bonus_returns(ret, customer_has_bonus=customer_has_bonus)
            from .line_taxes import apply_invoice_taxes
            apply_invoice_taxes(ret)
            return confirm(ret.id)

    obj, _ = run_idempotent(Invoice, parsed_key, _create_return)
    return obj


def rep_collect(rep, user, partner, amount, notes='', idempotency_key=None):
    """Cash collected from a customer by the rep (receipt voucher into the rep's cash box). Nothing is settled by
    itself: the voucher stays «تحت الحساب» until the accountant settles it (التسويات المعلّقة)."""
    from apps.tenant.accounting.models import Voucher
    from apps.tenant.core.idempotency import find_by_idempotency_key, parse_idempotency_key, run_idempotent
    parsed_key = parse_idempotency_key(idempotency_key)
    existing = find_by_idempotency_key(Voucher, parsed_key)
    if existing is not None:
        return existing
    amount = money(_dec(amount, 'المبلغ'))
    if amount <= 0:
        raise ValidationError('اكتب المبلغ المحصّل.')
    if not rep.treasury_id:
        raise ValidationError('المندوب مالوش خزنة — كلّم الإدارة.')
    if partner is None or not partner.receivable_account_id:
        raise ValidationError('اختار العميل.')
    check_rep_customer(rep, partner, 'collect')

    def _create_voucher(idem_key):
        with transaction.atomic():
            rep_day.gate(rep)
            v = Voucher.objects.create(
                voucher_type=Voucher.RECEIPT, amount=amount, partner=partner, account=partner.receivable_account,
                payment_method=Voucher.CASH, treasury=rep.treasury, branch=rep.treasury.branch,
                date=timezone.localdate(), idempotency_key=idem_key,
                description=(f'تحصيل المندوب {rep_name(rep)} من {partner.name}' + (f' — {notes}' if notes else ''))[:500])
            v.confirm_voucher()
            return v

    obj, _ = run_idempotent(Voucher, parsed_key, _create_voucher)
    return obj


# ---------------------------------------------------------------------------
# Cash hand-over (توريد)
# ---------------------------------------------------------------------------

def post_handover(rep, amount, user=None, treasury=None, bank_account=None, charge_shortage=False, notes='',
                  intermediary=None, reference=''):
    from apps.tenant.accounting.models import Treasury
    from apps.tenant.services.journal_service import _get_system_account
    from .shift_services import _post
    amount = money(_dec(amount, 'المبلغ'))
    if not rep.treasury_id:
        raise ValidationError('المندوب مالوش خزنة.')
    if sum(x is not None for x in (treasury, bank_account, intermediary)) != 1:
        raise ValidationError('اختار خزنة أو بنك أو شركة وسيطة يستلم الفلوس.')
    if intermediary is not None:
        from apps.tenant.core.modules import require_module
        require_module('intermediaries')
    if intermediary is not None and not (reference or '').strip():
        raise ValidationError('اكتب رقم عملية الشركة الوسيطة (من إيصال فوري / أمان) عشان المراجعة.')
    if treasury is not None and treasury.pk == rep.treasury_id:
        raise ValidationError('مينفعش التوريد لنفس خزنة المندوب.')
    if intermediary is not None and RepCashHandover.objects.filter(
            intermediary=intermediary, reference=(reference or '').strip()[:100]).exists():
        raise ValidationError(f'رقم العملية ده اتسجّل قبل كده على {intermediary.name} — الإيصال الواحد يتورّد مرة واحدة.')
    with transaction.atomic():
        Treasury.objects.select_for_update().filter(pk=rep.treasury_id).first()     # one hand-over at a time
        rep_acc = rep.treasury.ensure_account()
        dest_acc = (treasury or bank_account or intermediary).ensure_account()
        if rep_acc is None or dest_acc is None:
            raise ValidationError('الخزنة أو البنك مش مربوط بحساب.')
        from . import rep_credit
        # his credit «تحت الحساب» first: he keeps that much of his box (taken off below, once the number is known)
        credit = min(rep_credit.balance(rep), max(money(rep_acc.current_balance or ZERO), ZERO))
        balance = money(rep_acc.current_balance or ZERO) - credit
        if amount <= 0 and not (charge_shortage and balance > 0):
            raise ValidationError('اكتب المبلغ المورّد.')
        if amount > balance:
            raise ValidationError(f'المبلغ أكبر من رصيد خزنة المندوب ({balance:.2f}).')
        shortage = (balance - amount) if charge_shortage else ZERO
        h = RepCashHandover.objects.create(rep=rep, expected=balance, amount=amount, shortage_charged=shortage,
                                           credit_used=credit,
                                           treasury=treasury, bank_account=bank_account, intermediary=intermediary,
                                           reference=(reference or '').strip()[:100],
                                           notes=(notes or '').strip()[:255], created_by=user)
        name = rep_name(rep)
        if credit > 0:
            rep_credit.take_off(rep, credit, f'رصيد المندوب {name} تحت الحساب اتخصم من التوريد {h.number}', user,
                                f'{h.number}-CR')
        label = f'توريد نقدية المندوب {name} — {h.number}' + (
            f' عن طريق {intermediary.name} (عملية {h.reference})' if intermediary else '')
        lines = []
        if amount > 0:
            lines += [(dest_acc, amount, ZERO, label), (rep_acc, ZERO, amount, label)]
        if shortage > 0:
            sl = f'عجز توريد المندوب {name} — {h.number} (على حسابه)'
            lines += [(_get_system_account(EMPLOYEES_ACCOUNT_CODE), shortage, ZERO, sl), (rep_acc, ZERO, shortage, sl)]
        h.journal_entry = _post(h.number, label, lines, user, h)
        h.save(update_fields=['journal_entry'])
        if shortage > 0:
            from apps.tenant.hr.models import EmployeeLoan
            day = timezone.localdate()
            EmployeeLoan.objects.create(
                employee=rep.employee, source=EmployeeLoan.SHORTAGE, amount=shortage, installments_count=1,
                monthly_installment=shortage, start_year=day.year, start_month=day.month, date=day,
                reason=f'عجز توريد المندوب {h.number}', created_by=user)
    return h


# ---------------------------------------------------------------------------
# Cancelling his own invoice
# ---------------------------------------------------------------------------

def posted_at(invoice):
    """When an invoice was posted (its entry's time, else its own)."""
    posted = None
    if invoice.journal_entry_id:
        from apps.tenant.accounting.models import JournalEntry
        posted = JournalEntry.objects.filter(pk=invoice.journal_entry_id).values_list('posted_at', flat=True).first()
    return posted or invoice.created_at


def cash_left_since(rep, invoice):
    """True when the rep handed cash over AFTER this invoice was posted: its cash may be gone from his box,
    whatever the box holds now (later sales can refill it). Used before cancelling a cash invoice of his."""
    return RepCashHandover.objects.filter(rep=rep, created_at__gte=posted_at(invoice)).exists()


def cancel_block_reason(rep, invoice):
    """Why the rep may NOT cancel this invoice (None = he may)."""
    from apps.tenant.core.models import SystemSetting
    if not getattr(SystemSetting.get_settings(), 'rep_allow_cancel_invoice', False):
        return 'إلغاء الفواتير مقفول للمناديب.'
    if invoice.sales_rep_id != rep.id:
        return 'دي مش فاتورتك.'
    if invoice.partner_id and invoice.partner.is_rep_shortage:
        return 'فاتورة العجز وتصحيحها من الإدارة.'
    if invoice.status != Invoice.POSTED:
        return 'الفاتورة مش مرحّلة.'
    if invoice.invoice_type not in (Invoice.SALE, Invoice.RETURN_SALE):
        return 'نوع الفاتورة ده مالوش إلغاء من هنا.'
    if invoice.date != timezone.localdate():
        return 'تقدر تلغي فواتير النهارده بس — الأقدم من الإدارة.'
    from apps.tenant.einvoicing.models import EInvoiceLog
    if EInvoiceLog.objects.filter(invoice=invoice,
                                  status__in=EInvoiceLog.HELD_BY_ETA + ('CANCEL_PENDING',)).exists():
        return 'الفاتورة اتبعتت لمصلحة الضرائب — إلغاؤها من الإدارة.'
    if invoice.return_invoices.exclude(status=Invoice.CANCELLED).exists():
        return 'الفاتورة عليها مرتجع — الغي المرتجع الأول.'
    return None


def rep_cancel(rep, user, invoice, reason_code, note=''):
    """Cancel the rep's own invoice completely: stock back into the very batches (a return's goods out of its
    return batch), the entries reversed (cash box / customer balance), and the reason kept on the invoice
    (``reason_code``: core.ReasonCode of kind CANCEL, or its id; ``note``: his words, optional)."""
    from apps.tenant.core import reasons
    from apps.tenant.services.invoice_service import cancel_invoice
    reason_code = reason_code if hasattr(reason_code, 'pk') else reasons.required(reasons.CANCEL, reason_code)
    note = (note or '').strip()[:200]
    reason = f'{reason_code.name}: {note}' if note else reason_code.name
    with transaction.atomic():
        SalesRep.objects.select_for_update().filter(pk=rep.pk).first()
        invoice = Invoice.objects.select_for_update(of=('self',)).get(pk=invoice.pk)
        why = cancel_block_reason(rep, invoice)
        if why:
            raise ValidationError(why)
        rep_day.gate(rep, invoice.date)
        lines = list(invoice.lines.select_related('product', 'uom'))
        goods = {}
        for l in lines:
            if l.product.product_type != 'SERVICE':
                goods[l.product] = goods.get(l.product, ZERO) + l.base_quantity
        if invoice.invoice_type == Invoice.SALE:
            if (invoice.paid_cash or ZERO) > 0 and cash_left_since(rep, invoice):
                raise ValidationError(f'الفاتورة اتدفع فيها {invoice.paid_cash:.2f} نقدي وورّدت فلوس بعدها — '
                                      'الإلغاء من الإدارة.')
            if invoice.partner_id:
                can = returnable_for(invoice.partner, [p.id for p in goods], rep=rep)
                short = [p.name for p, q in goods.items() if q > (can.get(p.id) or ZERO)]
                if short:
                    raise ValidationError('العميل رجّع من الأصناف دي بعد الفاتورة — الغي المرتجع الأول: '
                                          + '، '.join(short))
        else:
            _check_stock(invoice.warehouse, goods, 'البضاعة المرتجعة مش في عربيتك دلوقتي')
        try:
            cancel_invoice(invoice.id, user=user, reason=reason_code)
        except ValueError as e:
            raise ValidationError(str(e))
        invoice.refresh_from_db()
        invoice.notes = (f'{invoice.notes or ""}\n— ألغاها المندوب {rep_name(rep)}: {reason}').strip()[:1000]
        invoice.save(update_fields=['notes', 'updated_at'])
    return invoice
