"""شاشة فاتورة البيع من المكتب: create / edit a draft, save or save-and-post (office_sale services), and the small
JSON helpers of the screen (customers, customer panel, products, serials, the server quote). Everything behind
invoicing.add_office_sale."""
import json
from apps.tenant.core import reasons as _reasons
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.tenant.core.decorators import any_permission_required, custom_permission_required
from apps.tenant.core.idempotency import idempotent_post

from .models import Invoice
from .office_sale import (check_quotation_open, customer_panel, office_sale_quotation, office_sale_reps,
                          office_sale_warehouses, post_office_sale, quote_office_sale, save_office_sale)

PERM = 'invoicing.add_office_sale'


def _num(v):
    return str(v) if isinstance(v, Decimal) else v


def _jsonable(obj):
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    return _num(obj)


def _error_text(e):
    if isinstance(e, ValidationError):
        return ' '.join(e.messages)
    return str(e)


def _product_json(p, uoms):
    return {'id': p.pk, 'name': p.name, 'barcode': p.barcode or '', 'product_type': p.product_type,
            'uoms': [{'id': u.pk, 'name': u.uom.name, 'factor': str(u.conversion_factor or 1), 'base': u.is_base}
                     for u in uoms]}


def _draft_state(invoice):
    """The screen's state of a saved draft: serialized lines (one per piece) gathered back into one row."""
    rows, by_product = [], {}
    lines = (invoice.lines.filter(is_bonus=False).select_related('product', 'uom__uom')
             .prefetch_related('product__uoms__uom').order_by('id'))
    for l in lines:
        p = l.product
        if p.product_type == 'SERIALIZED' and p.pk in by_product:
            row = by_product[p.pk]
            row['qty'] = str(Decimal(row['qty']) + l.quantity)
            row['serial_ids'].append(l.serial_item_id)
            continue
        row = {**_product_json(p, p.uoms.all()), 'product_id': p.pk, 'uom_id': l.uom_id, 'qty': str(l.quantity),
               'price': str(l.unit_price), 'discount_pct': str(l.discount_pct or 0),
               'discount_reason_id': l.discount_reason_id,
               'serial_ids': [l.serial_item_id] if l.serial_item_id else []}
        if p.product_type == 'SERIALIZED':
            by_product[p.pk] = row
        rows.append(row)
    from .models import Quotation
    from .office_sale import quotation_prices
    quotation = Quotation.objects.filter(converted_invoice=invoice).first()
    quoted, quotation_note = quotation_prices(quotation, invoice.date, invoice.partner)
    if quoted:                                            # its lines keep the quoted prices (while the quotation holds)
        for row in rows:
            row['from_quote'] = True
    saved_bonus = {}                                      # {promotion_id: qty} of the saved bonus lines
    for pid, qty in invoice.lines.filter(is_bonus=True).values_list('promotion_id', 'quantity'):
        saved_bonus[str(pid)] = str(Decimal(saved_bonus.get(str(pid), '0')) + qty)
    partner = invoice.partner
    return {
        'bonus_saved': saved_bonus,
        'quotation_id': quotation.pk if quotation else None,
        'quotation_number': quotation.quotation_number if quotation else '',
        'quotation_partner_id': quotation.partner_id if quotation else None,
        'quotation_note': quotation_note or '',
        'partner_id': invoice.partner_id, 'partner_name': partner.name if partner else '',
        'warehouse_id': invoice.warehouse_id, 'date': invoice.date.isoformat(), 'sales_rep_id': invoice.sales_rep_id,
        'discount_pct': str(invoice.discount_percentage or 0), 'payment': invoice.payment_type,
        'treasury_id': invoice.treasury_id, 'paid_cash': str(invoice.paid_cash or 0),
        'due_date': invoice.due_date.isoformat() if invoice.due_date else '', 'notes': invoice.notes or '',
        'deduct_tax_id': invoice.deduct_tax_id or '', 'deduct_set': True,      # the draft's own «الخصم والإضافة»
        'lines': rows,
    }


