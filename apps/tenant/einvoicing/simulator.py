"""
Simulation mode of the e-invoice (TaxIntegrationSettings.mode = SIMULATION): nothing is sent to the ETA. The approval
skips the Local Signer (SIGNED at once, the document unsigned), and the submission is reviewed here as the ETA would
— its answer has the ETA's shape (submissionUUID, acceptedDocuments / rejectedDocuments, then the document details
with validationResults.validationSteps under the official validator names), uuids start with SIM-.

The review stands on its own: it reads the document itself (and our records where the ETA would read its own) and
never calls the document builder (services.build_invoice_json and its helpers) — so a mistake of the builder is
caught here, not repeated. Each rule names the SDK page it comes from.
"""
import datetime
import re
import uuid as uuid_lib
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.utils import timezone

SDK = 'https://sdk.invoicing.eta.gov.eg'
RULES = f'{SDK}/document-validation-rules/'               # the validators and the calculation equations
INVOICE_V1 = f'{SDK}/documents/invoice-v1-0/'              # the document structure (fields, types, mandatory)
CODES_TAX = f'{SDK}/codes/tax-types/'                      # tax types and their sub-types
CODES_UNITS = f'{SDK}/codes/unit-types/'                   # unit types
CODES_CURRENCIES = f'{SDK}/codes/currencies/'              # currencies
CODES_EGS = f'{SDK}/codes/egs-codes/'                      # EGS item codes: EG-<taxpayer RIN>-<code>

# the ETA validators, in the order of the document validation rules page
STRUCTURE = 'Structure Validator'
CORE = 'Core Fields Validator'
SIGNATURE = 'Signature Validator'
NATIONAL_ID = 'National ID Validator'
TAXPAYER = 'Taxpayer Validator'
REFERENCE = 'Reference Document Validator'
CODE = 'Code Validator'
SIMPLE = 'Simple Fields Validator'
STEPS = (STRUCTURE, CORE, SIGNATURE, NATIONAL_ID, TAXPAYER, REFERENCE, CODE, SIMPLE)

# unit types (UN/ECE Recommendation 20 codes of the ETA list) a shop's lines use
UNIT_CODES = frozenset((
    'EA', 'C62', 'H87', 'PCE', 'NMP', 'PR', 'SET', 'DZN', 'GRO', 'KGM', 'GRM', 'MGM', 'TNE', 'LTR', 'MLT', 'MTQ',
    'MTR', 'CMT', 'MMT', 'KTM', 'MTK', 'CMK', 'BX', 'PK', 'CT', 'CS', 'BG', 'BO', 'CA', 'CR', 'TU', 'RO', 'PA', 'BAG',
    'BOX', 'CAN', 'CTN', 'PAL', 'ROL', 'SH', 'ST', 'HUR', 'DAY', 'MON', 'ANN', 'MIN', 'KWH', 'KWT', 'FOT', 'INH',
    'YRD', 'LB', 'ONZ', 'GLL', 'BBL', 'JR', 'TN', 'TB', 'AJ', 'BL', 'BE', 'PF', 'PG', 'PL', 'RL', 'SA', 'SW', 'TS',
))
CURRENCY = 'EGP'
ISSUE_AGE_DAYS = 7                                         # submission window after dateTimeIssued
Q5 = Decimal('0.00001')
# a credit note references an original the ETA holds as Valid
PARENT_STATES = ('VALID', 'CANCEL_DECLINED', 'REJECT_REQUESTED')


