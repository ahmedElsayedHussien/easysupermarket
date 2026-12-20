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

ACTIVITIES = (
    Activity('supermarket', 'سوبر ماركت / بقالة', '🛒',
             'كاشير وورديات، قوايم أسعار، أوامر شراء، تالف، شركات وسيطة (فوري وأمان)، وموظفين وحضور وفروع.',
             ('pos', 'pricelists', 'purchase_orders', 'damaged', 'intermediaries', 'hr_payroll', 'attendance',
              'multi_branch')),
    Activity('retail', 'محل تجزئة', '🛍️', 'بيع من المحل بالكاشير، عروض أسعار للعملاء، أوامر شراء، وفروع.',
             ('pos', 'quotations', 'purchase_orders', 'multi_branch')),
    Activity('wholesale', 'جملة وتوزيع', '🚚',
             'مناديب وعربيات، أسعار جملة وعروض، شيكات وعهد وتسوية بنكية، فاتورة إلكترونية، تالف، موظفين وفروع، وتوريد بفوري وأمان.',
             ('sales_reps', 'intermediaries', 'cheques', 'custody', 'einvoicing', 'quotations', 'pricelists', 'promotions',
              'purchase_orders', 'damaged', 'bank_reconciliation', 'hr_payroll', 'attendance', 'multi_branch')),
    Activity('service_center', 'مركز صيانة', '🔧',
             'تذاكر صيانة وقطع غيار وعمولات فنيين، بيع من المحل، أوامر شراء، فاتورة إلكترونية، وموظفين وحضور.',
             ('maintenance', 'pos', 'quotations', 'purchase_orders', 'einvoicing', 'hr_payroll', 'attendance')),
    Activity('rental', 'تأجير معدات', '🚜',
             'معدات وعقود إيجار وصيانتها، أصول وقروض، شيكات وتسوية بنكية، عروض أسعار، وفاتورة إلكترونية.',
             ('rentals', 'maintenance', 'cheques', 'einvoicing', 'quotations', 'fixed_assets_loans',
              'bank_reconciliation')),
    Activity(CUSTOM, 'مخصص', '🧩', 'كل الوحدات مفتوحة، واقفل اللي مش محتاجه.', OPTIONAL_KEYS),
)

PRESETS = {a.key: a for a in ACTIVITIES}
