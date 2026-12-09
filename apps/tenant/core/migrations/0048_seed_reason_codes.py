"""The built-in reasons (أسباب الحركات) for every company — the list frozen here as it was (core.reasons.DEFAULTS
creates any that is missing later)."""
from django.db import migrations

REASONS = [
    ('RET_DEFECT', 'RETURN', 'عيب صناعة'), ('RET_EXPIRED', 'RETURN', 'انتهاء صلاحية'),
    ('RET_CHANGED_MIND', 'RETURN', 'تغيير رأي العميل'), ('RET_ORDER_ERROR', 'RETURN', 'خطأ في الطلب'),
    ('ADJ_DAMAGED', 'STOCK_ADJ', 'تالف'), ('ADJ_EXPIRED', 'STOCK_ADJ', 'انتهاء صلاحية'),
    ('ADJ_SHORTAGE', 'STOCK_ADJ', 'عجز جرد'), ('ADJ_SURPLUS', 'STOCK_ADJ', 'زيادة جرد'),
    ('ADJ_THEFT', 'STOCK_ADJ', 'سرقة'), ('ADJ_INTERNAL_USE', 'STOCK_ADJ', 'استهلاك داخلي'),
    ('CAN_ENTRY_ERROR', 'CANCEL', 'خطأ إدخال'), ('CAN_CUSTOMER', 'CANCEL', 'العميل لغى'),
    ('CAN_DUPLICATE', 'CANCEL', 'تكرار'),
    ('DIS_PROMOTION', 'DISCOUNT', 'عرض'), ('DIS_VIP', 'DISCOUNT', 'عميل مميز'), ('DIS_CLEARANCE', 'DISCOUNT', 'تصفية'),
    ('DIS_OTHER', 'DISCOUNT', 'أخرى'),
]


def seed(apps, schema_editor):
    ReasonCode = apps.get_model('core', 'ReasonCode')
    for n, (code, kind, name) in enumerate(REASONS):
        if not ReasonCode.objects.filter(code=code).exists() and \
                not ReasonCode.objects.filter(kind=kind, name=name).exists():
            ReasonCode.objects.create(code=code, kind=kind, name=name, sort=n)


class Migration(migrations.Migration):

    dependencies = [('core', '0047_systemsetting_discount_reason_above_pct_reasoncode')]

    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
