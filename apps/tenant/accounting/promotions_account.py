"""
Accounts the system adds to an existing chart and finds by their MAPPING («ربط الحسابات»), never by the code alone —
a company may already have an account on that code made by hand for something else:

- «مصروف عروض وبونص» (5260): where the cost of the free goods of promotions goes (never cost of sales).
- «مصروفات خدمات مشتراة» (5270): what a purchase invoice's SERVICE lines cost (a service product with no expense
  account of its own) — never the inventory account.
- «بضاعة تالفة تحت التصرف» (1141): the stock of the damaged-goods warehouses (inventory.inventory_account).
- «إيرادات بيع تالف وخردة» (4150): a scrap sale's revenue (an invoice of the damaged store).

- ensure_*(parent): run by setup_chart_of_accounts after every migrate (so every existing company gets it). Keeps an
  existing mapping; otherwise maps our account — creating it on its code, or on the next free code (with a
  warning) when the code is taken by another account, whose name is never changed.
- promotions_account() / purchased_services_account(): what a posting uses — the mapped, active account; with no
  mapping («رجوع للافتراضي» on the mapping screen) the default code ONLY if it is ours (its name); else a clear
  ValidationError.
"""
import logging

from django.core.exceptions import ValidationError

PROMO_CODE = '5260'
PROMO_NAME = 'مصروف عروض وبونص'
SERVICES_CODE = '5270'
SERVICES_NAME = 'مصروفات خدمات مشتراة'
DAMAGED_CODE = '1141'
DAMAGED_NAME = 'بضاعة تالفة تحت التصرف'
SCRAP_CODE = '4150'
SCRAP_NAME = 'إيرادات بيع تالف وخردة'
logger = logging.getLogger(__name__)


def _resolve(code, name):
    from .account_mapping import mapped_account
    from .models import Account
    acc = mapped_account(code)
    if acc is None:
        acc = Account.objects.filter(code=code, name=name, is_active=True).first()
    if acc is None:
        raise ValidationError(f'حساب «{name}» مش مربوط — اربطه من شاشة ربط الحسابات.')
    return acc


def promotions_account():
    """The account the promotions' cost is posted to: the mapped one; unmapped («رجوع للافتراضي»), the default 5260
    only when it really is «مصروف عروض وبونص» — a company's own 5260 for something else is never used."""
    return _resolve(PROMO_CODE, PROMO_NAME)


def purchased_services_account():
    """The default account of a purchase's service lines (5270, by its mapping)."""
    return _resolve(SERVICES_CODE, SERVICES_NAME)


def damaged_stock_account():
    """The account of the damaged-goods warehouses' stock (1141, by its mapping)."""
    return _resolve(DAMAGED_CODE, DAMAGED_NAME)


def damaged_stock_account_or_none():
    """damaged_stock_account(), None when there is none (a check before the chart was set up)."""
    try:
        return damaged_stock_account()
    except ValidationError:
        return None


def scrap_revenue_account():
    """A scrap sale's revenue (4150, by its mapping)."""
    return _resolve(SCRAP_CODE, SCRAP_NAME)


def _free_code(start=5261):
    from .models import Account
    used = set(Account.objects.filter(code__startswith=str(start)[:2]).values_list('code', flat=True))
    code = start
    while str(code) in used:
        code += 1
    return str(code)


def _ensure(code, name, parent):
    """Make sure operation ``code`` is mapped to a ``name`` account under ``parent`` (its fields: the chart's
    MAPPED_CHART — setup_chart_of_accounts.chart_defaults)."""
    from apps.tenant.core.management.commands.setup_chart_of_accounts import chart_defaults
    from .account_mapping import clear_cache
    from .models import Account, AccountMapping
    mapping = AccountMapping.objects.filter(code=code).select_related('account').first()
    if mapping is not None:
        return mapping.account                                   # the admin's choice is kept
    acc = Account.objects.filter(code=code).first()
    if acc is not None and acc.name != name:
        taken = acc
        acc = Account.objects.filter(name=name, account_type=chart_defaults(code)['account_type']).first()
        if acc is None:
            free = _free_code(int(code) + 1)
            acc = Account.objects.create(code=free, **chart_defaults(code, parent))
            logger.warning('الكود %s مستخدم لحساب «%s» — حساب «%s» اتعمل على الكود %s واتربط بعملية %s.',
                           code, taken.name, name, free, code)
    elif acc is None:
        acc = Account.objects.create(code=code, **chart_defaults(code, parent))
    AccountMapping.objects.create(code=code, account=acc)
    clear_cache()
    return acc


def ensure_promotions_account(parent):
    """Make sure operation 5260 is mapped to a «مصروف عروض وبونص» account under ``parent`` (5200)."""
    return _ensure(PROMO_CODE, PROMO_NAME, parent)


def ensure_damaged_stock_account(parent):
    """Make sure operation 1141 is mapped to a «بضاعة تالفة تحت التصرف» account under ``parent`` (1100)."""
    return _ensure(DAMAGED_CODE, DAMAGED_NAME, parent)


def ensure_scrap_revenue_account(parent):
    """Make sure operation 4150 is mapped to a «إيرادات بيع تالف وخردة» account under ``parent`` (4000)."""
    return _ensure(SCRAP_CODE, SCRAP_NAME, parent)


def ensure_purchased_services_account(parent):
    """Make sure operation 5270 is mapped to a «مصروفات خدمات مشتراة» account under ``parent`` (5200)."""
    return _ensure(SERVICES_CODE, SERVICES_NAME, parent)
