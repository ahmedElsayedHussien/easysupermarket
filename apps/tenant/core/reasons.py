"""أسباب الحركات — the one place a movement's reason is read and required.

    DEFAULTS                 the built-in reasons (code, kind, name) — seeded for every company by migration
                             core 0047, and created by ``system()`` when missing (a test, an older database)
    system(code)             a built-in reason by its code (the stock-take's «عجز جرد» / «زيادة جرد»; SYS_CANCEL
                             «تلقائي من النظام» — what the program itself cancels: a closed shift's leftover drafts)
    choices(kind)            the active reasons of a kind, for a screen's list
    required(kind, raw)      the reason chosen on a screen, or ValidationError («اختار السبب»)
    discount_needs_reason(pct)  a line discount above SystemSetting.discount_reason_above_pct
"""
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError

RETURN, CANCEL, STOCK_ADJ, DISCOUNT = 'RETURN', 'CANCEL', 'STOCK_ADJ', 'DISCOUNT'

DEFAULTS = [
    ('RET_DEFECT', RETURN, 'عيب صناعة'), ('RET_EXPIRED', RETURN, 'انتهاء صلاحية'),
    ('RET_CHANGED_MIND', RETURN, 'تغيير رأي العميل'), ('RET_ORDER_ERROR', RETURN, 'خطأ في الطلب'),
    ('ADJ_DAMAGED', STOCK_ADJ, 'تالف'), ('ADJ_EXPIRED', STOCK_ADJ, 'انتهاء صلاحية'),
    ('ADJ_SHORTAGE', STOCK_ADJ, 'عجز جرد'), ('ADJ_SURPLUS', STOCK_ADJ, 'زيادة جرد'),
    ('ADJ_THEFT', STOCK_ADJ, 'سرقة'), ('ADJ_INTERNAL_USE', STOCK_ADJ, 'استهلاك داخلي'),
    ('CAN_ENTRY_ERROR', CANCEL, 'خطأ إدخال'), ('CAN_CUSTOMER', CANCEL, 'العميل لغى'), ('CAN_DUPLICATE', CANCEL, 'تكرار'),
    ('DIS_PROMOTION', DISCOUNT, 'عرض'), ('DIS_VIP', DISCOUNT, 'عميل مميز'), ('DIS_CLEARANCE', DISCOUNT, 'تصفية'),
    ('DIS_OTHER', DISCOUNT, 'أخرى'),
    ('SYS_CANCEL', CANCEL, 'تلقائي من النظام'),
    ('ADJ_VAN_SURPLUS', STOCK_ADJ, 'زيادة جرد عربية'),
    ('RET_VAN_COUNT', RETURN, 'غلط في جرد العربية'),
]
SYSTEM_CODES = {'SYS_CANCEL'}           # the program's own: never offered to a user
OWN_SCREEN_CODES = {'RET_VAN_COUNT'}    # offered on their own screen only (تصحيح فاتورة عجز), not to a customer's return
_BY_CODE = {code: (kind, name, n) for n, (code, kind, name) in enumerate(DEFAULTS)}
LABELS = {RETURN: 'سبب المرتجع', CANCEL: 'سبب الإلغاء', STOCK_ADJ: 'سبب التسوية', DISCOUNT: 'سبب الخصم'}


def system(code):
    """The built-in reason ``code`` (created when missing)."""
    from .models import ReasonCode
    kind, name, n = _BY_CODE[code]
    reason = ReasonCode.objects.filter(code=code).first()
    if reason is None:
        reason = ReasonCode.objects.filter(kind=kind, name=name).first()     # renamed code? keep the row
        if reason is None:
            reason = ReasonCode.objects.create(code=code, kind=kind, name=name, sort=n,
                                               is_system=code in SYSTEM_CODES)
    return reason


def ensure_defaults():
    """Every built-in reason (a new company, a test)."""
    for code, _, _ in DEFAULTS:
        system(code)


def choices(kind, own_screens=False):
    from .models import ReasonCode
    qs = ReasonCode.objects.filter(kind=kind, is_active=True, is_system=False)
    return list((qs if own_screens else qs.exclude(code__in=OWN_SCREEN_CODES)).order_by('sort', 'name'))


def required(kind, raw, label=None):
    """The active reason of ``kind`` whose id is ``raw`` — a screen's choice; ValidationError when missing."""
    from .models import ReasonCode
    try:
        pk = int(str(raw or '').strip())
    except ValueError:
        pk = None
    reason = ReasonCode.objects.filter(pk=pk, kind=kind, is_active=True, is_system=False).first() if pk else None
    if reason is None:
        raise ValidationError(f'اختار {label or LABELS[kind]}.')
    return reason


def check(kind, reason, what):
    """The one gate of a service (cancel_invoice, a sale return, a stock adjustment line, a large discount): a
    reason of ``kind`` — a user's choice or the program's own (system); ValidationError without one."""
    if reason is None or getattr(reason, 'kind', None) != kind:
        raise ValidationError(f'لازم {LABELS[kind]} ({what}).')
    return reason


def line_discount_pct(line):
    """A sale line's whole discount % (its own and its share of the invoice's) — what the threshold is about."""
    gross = (line.quantity or 0) * (line.unit_price or 0)
    if not gross:
        return Decimal('0')
    return Decimal(str(line.discount_amount or 0)) * 100 / Decimal(str(gross))


def discount_threshold():
    from .models import SystemSetting
    value = getattr(SystemSetting.get_settings(), 'discount_reason_above_pct', None)
    try:
        return Decimal(str(value)) if value is not None else Decimal('10')
    except (InvalidOperation, ValueError):
        return Decimal('10')


def discount_needs_reason(pct, threshold=None):
    """A line's discount % above the setting's threshold needs a reason."""
    threshold = discount_threshold() if threshold is None else threshold
    return Decimal(str(pct or 0)) > threshold + Decimal('0.005')