def _form(request, invoice=None, initial=None):
    user = request.user
    state, error = None, None
    if request.method == 'POST':
        try:
            data = json.loads(request.POST.get('payload') or '{}')
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            data = {}
        state = data
        action = request.POST.get('action')
        try:
            # one transaction: a «حفظ وترحيل» that fails at posting keeps nothing (the page comes back as typed)
            with transaction.atomic():
                inv = save_office_sale(data, user, invoice=invoice)
                if action == 'post':
                    inv = post_office_sale(inv, user)
        except ValidationError as e:
            error = _error_text(e)
        else:
            if action == 'post':
                messages.success(request, f'اترحّلت فاتورة البيع {inv.invoice_number}.')
                return redirect('invoicing:invoice_detail', inv.pk)
            messages.success(request, f'اتحفظت المسودة {inv.invoice_number}.')
            return redirect('invoicing:office_sale_edit', inv.pk)
    elif invoice is not None:
        state = _draft_state(invoice)
    elif initial is not None:
        state = initial
    if state is None:
        state = {'date': timezone.localdate().isoformat(), 'payment': 'CASH', 'lines': []}
    warehouses = list(office_sale_warehouses(user).order_by('name'))
    from apps.tenant.accounting.forms import scoped_treasuries
    return render(request, 'invoicing/office_sale_form.html', {
        'title': f'تعديل مسودة {invoice.invoice_number}' if invoice else 'فاتورة بيع جديدة',
        'invoice': invoice, 'error': error, 'state': state,
        'warehouses': warehouses, 'treasuries': list(scoped_treasuries(user).order_by('name')),
        'deduct_taxes': __import__('apps.tenant.accounting.taxes', fromlist=['active_types']).active_types('DEDUCT'),
        'reps': [{'id': r.pk, 'name': r.employee.user.get_full_name() or r.employee.user.username}
                 for r in office_sale_reps(user)],
        'can_price': user.has_perm('invoicing.change_office_sale_price'),
        'discount_reasons': [{'id': r.pk, 'name': r.name} for r in _reasons.choices(_reasons.DISCOUNT)],
        'discount_reason_above': str(_reasons.discount_threshold()),
    }, status=200)


def _quotation_state(quotation, user):
    """A new office invoice filled from ``quotation``: its customer, warehouse (when the user sells from it), lines
    with their quoted prices and discounts, the invoice discount, the notes."""
    from django.db.models import Prefetch
    from apps.tenant.inventory.models import ProductUoM
    uoms = Prefetch('product__uoms', queryset=ProductUoM.objects.select_related('uom').order_by('-is_base', 'id'))
    from .office_sale import quotation_prices
    today = timezone.localdate()
    quoted, note = quotation_prices(quotation, today, quotation.partner)
    rows = []
    for l in quotation.lines.select_related('product').prefetch_related(uoms).order_by('id'):
        p = l.product
        base = next((u for u in p.uoms.all() if u.is_base), None)
        rows.append({**_product_json(p, p.uoms.all()), 'product_id': p.pk,
                     'uom_id': l.uom_id or (base.pk if base else None),
                     'qty': '0' if p.product_type == 'SERIALIZED' else str(l.quantity),
                     # a quotation that no longer holds: the customer's price list (the quoted price needs the permission)
                     'price': str(l.unit_price) if quoted or user.has_perm('invoicing.change_office_sale_price') else None,
                     'discount_pct': str(l.discount_pct or 0), 'serial_ids': [], 'from_quote': bool(quoted)})
    warehouse_ok = office_sale_warehouses(user).filter(pk=quotation.warehouse_id).exists()
    return {'quotation_id': quotation.pk, 'quotation_number': quotation.quotation_number,
            'quotation_partner_id': quotation.partner_id, 'quotation_note': note or '',
            'partner_id': quotation.partner_id, 'partner_name': quotation.partner.name,
            'warehouse_id': quotation.warehouse_id if warehouse_ok else None,
            'date': today.isoformat(), 'payment': 'CREDIT',
            'discount_pct': str(quotation.discount_percentage or 0),
            'notes': f'من عرض السعر رقم {quotation.quotation_number}', 'lines': rows}


@login_required
@custom_permission_required(PERM, redirect_url='core:main_screen')
@idempotent_post
def office_sale_create(request):
    if request.method == 'GET' and request.GET.get('quotation'):
        quotation = office_sale_quotation(request.user, request.GET['quotation'])
        if quotation is None:
            messages.error(request, 'عرض السعر مش موجود أو مش من فرعك.')
            return redirect('invoicing:quotation_list')
        open_draft = quotation.converted_invoice
        if open_draft is not None and open_draft.status == Invoice.DRAFT and quotation.status != quotation.CONVERTED:
            messages.info(request, f'عرض السعر متفتح بالفعل كمسودة {open_draft.invoice_number}.')
            return redirect('invoicing:office_sale_edit', open_draft.pk)
        try:
            check_quotation_open(quotation)
        except ValidationError as e:
            messages.error(request, _error_text(e))
            if open_draft is not None:
                return redirect('invoicing:invoice_detail', open_draft.pk)
            return redirect('invoicing:quotation_detail', quotation.pk)
        return _form(request, initial=_quotation_state(quotation, request.user))
    return _form(request)


