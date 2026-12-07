"""
Egyptian Tax Authority (ETA) e-invoicing: document building, submission, status and
cancellation.

Arithmetic follows the ETA document rules (all amounts rounded to 5 decimals):
  line:    salesTotal = quantity x unitValue.amountEGP
           netTotal   = salesTotal - discount.amount
           total      = netTotal + T1 - T4 + totalTaxableFees - itemsDiscount
  invoice: totalSalesAmount    = sum(salesTotal)
           totalDiscountAmount = sum(discount.amount)
           netAmount           = sum(netTotal)
           taxTotals           = per tax type sums
           totalAmount         = sum(line total) - extraDiscountAmount
A document that would be rejected for missing data raises ETAValidationError with a
readable Arabic list *before* anything is sent.
"""
import datetime
from decimal import ROUND_HALF_UP, Decimal

import requests
from django.utils import timezone

from apps.tenant.invoicing.models import Invoice

from .models import EInvoiceLog, TaxIntegrationSettings
from .units import unit_codes

ZERO = Decimal('0')
Q5 = Decimal('0.00001')

# Product.unit / UoM names -> ETA unit types: every code from the official list (einvoicing.units.unit_codes)
UNIT_TYPES = {
    'PIECE': 'EA', 'KG': 'KGM', 'LITER': 'LTR', 'BOX': 'BOX', 'DOZEN': 'DZN',
    'GRAM': 'GRM', 'METER': 'M', 'PACK': 'PK',
}
UNIT_NAME_TYPES = {
    'قطعة': 'EA', 'قطعه': 'EA', 'حبة': 'EA', 'حبه': 'EA',
    'كيلو': 'KGM', 'كجم': 'KGM', 'كيلوجرام': 'KGM', 'كيلو جرام': 'KGM',
    'لتر': 'LTR', 'كرتونة': 'CT', 'كرتونه': 'CT', 'كرتون': 'CT',
    'دستة': 'DZN', 'دسته': 'DZN', 'جرام': 'GRM', 'جم': 'GRM', 'متر': 'M',
    'عبوة': 'PK', 'عبوه': 'PK', 'باكت': 'PK',
}


class SimulationOnly(Exception):
    """The simulation mode never reaches the ETA: the call is refused (nothing leaves the program)."""

    def __init__(self, message=None):
        super().__init__(message or TaxIntegrationSettings.SIMULATION_ONLY)


def _no_simulation(settings_obj):
    if settings_obj is not None and settings_obj.is_simulation:
        raise SimulationOnly()


class ETAValidationError(Exception):
    """The document can't be accepted by the ETA: ``errors`` lists what to fix."""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__(' | '.join(self.errors))


def q5(value):
    return Decimal(str(value or 0)).quantize(Q5, rounding=ROUND_HALF_UP)


def num(value):
    """Decimal -> JSON number (5 decimals, no float noise beyond that)."""
    return float(q5(value))


def get_settings():
    return TaxIntegrationSettings.objects.first()


def issuer_name(settings_obj):
    """Shop name from Settings (core.company), the e-invoicing field only as fallback."""
    from apps.tenant.core.company import company_profile
    return (company_profile()['name'] or (settings_obj.company_name or '')).strip()


def issuer_address(settings_obj, branch=None):
    """Issuer address: the invoice's branch when it has its own Tax Authority code, else the main settings."""
    if branch is not None and (getattr(branch, 'eta_branch_code', '') or '').strip():
        return {'branchID': branch.eta_branch_code.strip(), 'country': 'EG',
                'governate': branch.eta_governate.strip(), 'regionCity': branch.eta_region_city.strip(),
                'street': branch.eta_street.strip(), 'buildingNumber': branch.eta_building_number.strip()}
    addr = {
        'branchID': (settings_obj.branch_code or '0').strip(),
        'country': 'EG',
        'governate': settings_obj.governate.strip(),
        'regionCity': settings_obj.region_city.strip(),
        'street': settings_obj.street.strip(),
        'buildingNumber': settings_obj.building_number.strip(),
    }
    for key, field in (('postalCode', 'postal_code'), ('floor', 'floor'), ('room', 'room'),
                       ('landmark', 'landmark')):
        val = (getattr(settings_obj, field, '') or '').strip()
        if val:
            addr[key] = val
    return addr


def settings_errors(settings_obj):
    """What is missing in the e-invoicing settings (empty list = ready)."""
    if settings_obj is None:
        return ['إعدادات الفاتورة الإلكترونية غير موجودة.']
    errors = []
    if not (settings_obj.company_id or '').strip().isdigit() or len(settings_obj.company_id.strip()) != 9:
        errors.append('رقم التسجيل الضريبي للشركة يجب أن يكون 9 أرقام (الإعدادات).')
    if not issuer_name(settings_obj):
        errors.append('اسم المحل غير مسجل — اكتبه في الإعدادات العامة (اسم المؤسسة / المتجر).')
    code = (settings_obj.taxpayer_activity_code or '').strip()
    if not (code.isdigit() and len(code) == 4):
        errors.append('كود النشاط يجب أن يكون 4 أرقام كما هو مسجل في الضرائب (الإعدادات).')
    for field, label in (('governate', 'المحافظة'), ('region_city', 'المدينة / المنطقة'),
                         ('street', 'الشارع'), ('building_number', 'رقم المبنى')):
        if not (getattr(settings_obj, field, '') or '').strip():
            errors.append(f'عنوان المحل ناقص: {label} (إعدادات الفاتورة الإلكترونية).')
    return errors


