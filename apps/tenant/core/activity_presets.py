"""The activities (الأنشطة) a company chooses from — data only. A new activity, or another list of modules for one, is
a change in this file and nothing else. The keys are core.modules.OPTIONAL keys; the core modules are always on."""
from dataclasses import dataclass

from .modules import OPTIONAL_KEYS


@dataclass(frozen=True)
class Activity:
    key: str
    name: str
    icon: str
    description: str
    modules: tuple


CUSTOM = 'custom'
DEFAULT_DEMO = 'supermarket'

_COMMON = ('cheques', 'custody', 'einvoicing', 'hr_payroll', 'attendance')

ACTIVITIES = (
    Activity('supermarket', 'سوبر ماركت / بقالة', '🛒', 'كاشير وورديات، أوامر شراء، وتالف ومنتهي صلاحية.',
             _COMMON + ('pos', 'pricelists', 'purchase_orders', 'damaged', 'multi_branch')),
    Activity('retail', 'محل تجزئة', '🛍️', 'بيع من المحل بالكاشير، وعروض أسعار للعملاء.',
             _COMMON + ('pos', 'quotations', 'purchase_orders', 'multi_branch')),
    Activity('wholesale', 'جملة وتوزيع', '🚚', 'مناديب وعربيات، أسعار جملة، وعروض وتحصيل.',
             _COMMON + ('quotations', 'pricelists', 'promotions', 'sales_reps', 'intermediaries', 'purchase_orders',
                        'damaged', 'bank_reconciliation', 'multi_branch')),
    Activity('service_center', 'مركز صيانة', '🔧', 'تذاكر صيانة وقطع غيار وعمولات فنيين، وبيع من المحل.',
             _COMMON + ('maintenance', 'pos', 'quotations', 'purchase_orders')),
    Activity('rental', 'تأجير معدات', '🚜', 'معدات وعقود إيجار، وأصول وإهلاكها.',
             _COMMON + ('rentals', 'quotations', 'fixed_assets_loans')),
    Activity(CUSTOM, 'مخصص', '🧩', 'كل الوحدات مفتوحة، واقفل اللي مش محتاجه.', OPTIONAL_KEYS),
)

PRESETS = {a.key: a for a in ACTIVITIES}