@login_required
@custom_permission_required(PERM, redirect_url='core:main_screen')
@idempotent_post
def office_sale_edit(request, pk):
    from .views import _scope_by_allowed_branches
    invoice = get_object_or_404(_scope_by_allowed_branches(Invoice.objects.select_related('partner'), request),
                                pk=pk, invoice_type=Invoice.SALE, source=Invoice.SOURCE_OFFICE)
    if invoice.status != Invoice.DRAFT and request.method != 'POST':
        messages.error(request, f'الفاتورة {invoice.invoice_number} مش مسودة — مينفعش تتعدّل.')
        return redirect('invoicing:invoice_detail', invoice.pk)
    return _form(request, invoice)


# --- the screen's JSON helpers -------------------------------------------------------------------------------

@login_required
@any_permission_required(PERM)
def office_sale_customers(request):
    from django.db.models import Q
    from apps.tenant.partners.models import Partner
    q = (request.GET.get('q') or '').strip()
    qs = Partner.objects.filter(partner_type__in=['CUSTOMER', 'BOTH'], is_active=True, is_rep_shortage=False)
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(phone__icontains=q) | Q(mobile__icontains=q))
    return JsonResponse({'results': [{'id': p.pk, 'name': p.name, 'phone': p.mobile or p.phone or '',
                                      'suspended': p.suspended_reason if p.is_suspended else ''}
                                     for p in qs.order_by('name')[:20]]})


@login_required
@any_permission_required(PERM)
def office_sale_customer(request):
    from apps.tenant.partners.models import Partner
    partner = Partner.objects.filter(pk=request.GET.get('id') or 0, partner_type__in=['CUSTOMER', 'BOTH']).first()
    if partner is None:
        return JsonResponse({'success': False, 'error': 'العميل مش موجود.'}, status=404)
    return JsonResponse({'success': True, 'customer': _jsonable(customer_panel(partner))})


@login_required
@any_permission_required(PERM)
def office_sale_products(request):
    from django.db.models import Prefetch, Q
    from apps.tenant.inventory.barcodes import find_by_barcode
    from apps.tenant.inventory.models import Product, ProductUoM
    q = (request.GET.get('q') or '').strip()
    uoms = Prefetch('uoms', queryset=ProductUoM.objects.select_related('uom').order_by('-is_base', 'id'))
    product, puom = find_by_barcode(q) if q else (None, None)
    if product is not None:                                       # a scanned barcode: that product, that unit
        product = Product.objects.prefetch_related(uoms).get(pk=product.pk)
        return JsonResponse({'results': [{**_product_json(product, product.uoms.all()),
                                          'uom_id': puom.pk if puom else None}], 'barcode': True})
    qs = Product.objects.filter(is_active=True).prefetch_related(uoms)
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(barcode__icontains=q))
    return JsonResponse({'results': [_product_json(p, p.uoms.all()) for p in qs.order_by('name')[:20]]})


@login_required
@any_permission_required(PERM)
def office_sale_serials(request):
    from apps.tenant.inventory.models import SerialItem
    warehouse = office_sale_warehouses(request.user).filter(pk=request.GET.get('warehouse_id') or 0).first()
    if warehouse is None:
        return JsonResponse({'serials': []})
    qs = SerialItem.objects.filter(product_id=request.GET.get('product_id') or 0, warehouse=warehouse, is_sold=False)
    return JsonResponse({'serials': [{'id': s.pk, 'label': s.imei_1 or s.serial_number or f'رقم {s.pk}'}
                                     for s in qs.order_by('id')]})


@login_required
@any_permission_required(PERM)
@require_POST
def office_sale_quote(request):
    try:
        data = json.loads(request.body or b'{}')
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        return JsonResponse({'success': False, 'error': 'بيانات غير صالحة.'}, status=400)
    try:
        quote = quote_office_sale(data, request.user)
    except ValidationError as e:
        return JsonResponse({'success': False, 'error': _error_text(e)})
    return JsonResponse({'success': True, 'quote': _jsonable(quote)})