def unit_type(line):
    if line.uom_id and getattr(line.uom, 'uom', None):
        code = (getattr(line.uom.uom, 'eta_code', '') or '').strip().upper()
        if code:
            return code                                   # set on the unit itself
        name = ' '.join((line.uom.uom.name or '').split())
        if name in UNIT_NAME_TYPES:
            return UNIT_NAME_TYPES[name]
    return UNIT_TYPES.get(getattr(line.product, 'unit', '') or 'PIECE', 'EA')


def unit_label(line):
    if line.uom_id and getattr(line.uom, 'uom', None):
        return line.uom.uom.name
    return getattr(line.product, 'get_unit_display', lambda: '')() or getattr(line.product, 'unit', '') or 'PIECE'


def late_submission(date_time_issued, settings_obj):
    """The document is older than the submission period of the settings (the ETA may refuse it): a warning only."""
    days = getattr(settings_obj, 'max_submission_days', None)
    if not days:
        return False
    try:
        issued = datetime.datetime.strptime(date_time_issued, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return False
    return timezone.now() - issued > datetime.timedelta(days=days)


LATE_MESSAGE = 'الفاتورة متأخرة عن مدة الإرسال — المنظومة ممكن ترفضها'


def item_code(product):
    """(itemType, itemCode) registered at the ETA, or None."""
    # Coding policy: EGS only (GS1 codes are not used).
    egs = (product.egs_code or '').strip()
    # A code registered from the program is usable only once the ETA approved it
    # (a code typed in by hand, egs_status = '', is trusted as already approved).
    if egs and getattr(product, 'egs_status', '') not in ('REQUESTED', 'FAILED'):
        return 'EGS', egs
    # No code of its own: the EGS code of its category (or the nearest parent category)
    cat = category_code_holder(product)
    if cat is not None:
        return 'EGS', cat.egs_code.strip()
    return None


def _category_chain(product):
    cat = getattr(product, 'category', None)
    if cat is None:
        return []
    try:
        return list(cat.get_ancestors(ascending=True, include_self=True))
    except Exception:  # noqa: BLE001 - not an MPTT tree
        return [cat]


def category_code_holder(product):
    """Nearest category (self, then parents) with an approved EGS code."""
    for cat in _category_chain(product):
        if (cat.egs_code or '').strip() and cat.egs_status not in ('REQUESTED', 'FAILED'):
            return cat
    return None


def pending_category(product):
    for cat in _category_chain(product):
        if (cat.egs_code or '').strip() and cat.egs_status == 'REQUESTED':
            return cat
    return None


def vat_subtype(rate):
    """T1 sub-type by rate: 14% general items, other positive rates, 0% = exempt."""
    rate = q5(rate)
    if rate == 0:
        return 'V003'
    if rate == Decimal('14'):
        return 'V009'
    return 'V010'


def issue_datetime(invoice):
    """Issue moment in UTC: when the invoice was POSTED (its e-invoice queue entry is made then) — a draft
    started days earlier must not look late. Never in the future (the ETA rejects it)."""
    log = EInvoiceLog.objects.filter(invoice_id=invoice.pk).values_list('created_at', flat=True).first()
    moment = log or invoice.created_at or timezone.now()
    if timezone.is_naive(moment):
        moment = timezone.make_aware(moment)
    moment = min(moment, timezone.now())
    return moment.astimezone(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _receiver(invoice, settings_obj, total_amount, errors):
    partner = invoice.partner
    name = (getattr(partner, 'name', '') or '').strip() or 'عميل نقدي'
    tax_id = ''.join(ch for ch in (getattr(partner, 'tax_id', '') or '') if ch.isdigit()) if partner else ''
    national_id = ''.join(ch for ch in (getattr(partner, 'national_id', '') or '') if ch.isdigit()) if partner else ''
    if tax_id and len(tax_id) != 9:
        errors.append(f'الرقم الضريبي للعميل "{name}" لازم يكون 9 أرقام (المكتوب: {partner.tax_id}).')
    if not tax_id and national_id and len(national_id) != 14:
        errors.append(f'الرقم القومي للعميل "{name}" لازم يكون 14 رقم (المكتوب: {partner.national_id}).')
    if tax_id:
        # the COMPANY receiver's own address (never ours): from its card
        address = {
            'country': 'EG',
            'governate': (getattr(partner, 'eta_governate', '') or '').strip(),
            'regionCity': (getattr(partner, 'eta_region_city', '') or '').strip(),
            'street': (getattr(partner, 'address', '') or '').strip()[:200],
            'buildingNumber': (getattr(partner, 'eta_building_number', '') or '').strip() or '0',
        }
        missing = [label for key, label in (('governate', 'المحافظة'), ('regionCity', 'المدينة / المنطقة'),
                                            ('street', 'الشارع')) if not address[key]]
        if missing:
            errors.append(f'العميل "{name}" شركة (ليه رقم ضريبي): كمّل عنوانه في بطاقته — ' + '، '.join(missing) + '.')
        return {'type': 'B', 'id': tax_id, 'name': name, 'address': address}
    receiver = {'type': 'P', 'name': name, 'address': {'country': 'EG'}}
    if national_id:
        receiver['id'] = national_id
    elif total_amount >= Decimal(str(settings_obj.receiver_id_threshold or 0)) > 0:
        errors.append(f'الفاتورة بقيمة {total_amount:,.2f} ج.م لعميل فرد: لازم الرقم القومي للعميل "{name}" '
                      f'(الحد {settings_obj.receiver_id_threshold:,.0f} ج.م) — أضفه في بيانات العميل.')
    return receiver


# a credit note can reference the original while it is Valid at the ETA (incl. a declined cancel / a pending
# rejection request, both still Valid there) — never an Invalid / Rejected / Cancelled one
PARENT_OK_STATES = ('VALID', 'CANCEL_DECLINED', 'REJECT_REQUESTED')


def line_taxable_items(line, net_total, settings_obj=None):
    """(taxableItems, Σ added, Σ deducted) of one invoice line, from its tax lines (InvoiceLineTax) — every amount
    q5(netTotal × rate / 100), as the ETA re-computes it. A line without an added tax (a product / partner not
    taxable) carries T1 at 0% with the exempt sub-type V003 (the ETA wants T1 on every line)."""
    items, add_total, ded_total = [], ZERO, ZERO
    taxes = list(line.taxes.all())
    for t in [t for t in taxes if t.kind == 'ADD']:
        amount = q5(net_total * q5(t.rate) / 100)
        items.append({'taxType': t.eta_type or 'T1', 'amount': num(amount),
                      'subType': t.eta_subtype or vat_subtype(t.rate), 'rate': num(t.rate)})
        add_total += amount
    if not any(i['taxType'] == 'T1' for i in items):
        items.insert(0, {'taxType': 'T1', 'amount': 0, 'subType': 'V003', 'rate': 0})
    for t in [t for t in taxes if t.kind == 'DEDUCT']:
        amount = q5(net_total * q5(t.rate) / 100)
        sub = t.eta_subtype or ((getattr(settings_obj, 'wht_subtype', '') or 'W010').strip() if settings_obj else 'W010')
        items.append({'taxType': t.eta_type or 'T4', 'amount': num(amount), 'subType': sub, 'rate': num(t.rate)})
        ded_total += amount
    return items, add_total, ded_total


def document_tax_by_type(invoice):
    """{tax type id: (kind, the document's 5-place amount, the invoice's booked amount)} — what the e-invoice
    declares per tax against what the invoice's tax lines booked (their difference: rounding only)."""
    out = {}
    for line in invoice.lines.prefetch_related('taxes').order_by('id'):
        qty, unit_value = q5(line.quantity), q5(line.unit_price)
        sales_total = q5(qty * unit_value)
        discount = q5(max(sales_total - q5(line.subtotal), ZERO))
        net_total = q5(sales_total - discount)
        for t in line.taxes.all():
            kind, eta, booked = out.get(t.tax_type_id, (t.kind, ZERO, ZERO))
            out[t.tax_type_id] = (kind, eta + q5(net_total * q5(t.rate) / 100), booked + t.amount)
    return out


def build_invoice_json(invoice_id):
    """ETA document (dict) for a SALE invoice (I) or a sales return (credit note C)."""
    invoice = Invoice.objects.select_related('partner', 'parent_invoice', 'branch').get(id=invoice_id)
    settings_obj = get_settings()
    errors = settings_errors(settings_obj)
    if settings_obj is None:
        raise ETAValidationError(errors)

    if invoice.invoice_type in Invoice.ETA_INVOICE_TYPES:
        document_type = 'I'
    elif invoice.invoice_type in Invoice.CREDIT_NOTE_TYPES:
        document_type = 'C'
    else:
        raise ETAValidationError(['نوع المستند لا يُرسل لمنظومة الفاتورة الإلكترونية.'])

    lines, sums = [], {'sales': ZERO, 'discount': ZERO, 'net': ZERO, 'total': ZERO}
    by_eta = {}                                      # taxTotals: per ETA tax type
    for line in invoice.lines.select_related('product', 'uom__uom').prefetch_related('taxes').order_by('id'):  # signed
        product = line.product
        code = item_code(product)
        if code is None:
            if getattr(product, 'egs_status', '') == 'REQUESTED':
                errors.append(f'كود EGS للصنف "{product.name}" ما زال في انتظار موافقة الضرائب.')
            elif pending_category(product) is not None:
                errors.append(f'كود EGS لفئة "{pending_category(product).name}" (للصنف "{product.name}") '
                              f'ما زال في انتظار موافقة الضرائب.')
            else:
                errors.append(f'الصنف "{product.name}" ليس له كود EGS — '
                              f'سجّله من شاشة "تسجيل أكواد الأصناف" أو سجّل كوداً لفئته من شاشة "تسجيل أكواد الأصناف".')
            continue
        qty = q5(line.quantity)
        unit_value = q5(line.unit_price)
        sales_total = q5(qty * unit_value)
        net_total = q5(line.subtotal)
        discount = q5(max(sales_total - net_total, ZERO))
        net_total = q5(sales_total - discount)               # keep the ETA identity exact
        # the ETA re-computes each tax from netTotal at 5 decimals: send exactly that (the booked 4-decimal
        # amount can differ by 0.0001 on fractional quantities / fixed discounts → TaxAmountMismatch)
        # the taxes: the line's own tax lines (the tax engine's, at their saved rates) — the same as its journal;
        # the ETA re-computes each from netTotal at 5 decimals, so that is what is sent
        taxable, add_total, ded_total = line_taxable_items(line, net_total, settings_obj)
        unit = unit_type(line)
        if unit not in unit_codes():
            errors.append(f'وحدة «{unit_label(line)}» مالهاش كود ضرايب صحيح — حدده في شاشة الوحدات.')
        total = q5(net_total + add_total - ded_total)
        for item in taxable:
            by_eta[item['taxType']] = by_eta.get(item['taxType'], ZERO) + Decimal(str(item['amount']))
        lines.append({
            'description': product.name[:500],
            'itemType': code[0],
            'itemCode': code[1],
            'unitType': unit,
            'quantity': num(qty),
            'internalCode': str(product.sku or product.barcode or product.id),
            'salesTotal': num(sales_total),
            'total': num(total),
            'valueDifference': 0,
            'totalTaxableFees': 0,
            'netTotal': num(net_total),
            'itemsDiscount': 0,
            'unitValue': {'currencySold': 'EGP', 'amountEGP': num(unit_value)},
            # rate from the amount itself (exact also for a fixed-amount discount)
            'discount': {'rate': num(q5(discount * 100 / sales_total) if sales_total else ZERO), 'amount': num(discount)},
            'taxableItems': taxable,
        })
        sums['sales'] += sales_total
        sums['discount'] += discount
        sums['net'] += net_total
        sums['total'] += total

    if not lines and not errors:
        errors.append('الفاتورة لا تحتوي على أصناف.')

    receiver = _receiver(invoice, settings_obj, q5(sums['total']), errors)

    references = []
    if document_type == 'C':
        parent_log = getattr(invoice.parent_invoice, 'einvoice_log', None) if invoice.parent_invoice_id else None
        if parent_log is None or not parent_log.uuid or parent_log.status not in PARENT_OK_STATES:
            errors.append('المرتجع لا يُرسل إلا لما الفاتورة الأصلية تبقى مقبولة (Valid) لدى الضرائب'
                          + (f' — حالتها دلوقتي: {parent_log.get_status_display()}.' if parent_log is not None
                             and parent_log.uuid else ' (لها رقم UUID).'))
        else:
            references = [parent_log.uuid]

    if errors:
        raise ETAValidationError(errors)

    tax_totals = [{'taxType': k, 'amount': num(q5(by_eta[k]))} for k in sorted(by_eta, key=lambda k: (k != 'T1', k))
                  if k == 'T1' or by_eta[k] > 0]

    document = {
        'issuer': {'address': issuer_address(settings_obj, invoice.branch), 'type': 'B',
                   'id': settings_obj.company_id.strip(), 'name': issuer_name(settings_obj)},
        'receiver': receiver,
        'documentType': document_type,
        'documentTypeVersion': '1.0',
        'dateTimeIssued': issue_datetime(invoice),
        'taxpayerActivityCode': settings_obj.taxpayer_activity_code.strip(),
        'internalID': invoice.invoice_number or str(invoice.id),
        'invoiceLines': lines,
        'totalSalesAmount': num(sums['sales']),
        'totalDiscountAmount': num(sums['discount']),
        'netAmount': num(sums['net']),
        'taxTotals': tax_totals,
        'extraDiscountAmount': 0,
        'totalItemsDiscountAmount': 0,
        'totalAmount': num(sums['total']),
    }
    if references:
        document['references'] = references
    return document


# ---------------------------------------------------------------------------
# API calls
# ---------------------------------------------------------------------------

def _base_url(settings_obj):
    return 'https://api.invoicing.eta.gov.eg' if settings_obj.is_production else 'https://api.preprod.invoicing.eta.gov.eg'


# Access tokens are valid for expires_in seconds (1 hour): reuse until shortly before expiry.
_TOKEN_CACHE = {}
TOKEN_RENEW_MARGIN = 60

LOGIN_ERRORS = {
    'invalid_client': 'بيانات الدخول للضرائب غير صحيحة: راجع Client ID و Client Secret (وهل هي للبيئة الصحيحة: تجريبية / فعلية).',
    'invalid_grant': 'تم رفض الدخول: حساب النظام لدى الضرائب موقوف أو منتهي.',
    'unauthorized_client': 'هذا الحساب غير مصرح له بالدخول بهذه الطريقة لدى الضرائب.',
    'invalid_scope': 'الصلاحية المطلوبة (InvoicingAPI) غير متاحة لهذا الحساب.',
    'invalid_request': 'طلب الدخول غير صحيح (راجع الإعدادات).',
}


def _token_key(settings_obj):
    from django.db import connection
    return (getattr(connection, 'schema_name', ''), settings_obj.client_id, bool(settings_obj.is_production),
            (getattr(settings_obj, 'on_behalf_of', '') or '').strip())


def get_eta_access_token(settings_obj, force=False):
    """OAuth2 client credentials on the identity service (Basic auth, RFC 2617)."""
    import time
    _no_simulation(settings_obj)
    key = _token_key(settings_obj)
    cached = _TOKEN_CACHE.get(key)
    if cached and not force and cached[1] > time.time():
        return cached[0]
    auth_url = 'https://id.eta.gov.eg/connect/token' if settings_obj.is_production else 'https://id.preprod.eta.gov.eg/connect/token'
    headers = {'Accept': 'application/json', 'Accept-Language': 'ar'}
    on_behalf = (getattr(settings_obj, 'on_behalf_of', '') or '').strip()
    if on_behalf:
        headers['onbehalfof'] = on_behalf
    response = requests.post(auth_url, data={'grant_type': 'client_credentials', 'scope': 'InvoicingAPI'},
                             auth=(settings_obj.client_id, settings_obj.client_secret), headers=headers,
                             timeout=(10, 30))
    if response.status_code == 200:
        data = response.json()
        token = data.get('access_token')
        lifetime = int(data.get('expires_in') or 3600)
        _TOKEN_CACHE[key] = (token, time.time() + max(lifetime - TOKEN_RENEW_MARGIN, 30))
        return token
    _TOKEN_CACHE.pop(key, None)
    try:
        err = response.json()
    except ValueError:
        err = {}
    code = err.get('error', '') if isinstance(err, dict) else ''
    detail = err.get('error_description', '') if isinstance(err, dict) else ''
    raise Exception(LOGIN_ERRORS.get(code, f'فشل الدخول لمنظومة الضرائب (HTTP {response.status_code} {code})')
                    + (f' — {detail}' if detail else ''))


STANDARD_HEADERS = {'Accept': 'application/json', 'Accept-Language': 'ar', 'Content-Type': 'application/json'}


def _headers(settings_obj, force=False):
    return {**STANDARD_HEADERS, 'Authorization': f'Bearer {get_eta_access_token(settings_obj, force)}'}


def correlation_id(resp):
    """ETA correlationId of a response (give it to ETA support when reporting a problem)."""
    headers = getattr(resp, 'headers', None) if resp is not None else None
    try:
        value = headers.get('correlationId') if headers is not None else None
    except Exception:  # noqa: BLE001
        value = None
    return value if isinstance(value, str) else ''


def _cid(resp):
    cid = correlation_id(resp)
    return f' [رقم المتابعة لدى الضرائب: {cid}]' if cid else ''


def eta_request(method, settings_obj, url, **kwargs):
    """Authenticated call; on 401 (token expired / revoked) log in again and retry once."""
    _no_simulation(settings_obj)                     # the only door to the ETA: closed in the simulation
    call = getattr(requests, method)
    kwargs.setdefault('timeout', (10, 60))
    resp = call(url, headers=_headers(settings_obj), **kwargs)
    if resp.status_code == 401:
        resp = call(url, headers=_headers(settings_obj, force=True), **kwargs)
    if resp.status_code == 429:
        h = resp.headers if isinstance(getattr(resp, 'headers', None), dict) or hasattr(resp.headers, 'get') else {}
        when = h.get('X-Rate-Limit-Reset') or h.get('Retry-After') or ''
        when = when if isinstance(when, str) else ''
        raise Exception('تم تجاوز الحد المسموح من الطلبات لدى الضرائب'
                        + (f' — أعد المحاولة بعد {when}' if when else ' — أعد المحاولة بعد قليل')
                        + '.' + _cid(resp))
    return resp


def submit_to_eta(signed_invoice_data, settings_obj):
    payload = {'documents': [signed_invoice_data]}
    url = f'{_base_url(settings_obj)}/api/v1.0/documentsubmissions'
    return eta_request('post', settings_obj, url, json=payload)


STATUS_MAP = {'valid': 'VALID', 'invalid': 'INVALID', 'rejected': 'REJECTED', 'cancelled': 'CANCELLED',
              'submitted': 'SUBMITTED'}


def eta_state(doc, fallback):
    """Our log status from an ETA document (details or search summary).
    A Valid document with a cancellation request stays Valid at the ETA until the
    receiver accepts (or the delay passes) — or declines it."""
    status = STATUS_MAP.get((doc.get('status') or '').lower(), fallback)
    if status == 'VALID':
        if doc.get('declineCancelRequestDate'):
            return 'CANCEL_DECLINED'
        if doc.get('cancelRequestDate'):
            return 'CANCEL_REQUESTED'
        # The receiver asked to reject it: Rejected after the delay unless we decline
        if doc.get('rejectRequestDate') and not doc.get('declineRejectRequestDate'):
            return 'REJECT_REQUESTED'
    return status


def _error_messages(error):
    """Flatten an ETA Error structure (message + nested details) into strings."""
    if not isinstance(error, dict):
        return [str(error)] if error else []
    out = []
    msg = error.get('message') or error.get('code')
    target = error.get('target') or error.get('propertyPath')
    if msg:
        out.append(f'{msg} ({target})' if target else msg)
    for sub in error.get('details') or []:
        out.extend(_error_messages(sub))
    return out


def validation_errors(validation_results):
    """Readable reasons of an Invalid document from validationResults.validationSteps."""
    errors = []
    for step in (validation_results or {}).get('validationSteps') or []:
        if (step.get('status') or '').lower() == 'invalid':
            msgs = _error_messages(step.get('error')) or ['غير صالح']
            errors.extend(f"{step.get('name') or 'تحقق'}: {m}" for m in msgs)
    return errors


def refresh_status(log, settings_obj=None):
    """Ask the ETA for the document's final status (Valid / Invalid / Cancelled ...). A simulated document: the
    simulation answers (the same status, a requested cancellation granted) — only while the mode is the simulation."""
    settings_obj = settings_obj or get_settings()
    if log.simulated:
        if not settings_obj.is_simulation:
            raise Exception('المستند ده اتعمل في المحاكاة — مش موجود لدى الضرائب.')
        from .simulator import refresh
        return refresh(log)
    base = _base_url(settings_obj)
    if log.uuid:
        resp = eta_request('get', settings_obj, f'{base}/api/v1.0/documents/{log.uuid}/details')
        if resp.status_code != 200:
            raise Exception(f'تعذر الاستعلام عن الفاتورة (HTTP {resp.status_code}): {resp.text[:300]}' + _cid(resp))
        data = resp.json()
        new_status = eta_state(data, log.status)
        log.long_id = data.get('longId') or log.long_id
        log.submission_id = data.get('submissionUUID') or log.submission_id
        details = data.get('validationResults')
    elif log.submission_id:
        resp = eta_request('get', settings_obj, f'{base}/api/v1.0/documentSubmissions/{log.submission_id}')
        if resp.status_code != 200:
            raise Exception(f'تعذر الاستعلام عن الإرسال (HTTP {resp.status_code}): {resp.text[:300]}' + _cid(resp))
        data = resp.json()
        summary = (data.get('documentSummary') or [{}])[0]
        log.uuid = summary.get('uuid') or log.uuid
        new_status = eta_state({'status': summary.get('status') or data.get('overallStatus')}, log.status)
        details = data
    else:
        raise Exception('لا يوجد رقم إرسال أو UUID للاستعلام.')
    log.status = new_status
    log.eta_response = {'status': new_status, 'errors': validation_errors(details), 'details': details,
                        'correlationId': correlation_id(resp)}
    log.save(update_fields=['status', 'uuid', 'long_id', 'submission_id', 'eta_response', 'updated_at'])
    return log.status


# Reasons named by the official "Cancel Document" API page
CANCEL_REASONS = ['Wrong invoice details', 'Wrong buyer details']

CANCEL_ERRORS = {
    'OperationPeriodOver': 'انتهت مدة الإلغاء المسموحة لدى الضرائب — اعمل مرتجع (إشعار دائن) على الفاتورة بدلاً من الإلغاء.',
    'IncorrectState': 'حالة الفاتورة لدى الضرائب لا تسمح بالإلغاء (قد تكون مرفوضة أو غير صالحة بالفعل).',
    'ActiveReferencingDocuments': 'الفاتورة مرتبط بها مستند آخر (مثل مرتجع / إشعار دائن) — ألغِ المستند المرتبط أولاً ثم الفاتورة.',
    'TryingToCancelFreezedDocument': 'الفاتورة مجمّدة لدى الضرائب ولا يمكن إلغاؤها.',
    'Forbidden': 'غير مسموح بالإلغاء لهذا الحساب أو لهذه الفاتورة لدى الضرائب.',
}


def _eta_error_message(resp):
    """Human readable message of a standard error response (Arabic with Accept-Language: ar)."""
    try:
        data = resp.json()
    except ValueError:
        return ''
    err = data.get('error', data) if isinstance(data, dict) else {}
    return ' • '.join(_error_messages(err)) if isinstance(err, dict) else ''


def _eta_error_code(resp):
    try:
        data = resp.json()
    except ValueError:
        return ''
    err = data.get('error', data) if isinstance(data, dict) else {}
    if isinstance(err, dict):
        return err.get('code') or ''
    return ''


def cancel_on_eta(log, reason, settings_obj=None):
    """Request cancellation of an accepted document (allowed for a limited time after issue)."""
    if not log.uuid:
        raise Exception('الفاتورة ليس لها UUID لدى الضرائب.')
    reason = (reason or '').strip() or CANCEL_REASONS[0]
    settings_obj = settings_obj or get_settings()
    if log.simulated:
        if not settings_obj.is_simulation:
            raise Exception('المستند ده اتعمل في المحاكاة — مش موجود لدى الضرائب.')
        from .simulator import cancel
        return cancel(log, reason[:500])
    url = f'{_base_url(settings_obj)}/api/v1.0/documents/state/{log.uuid}/state'
    resp = eta_request('put', settings_obj, url, json={'status': 'cancelled', 'reason': reason[:500]})
    if resp.status_code != 200:
        code = _eta_error_code(resp)
        msg = (CANCEL_ERRORS.get(code) or _eta_error_message(resp)
               or f'رفضت الضرائب طلب الإلغاء (HTTP {resp.status_code} {code}): {resp.text[:300]}')
        raise Exception(msg + _cid(resp))
    log.status = 'CANCEL_REQUESTED'
    prev = log.eta_response if isinstance(log.eta_response, dict) else {}
    log.eta_response = {**prev, 'cancel_reason': reason, 'cancel_correlationId': correlation_id(resp)}
    log.save(update_fields=['status', 'eta_response', 'updated_at'])
    return log.status


# ---------------------------------------------------------------------------
# Search Documents API (GET /api/v1.0/documents/search): reconcile our log with the ETA
# ---------------------------------------------------------------------------
SEARCH_MAX_DAYS = 30            # ETA limit between the From/To filters
SEARCH_PAGE_SIZE = 100
SEARCH_MAX_PAGES = 20           # one run: up to 2,000 documents
SEARCH_THROTTLE_SECONDS = 2     # ETA: 1 request every 2 seconds per taxpayer
END_OF_RESULTS = 'EndofResultSet'


def _utc_param(dt):
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    return dt.astimezone(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')


def search_sent_documents(date_from, date_to, settings_obj=None, sleep=None):
    """Yield the ETA document summaries we SENT, submitted between date_from and date_to."""
    return search_documents(date_from, date_to, 'Sent', settings_obj, sleep)


def search_documents(date_from, date_to, direction, settings_obj=None, sleep=None, max_pages=SEARCH_MAX_PAGES):
    """Search Documents API, Sent or Received, all pages (continuationToken)."""
    import time
    sleep = sleep or time.sleep
    if date_to < date_from:
        raise ValueError('تاريخ النهاية قبل تاريخ البداية.')
    if (date_to - date_from).days >= SEARCH_MAX_DAYS:
        raise ValueError(f'الفترة يجب ألا تتجاوز {SEARCH_MAX_DAYS} يوماً (قيد من الضرائب).')
    settings_obj = settings_obj or get_settings()
    start = datetime.datetime.combine(date_from, datetime.time.min)
    end = datetime.datetime.combine(date_to, datetime.time(23, 59, 59))
    params = {
        'submissionDateFrom': _utc_param(start),
        'submissionDateTo': _utc_param(end),
        'direction': direction,
        'pageSize': SEARCH_PAGE_SIZE,
        'continuationToken': '',
    }
    url = f'{_base_url(settings_obj)}/api/v1.0/documents/search'
    for page in range(max_pages):
        if page:
            sleep(SEARCH_THROTTLE_SECONDS)
        resp = eta_request('get', settings_obj, url, params=dict(params))
        if resp.status_code != 200:
            raise Exception(f'تعذر البحث في مستندات الضرائب (HTTP {resp.status_code}): {resp.text[:300]}' + _cid(resp))
        data = resp.json()
        for doc in data.get('result') or []:
            yield doc
        token = (data.get('metadata') or {}).get('continuationToken') or END_OF_RESULTS
        if token == END_OF_RESULTS:
            return
        params['continuationToken'] = token   # the other filters must stay unchanged


def found_at_eta(log, settings_obj=None, sleep=None):
    """After a submission with no answer: is the document at the ETA (sent today or yesterday, matched by its
    internalId = the invoice number)? Found — the log takes its uuid, long id, submission and status; True."""
    today = timezone.localdate()
    number = log.invoice.invoice_number
    matches = [d for d in search_sent_documents(today - datetime.timedelta(days=1), today, settings_obj, sleep)
               if (d.get('internalId') or '') == number]
    if not matches:
        return False
    # several with one number (a resend after Invalid): Valid / Submitted first, then the newest; an Invalid one
    # only when there is nothing else
    rank = {'valid': 0, 'submitted': 0, 'invalid': 2}
    matches.sort(key=lambda d: d.get('dateTimeReceived') or d.get('dateTimeIssued') or '', reverse=True)
    matches.sort(key=lambda d: rank.get((d.get('status') or '').lower(), 1))
    for doc in matches[:1]:
        log.uuid = doc.get('uuid') or log.uuid
        log.long_id = doc.get('longId') or log.long_id
        log.submission_id = doc.get('submissionUUID') or log.submission_id
        log.public_url = doc.get('publicUrl') or log.public_url
        log.status = eta_state(doc, 'SUBMITTED')
        log.eta_response = {'status': log.status, 'found_after_connection_error': True}
        log.save(update_fields=['uuid', 'long_id', 'submission_id', 'public_url', 'status', 'eta_response',
                                'updated_at'])
        return True
    return False


def sync_with_eta(date_from, date_to, settings_obj=None, sleep=None):
    """
    Update our log from the ETA's own records for a period:
    status, uuid, longId, submission id and the public link. Returns a summary with the
    documents found at the ETA that the program does not know (internalId / uuid).
    """
    summary = {'checked': 0, 'updated': 0, 'unknown': []}
    for doc in search_sent_documents(date_from, date_to, settings_obj, sleep):
        summary['checked'] += 1
        uuid, internal = doc.get('uuid') or '', doc.get('internalId') or ''
        log = (EInvoiceLog.objects.filter(uuid=uuid).first() if uuid else None) or               (EInvoiceLog.objects.filter(invoice__invoice_number=internal).first() if internal else None)
        if log is None:
            summary['unknown'].append(internal or uuid)
            continue
        status = eta_state(doc, log.status)
        new = {'status': status, 'uuid': uuid or log.uuid,
               'long_id': doc.get('longId') or log.long_id,
               'submission_id': doc.get('submissionUUID') or log.submission_id,
               'public_url': doc.get('publicUrl') or log.public_url}
        changed = [k for k, v in new.items() if getattr(log, k) != v]
        if changed:
            for k in changed:
                setattr(log, k, new[k])
            log.save(update_fields=changed + ['updated_at'])
            summary['updated'] += 1
    return summary


# ---------------------------------------------------------------------------
# Received documents (from suppliers) and rejecting them (Reject Document API)
# ---------------------------------------------------------------------------
REJECT_REASONS = [
    ('Received incorrect invoice from the seller', 'فاتورة غير صحيحة من البائع'),
    ('Wrong invoice details', 'بيانات الفاتورة خاطئة'),
    ('Wrong buyer details', 'بيانات المشتري (نحن) خاطئة'),
]
REJECT_ERRORS = {
    'OperationPeriodOver': 'انتهت مدة الرفض المسموحة — اطلب من المورد عمل إشعار دائن لتصحيح الفاتورة.',
    'IncorrectState': 'لا يمكن رفض الفاتورة إلا وهي بحالة "صالحة" (Valid).',
    'ActiveReferencingDocuments': 'الفاتورة مرتبط بها مستند آخر (مثل إشعار دائن من المورد) — إن لزم الرفض ارفض المستند المرتبط أولاً.',
    'TryingToRejectFreezedDocument': 'الفاتورة مجمّدة لدى الضرائب ولا يمكن رفضها.',
    'Forbidden': 'غير مسموح برفض هذه الفاتورة لهذا الحساب (ليست مستلمة باسمك أو الرفض موقوف للحساب).',
}


def received_documents(date_from, date_to, settings_obj=None, sleep=None, max_pages=5):
    """Documents suppliers issued to us (only Valid / Rejected / Cancelled are visible to a receiver)."""
    docs = list(search_documents(date_from, date_to, 'Received', settings_obj, sleep, max_pages))
    for d in docs:
        d['can_reject'] = ((d.get('status') or '').lower() == 'valid' and not d.get('rejectRequestDate')
                           and not d.get('cancelRequestDate'))
    return docs


def reject_document(uuid, reason, settings_obj=None):
    """Reject a document received from a supplier — allowed once, within the rejection period."""
    uuid = (uuid or '').strip()
    if not uuid:
        raise Exception('رقم الفاتورة (UUID) غير محدد.')
    reason = (reason or '').strip() or REJECT_REASONS[0][0]
    settings_obj = settings_obj or get_settings()
    url = f'{_base_url(settings_obj)}/api/v1.0/documents/state/{uuid}/state'
    resp = eta_request('put', settings_obj, url, json={'status': 'rejected', 'reason': reason[:500]})
    if resp.status_code != 200:
        code = _eta_error_code(resp)
        msg = (REJECT_ERRORS.get(code) or _eta_error_message(resp)
               or f'رفضت الضرائب طلب الرفض (HTTP {resp.status_code} {code}): {resp.text[:300]}')
        raise Exception(msg + _cid(resp))
    return True