# ------------------------------------------------------------------------------------------------------- helpers
def _d(value):
    try:
        return Decimal(str(value)).quantize(Q5, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return None


def _num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _err(message, target='', source=RULES, code='Invalid'):
    return {'code': code, 'message': message, 'target': target, 'source': source}


def _tax_codes():
    from apps.tenant.accounting.models import TaxType
    return {t: {c for c, _n in rows} for t, rows in TaxType.ETA_SUBTYPES.items()}


def _settings():
    from .models import TaxIntegrationSettings
    return TaxIntegrationSettings.objects.first()


def is_on(settings_obj=None):
    s = settings_obj if settings_obj is not None else _settings()
    return bool(s and s.is_simulation)


# --------------------------------------------------------------------------------------------------- structure
# INVOICE_V1: the mandatory fields of the document and of each line, with their JSON types
_TOP = (('issuer', dict), ('receiver', dict), ('documentType', str), ('documentTypeVersion', str),
        ('dateTimeIssued', str), ('taxpayerActivityCode', str), ('internalID', str), ('invoiceLines', list),
        ('totalSalesAmount', 'num'), ('totalDiscountAmount', 'num'), ('netAmount', 'num'), ('taxTotals', list),
        ('extraDiscountAmount', 'num'), ('totalItemsDiscountAmount', 'num'), ('totalAmount', 'num'))
_LINE = (('description', str), ('itemType', str), ('itemCode', str), ('unitType', str), ('quantity', 'num'),
         ('internalCode', str), ('salesTotal', 'num'), ('total', 'num'), ('valueDifference', 'num'),
         ('totalTaxableFees', 'num'), ('netTotal', 'num'), ('itemsDiscount', 'num'), ('unitValue', dict),
         ('taxableItems', list))
_ADDRESS = ('country', 'governate', 'regionCity', 'street', 'buildingNumber')


def _typed(obj, fields, path, errors):
    for name, kind in fields:
        target = f'{path}.{name}' if path else name
        if name not in obj or obj[name] is None:
            errors.append(_err(f'الحقل الإجباري {target} مش موجود.', target, INVOICE_V1, 'MissingField'))
        elif (kind == 'num' and not _num(obj[name])) or (kind != 'num' and not isinstance(obj[name], kind)):
            errors.append(_err(f'نوع الحقل {target} غلط.', target, INVOICE_V1, 'WrongType'))


def check_structure(doc):
    errors = []
    if not isinstance(doc, dict):
        return [_err('المستند مش JSON object.', '', INVOICE_V1, 'BadStructure')]
    _typed(doc, _TOP, '', errors)
    for party in ('issuer', 'receiver'):
        p = doc.get(party)
        if isinstance(p, dict):
            _typed(p, (('type', str), ('name', str), ('address', dict)), party, errors)
    if isinstance(doc.get('issuer'), dict):
        _typed(doc['issuer'], (('id', str),), 'issuer', errors)
    for i, line in enumerate(doc.get('invoiceLines') or []):
        path = f'invoiceLines[{i}]'
        if not isinstance(line, dict):
            errors.append(_err(f'{path} مش object.', path, INVOICE_V1, 'WrongType'))
            continue
        _typed(line, _LINE, path, errors)
        if isinstance(line.get('unitValue'), dict):
            _typed(line['unitValue'], (('currencySold', str), ('amountEGP', 'num')), f'{path}.unitValue', errors)
        if 'discount' in line:
            if not isinstance(line['discount'], dict):
                errors.append(_err(f'{path}.discount نوعه غلط.', f'{path}.discount', INVOICE_V1, 'WrongType'))
            else:
                _typed(line['discount'], (('amount', 'num'),), f'{path}.discount', errors)
        for j, t in enumerate(line.get('taxableItems') or []):
            tpath = f'{path}.taxableItems[{j}]'
            if not isinstance(t, dict):
                errors.append(_err(f'{tpath} مش object.', tpath, INVOICE_V1, 'WrongType'))
                continue
            _typed(t, (('taxType', str), ('amount', 'num'), ('subType', str), ('rate', 'num')), tpath, errors)
    for j, t in enumerate(doc.get('taxTotals') or []):
        if not isinstance(t, dict):
            errors.append(_err(f'taxTotals[{j}] مش object.', f'taxTotals[{j}]', INVOICE_V1, 'WrongType'))
            continue
        _typed(t, (('taxType', str), ('amount', 'num')), f'taxTotals[{j}]', errors)
    return errors


# ------------------------------------------------------------------------------------------------- core fields
def check_core(doc):
    """RULES (Core Fields Validator): what every document needs to be processed."""
    errors = []
    if doc['documentType'] not in ('I', 'C', 'D'):
        errors.append(_err(f'نوع المستند {doc["documentType"]} مش I / C / D.', 'documentType'))
    if doc['documentTypeVersion'] != '1.0':
        errors.append(_err('إصدار المستند لازم 1.0.', 'documentTypeVersion', INVOICE_V1))
    if doc['issuer'].get('type') != 'B':
        errors.append(_err('المُصدِر لازم نوعه B.', 'issuer.type', INVOICE_V1))
    if doc['receiver'].get('type') not in ('B', 'P', 'F'):
        errors.append(_err('نوع المستلم لازم B / P / F.', 'receiver.type', INVOICE_V1))
    addr = doc['issuer'].get('address') or {}
    for f in ('branchID',) + _ADDRESS:
        if not str(addr.get(f) or '').strip():
            errors.append(_err(f'عنوان المُصدِر ناقص: {f}.', f'issuer.address.{f}', INVOICE_V1))
    if not doc['internalID'].strip():
        errors.append(_err('الرقم الداخلي للمستند فاضي.', 'internalID', INVOICE_V1))
    if not (doc['taxpayerActivityCode'].isdigit() and len(doc['taxpayerActivityCode']) == 4):
        errors.append(_err('كود النشاط لازم 4 أرقام.', 'taxpayerActivityCode', f'{SDK}/codes/activity-types/'))
    if not doc['invoiceLines']:
        errors.append(_err('المستند من غير أصناف.', 'invoiceLines', INVOICE_V1))
    try:
        issued = datetime.datetime.strptime(doc['dateTimeIssued'], '%Y-%m-%dT%H:%M:%SZ').replace(
            tzinfo=datetime.timezone.utc)
    except ValueError:
        errors.append(_err('تاريخ الإصدار لازم بالشكل yyyy-MM-ddTHH:mm:ssZ (UTC).', 'dateTimeIssued', INVOICE_V1))
    else:
        now = timezone.now()
        if issued > now + datetime.timedelta(minutes=5):
            errors.append(_err('تاريخ الإصدار في المستقبل.', 'dateTimeIssued'))
        elif issued < now - datetime.timedelta(days=ISSUE_AGE_DAYS):
            errors.append(_err(f'تاريخ الإصدار أقدم من {ISSUE_AGE_DAYS} أيام.', 'dateTimeIssued'))
    for i, line in enumerate(doc['invoiceLines']):
        if line['quantity'] <= 0:
            errors.append(_err('الكمية لازم أكبر من صفر.', f'invoiceLines[{i}].quantity', INVOICE_V1))
        if not line['description'].strip():
            errors.append(_err('وصف الصنف فاضي.', f'invoiceLines[{i}].description', INVOICE_V1))
    return errors


# ------------------------------------------------------------------------------------------------- national id
def check_national_id(doc, settings_obj):
    """RULES (National ID Validator): a person receiver over the threshold has a valid 14-digit national id."""
    receiver = doc['receiver']
    if receiver.get('type') != 'P':
        return []
    nid = str(receiver.get('id') or '').strip()
    if nid:
        if not (nid.isdigit() and len(nid) == 14):
            return [_err(f'الرقم القومي للعميل لازم 14 رقم (المكتوب: {nid}).', 'receiver.id')]
        return []
    threshold = _d(getattr(settings_obj, 'receiver_id_threshold', 0) or 0)
    total = _d(doc['totalAmount'])
    if threshold and total is not None and total >= threshold:
        return [_err(f'عميل فرد بفاتورة {total:,.2f} (الحد {threshold:,.0f}) من غير رقم قومي.', 'receiver.id')]
    return []


# ---------------------------------------------------------------------------------------------------- taxpayer
def check_taxpayer(doc, settings_obj):
    """RULES (Taxpayer Validator): the issuer is the registered taxpayer, a company receiver has a 9-digit RIN."""
    errors = []
    issuer_id = str(doc['issuer'].get('id') or '').strip()
    if not (issuer_id.isdigit() and len(issuer_id) == 9):
        errors.append(_err(f'الرقم الضريبي للمُصدِر لازم 9 أرقام (المكتوب: {issuer_id}).', 'issuer.id'))
    elif settings_obj is not None and issuer_id != (settings_obj.company_id or '').strip():
        errors.append(_err('الرقم الضريبي للمُصدِر مش رقم الشركة المسجل.', 'issuer.id'))
    receiver = doc['receiver']
    if receiver.get('type') == 'B':
        rid = str(receiver.get('id') or '').strip()
        if not (rid.isdigit() and len(rid) == 9):
            errors.append(_err(f'الرقم الضريبي للعميل الشركة لازم 9 أرقام (المكتوب: {rid}).', 'receiver.id'))
    return errors


# --------------------------------------------------------------------------------------------------- reference
def _line_key(line):
    return (line.get('itemCode'), line.get('internalCode'), line.get('unitType'))


def _by_item(lines):
    out = {}
    for line in lines or ():
        qty, total = out.get(_line_key(line), (Decimal('0'), Decimal('0')))
        out[_line_key(line)] = (qty + (_d(line.get('quantity')) or 0), total + (_d(line.get('total')) or 0))
    return out


def check_reference(doc, log=None):
    """RULES (Reference Document Validator): a credit / debit note references Valid invoices; a credit note never
    gives back more (quantity or amount, item by item) than the original less the credit notes before it, and
    changes nothing but amounts (same issuer, same receiver)."""
    from .models import EInvoiceLog
    if doc['documentType'] not in ('C', 'D'):
        return []
    refs = doc.get('references')
    if not isinstance(refs, list) or not refs:
        return [_err('الإشعار من غير مستند مرجعي (references).', 'references', INVOICE_V1)]
    errors = []
    for ref in refs:
        parent = EInvoiceLog.objects.filter(uuid=ref).first()
        if parent is None or parent.status not in PARENT_STATES:
            errors.append(_err(f'المستند المرجعي {ref} مش مقبول (Valid) في السجل'
                               + (f' — حالته: {parent.get_status_display()}' if parent else '') + '.', 'references'))
            continue
        original = parent.signed_payload if isinstance(parent.signed_payload, dict) else None
        if not original:
            errors.append(_err(f'مستند الأصل {ref} مش محفوظ في السجل.', 'references'))
            continue
        for side in ('issuer', 'receiver'):
            if str((original.get(side) or {}).get('id') or '') != str((doc.get(side) or {}).get('id') or ''):
                errors.append(_err(f'{side} في الإشعار غير الأصل — المسموح يتغير المبالغ بس.', f'{side}.id'))
        if doc['documentType'] != 'C':
            continue
        before = (EInvoiceLog.objects.filter(signed_payload__contains={'references': [ref]},
                                             status__in=('SUBMITTED',) + EInvoiceLog.ACCEPTED_STATES)
                  .exclude(pk=getattr(log, 'pk', None)))
        given = {}
        for prev in before:
            for key, (q, t) in _by_item((prev.signed_payload or {}).get('invoiceLines')).items():
                gq, gt = given.get(key, (Decimal('0'), Decimal('0')))
                given[key] = (gq + q, gt + t)
        sold = _by_item(original.get('invoiceLines'))
        for key, (qty, total) in _by_item(doc['invoiceLines']).items():
            if key not in sold:
                errors.append(_err(f'الصنف {key[1]} ({key[0]}) مش في الفاتورة الأصلية.', 'invoiceLines'))
                continue
            sq, st = sold[key]
            gq, gt = given.get(key, (Decimal('0'), Decimal('0')))
            if qty > sq - gq:
                errors.append(_err(f'كمية المرتجع من {key[1]} ({qty.normalize():f}) أكبر من الباقي من الأصل '
                                   f'({(sq - gq).normalize():f}).', 'invoiceLines.quantity'))
            if total > st - gt:
                errors.append(_err(f'مبلغ المرتجع من {key[1]} ({total:f}) أكبر من الباقي من الأصل ({st - gt:f}).',
                                   'invoiceLines.total'))
    return errors


# -------------------------------------------------------------------------------------------------------- codes
_EGS = re.compile(r'^EG-(\d{9})-(.+)$')


def _egs_approved(code):
    """Our record of the code (a product's or a category's) and whether the ETA approved it."""
    from apps.tenant.inventory.models import Category, Product
    for holder in (Product.objects.filter(egs_code=code).first(), Category.objects.filter(egs_code=code).first()):
        if holder is not None:
            return True, (holder.egs_status or '') not in ('REQUESTED', 'FAILED')
    return False, False


def check_codes(doc):
    """RULES (Code Validator): every code is in its official list — tax type / sub-type and their pairing
    (CODES_TAX), unit type (CODES_UNITS), currency (CODES_CURRENCIES), EGS item code EG-<issuer RIN>-<code>
    approved (CODES_EGS)."""
    errors, taxes = [], _tax_codes()
    issuer_id = str(doc['issuer'].get('id') or '')
    for i, line in enumerate(doc['invoiceLines']):
        path = f'invoiceLines[{i}]'
        if line['itemType'] != 'EGS':
            errors.append(_err(f'نوع كود الصنف {line["itemType"]} — الأكواد بتاعتنا EGS بس.', f'{path}.itemType',
                               CODES_EGS))
        m = _EGS.match(line['itemCode'])
        if not m:
            errors.append(_err(f'كود EGS «{line["itemCode"]}» مش بالشكل EG-<رقم ضريبي>-<كود>.', f'{path}.itemCode',
                               CODES_EGS))
        else:
            if m.group(1) != issuer_id:
                errors.append(_err(f'كود EGS «{line["itemCode"]}» مش برقم الشركة الضريبي.', f'{path}.itemCode',
                                   CODES_EGS))
            known, approved = _egs_approved(line['itemCode'])
            if not known:
                errors.append(_err(f'كود EGS «{line["itemCode"]}» مش متسجل عندنا.', f'{path}.itemCode', CODES_EGS))
            elif not approved:
                errors.append(_err(f'كود EGS «{line["itemCode"]}» لسه مش معتمد.', f'{path}.itemCode', CODES_EGS))
        if line['unitType'] not in UNIT_CODES:
            errors.append(_err(f'الوحدة «{line["unitType"]}» مش من قايمة الوحدات.', f'{path}.unitType', CODES_UNITS))
        if line['unitValue'].get('currencySold') != CURRENCY:
            errors.append(_err(f'العملة «{line["unitValue"].get("currencySold")}» — المستندات بالجنيه {CURRENCY}.',
                               f'{path}.unitValue.currencySold', CODES_CURRENCIES))
        for j, t in enumerate(line['taxableItems']):
            tpath = f'{path}.taxableItems[{j}]'
            if t['taxType'] not in taxes:
                errors.append(_err(f'نوع الضريبة {t["taxType"]} مش من القايمة.', f'{tpath}.taxType', CODES_TAX))
            elif t['subType'] not in taxes[t['taxType']]:
                errors.append(_err(f'الكود الفرعي {t["subType"]} مش من أكواد {t["taxType"]}.', f'{tpath}.subType',
                                   CODES_TAX))
    for j, t in enumerate(doc['taxTotals']):
        if t['taxType'] not in taxes:
            errors.append(_err(f'نوع الضريبة {t["taxType"]} في الإجماليات مش من القايمة.', f'taxTotals[{j}]',
                               CODES_TAX))
    return errors


# -------------------------------------------------------------------------------------------------- calculations
def check_calculations(doc):
    """RULES (Simple Fields Validator — the calculation equations), at 5 decimals:
        line:    salesTotal = quantity × unitValue.amountEGP;  netTotal = salesTotal − discount.amount
                 tax amount = netTotal × rate / 100 (each taxable item)
                 total = netTotal + Σ taxes (T4 subtracted) + totalTaxableFees − itemsDiscount
        invoice: totalSalesAmount = Σ salesTotal;  totalDiscountAmount = Σ discount.amount;  netAmount = Σ netTotal
                 taxTotals = Σ per tax type;  totalItemsDiscountAmount = Σ itemsDiscount
                 totalAmount = Σ line total − extraDiscountAmount"""
    errors = []
    zero = Decimal('0')
    sums = {'sales': zero, 'discount': zero, 'net': zero, 'total': zero, 'items_discount': zero}
    by_type = {}

    def same(got, want, target, label):
        if _d(got) != _d(want):
            errors.append(_err(f'{label}: المكتوب {_d(got)} والمفروض {_d(want)}.', target, code='CalculationMismatch'))

    for i, line in enumerate(doc['invoiceLines']):
        path = f'invoiceLines[{i}]'
        qty, unit = _d(line['quantity']), _d(line['unitValue']['amountEGP'])
        sales = _d(line['salesTotal'])
        same(sales, qty * unit, f'{path}.salesTotal', f'سطر {i + 1}: إجمالي البيع = الكمية × السعر')
        disc = _d((line.get('discount') or {}).get('amount') or 0)
        if disc < 0 or disc > sales:
            errors.append(_err(f'سطر {i + 1}: الخصم ({disc}) لازم بين صفر وإجمالي البيع.', f'{path}.discount.amount',
                               code='CalculationMismatch'))
        net = _d(line['netTotal'])
        same(net, sales - disc, f'{path}.netTotal', f'سطر {i + 1}: الصافي = إجمالي البيع − الخصم')
        taxes = zero
        for j, t in enumerate(line['taxableItems']):
            rate, amount = _d(t['rate']), _d(t['amount'])
            if rate < 0 or rate > 100:
                errors.append(_err(f'سطر {i + 1}: نسبة الضريبة {rate} لازم بين 0 و 100.',
                                   f'{path}.taxableItems[{j}].rate', code='CalculationMismatch'))
            same(amount, _d(net * rate / 100), f'{path}.taxableItems[{j}].amount',
                 f'سطر {i + 1}: ضريبة {t["taxType"]} = الصافي × {rate}%')
            taxes += -amount if t['taxType'] == 'T4' else amount
            by_type[t['taxType']] = by_type.get(t['taxType'], zero) + amount
        fees, items_disc = _d(line['totalTaxableFees']), _d(line['itemsDiscount'])
        same(line['total'], net + taxes + fees - items_disc, f'{path}.total',
             f'سطر {i + 1}: الإجمالي = الصافي + الضرايب (T4 بالسالب) + الرسوم − خصم الأصناف')
        sums['sales'] += sales
        sums['discount'] += disc
        sums['net'] += net
        sums['total'] += _d(line['total'])
        sums['items_discount'] += items_disc
    same(doc['totalSalesAmount'], sums['sales'], 'totalSalesAmount', 'إجمالي المبيعات = مجموع إجمالي البيع')
    same(doc['totalDiscountAmount'], sums['discount'], 'totalDiscountAmount', 'إجمالي الخصم = مجموع الخصومات')
    same(doc['netAmount'], sums['net'], 'netAmount', 'الصافي = مجموع صافي السطور')
    same(doc['totalItemsDiscountAmount'], sums['items_discount'], 'totalItemsDiscountAmount',
         'خصم الأصناف = مجموع خصم الأصناف')
    declared = {}
    for t in doc['taxTotals']:
        declared[t['taxType']] = declared.get(t['taxType'], zero) + _d(t['amount'])
    for code in sorted(set(declared) | {k for k, v in by_type.items() if v}):
        same(declared.get(code, zero), by_type.get(code, zero), 'taxTotals', f'إجمالي {code} = مجموع ضرايب السطور')
    same(doc['totalAmount'], sums['total'] - _d(doc['extraDiscountAmount']), 'totalAmount',
         'إجمالي المستند = مجموع إجمالي السطور − الخصم الإضافي')
    return errors


# ------------------------------------------------------------------------------------------------- submission
def _sim_id():
    return 'SIM-' + uuid_lib.uuid4().hex[:22].upper()


def _step(name, errors):
    return {'stepId': f'SIM-{STEPS.index(name) + 1:02d}', 'name': name,
            'status': 'Invalid' if errors else 'Valid',
            'error': {'code': 'ValidationError', 'target': name, 'details': errors} if errors else None}


def review(document, log=None, settings_obj=None):
    """validationResults of the document: {status, validationSteps: [{stepId, name, status, error}]}."""
    settings_obj = settings_obj if settings_obj is not None else _settings()
    steps = [
        _step(CORE, check_core(document)),
        # the simulation never signs: the signature is not reviewed
        dict(_step(SIGNATURE, []), note='محاكاة: المستند من غير توقيع — المراجعة دي مش بتتعمل.'),
        _step(NATIONAL_ID, check_national_id(document, settings_obj)),
        _step(TAXPAYER, check_taxpayer(document, settings_obj)),
        _step(REFERENCE, check_reference(document, log)),
        _step(CODE, check_codes(document)),
        _step(SIMPLE, check_calculations(document)),
    ]
    steps.insert(0, _step(STRUCTURE, []))
    status = 'Invalid' if any(s['status'] == 'Invalid' for s in steps) else 'Valid'
    return {'status': status, 'validationSteps': steps}


def simulate_submission(document, log=None, settings_obj=None):
    """In place of submit_to_eta: {'response': the submission answer (submissionUUID, acceptedDocuments,
    rejectedDocuments), 'details': the document details (uuid, status, validationResults) or None}. A document
    whose structure is broken is rejected at submission, as the ETA does; any other is accepted and validated."""
    document = {k: v for k, v in (document or {}).items() if k != 'signatures'}
    submission = _sim_id()
    internal = document.get('internalID') if isinstance(document, dict) else None
    structure = check_structure(document)
    if structure:
        return {'response': {'submissionUUID': submission, 'acceptedDocuments': [], 'rejectedDocuments': [
            {'internalId': internal, 'error': {'code': 'BadStructure', 'target': STRUCTURE, 'details': structure}}]},
                'details': None}
    uuid, long_id = _sim_id(), _sim_id()
    results = review(document, log, settings_obj)
    return {'response': {'submissionUUID': submission, 'rejectedDocuments': [],
                         'acceptedDocuments': [{'uuid': uuid, 'longId': long_id, 'internalId': internal}]},
            'details': {'uuid': uuid, 'longId': long_id, 'submissionUUID': submission, 'internalId': internal,
                        'status': results['status'], 'validationResults': results}}


def submit(log, settings_obj=None):
    """The simulated submission of a SIGNED simulated log: Valid or Invalid at once."""
    from .services import _error_messages, eta_state, validation_errors
    result = simulate_submission(log.signed_payload, log, settings_obj)
    response = result['response']
    log.submission_id = response['submissionUUID']
    log.simulated = True
    if response['rejectedDocuments']:
        log.status = 'INVALID'
        log.eta_response = dict(response, simulated=True, errors=[
            m for d in response['rejectedDocuments'] for m in (_error_messages(d.get('error') or {}) or ['مرفوضة'])])
    else:
        details = result['details']
        log.uuid = details['uuid']
        log.long_id = details['longId']
        log.status = eta_state(details, 'SUBMITTED')
        log.eta_response = {'status': log.status, 'errors': validation_errors(details['validationResults']),
                            'details': details['validationResults'], 'submission': response, 'simulated': True}
    log.save()
    return log.status


def approve(log, document):
    """The approval in the simulation: no Local Signer — SIGNED at once with the unsigned document."""
    import json
    log.record_eta_totals(document, save=False)
    log.signed_payload = json.loads(json.dumps(document))
    log.status = 'SIGNED'
    log.simulated = True
    log.save()


def refresh(log):
    """The status query of a simulated document: the same status, a requested cancellation granted."""
    if log.status == 'CANCEL_REQUESTED':
        log.status = 'CANCELLED'
        prev = log.eta_response if isinstance(log.eta_response, dict) else {}
        log.eta_response = {**prev, 'status': 'CANCELLED'}
        log.save(update_fields=['status', 'eta_response', 'updated_at'])
    return log.status


def cancel(log, reason):
    log.status = 'CANCEL_REQUESTED'
    prev = log.eta_response if isinstance(log.eta_response, dict) else {}
    log.eta_response = {**prev, 'cancel_reason': reason, 'simulated': True}
    log.save(update_fields=['status', 'eta_response', 'updated_at'])
    return log.status


# ---------------------------------------------------------------------------------------------------- leaving
def simulated_logs():
    from .models import EInvoiceLog
    return EInvoiceLog.objects.filter(simulated=True)


def leave_simulation():
    """The mode left the simulation: its documents were never at the ETA — back to the approval queue to be sent for
    real (a cancelled invoice's simply leaves the queue). Returns (back, dropped)."""
    from apps.tenant.invoicing.models import Invoice
    qs = simulated_logs()
    dropped = qs.filter(invoice__status=Invoice.CANCELLED)
    n_dropped = dropped.count()
    dropped.delete()
    back = qs.update(status='WAITING_APPROVAL', uuid=None, submission_id=None, signed_payload=None,
                     eta_response=None, simulated=False, long_id='', public_url='', eta_tax_total=None,
                     eta_total=None, rounding_diff=None, tax_breakdown={})
    return back, n_dropped
