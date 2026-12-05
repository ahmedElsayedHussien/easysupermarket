"""
حساب «مصروف عروض وبونص»: where the cost of the free goods of promotions goes (never cost of sales).

It is found through its MAPPING (operation code 5260 in «ربط الحسابات»), never by the code alone — a company may
already have an account 5260 made by hand for something else.
- ensure_promotions_account(parent): run by setup_chart_of_accounts after every migrate. Keeps an existing mapping;
  otherwise maps our account — creating it on 5260, or on the next free code (with a warning) when 5260 is taken
  by another account, whose name is never changed.
- promotions_account(): what a posting uses — the mapped, active account; with no mapping (e.g. «رجوع للافتراضي»
  on the mapping screen) the default account 5260 ONLY if it is ours (its name); else a clear ValidationError.
"""
import logging

from django.core.exceptions import ValidationError

PROMO_CODE = '5260'
PROMO_NAME = 'مصروف عروض وبونص'
logger = logging.getLogger(__name__)


def promotions_account():
    """The account the promotions' cost is posted to: the mapped one; unmapped («رجوع للافتراضي»), the default 5260
    only when it really is «مصروف عروض وبونص» — a company's own 5260 for something else is never used."""
    from .account_mapping import mapped_account
    from .models import Account
    acc = mapped_account(PROMO_CODE)
    if acc is None:
        acc = Account.objects.filter(code=PROMO_CODE, name=PROMO_NAME, is_active=True).first()
    if acc is None:
        raise ValidationError('حساب «مصروف عروض وبونص» مش مربوط — اربطه من شاشة ربط الحسابات.')
    return acc


def _free_code(start=5261):
    from .models import Account
    used = set(Account.objects.filter(code__startswith='52').values_list('code', flat=True))
    code = start
    while str(code) in used:
        code += 1
    return str(code)


def ensure_promotions_account(parent):
    """Make sure operation 5260 is mapped to a «مصروف عروض وبونص» account under ``parent`` (5200)."""
    from .account_mapping import clear_cache
    from .models import Account, AccountMapping
    mapping = AccountMapping.objects.filter(code=PROMO_CODE).select_related('account').first()
    if mapping is not None:
        return mapping.account                                   # the admin's choice is kept
    acc = Account.objects.filter(code=PROMO_CODE).first()
    if acc is not None and acc.name != PROMO_NAME:
        taken = acc
        acc = Account.objects.filter(name=PROMO_NAME, account_type=Account.EXPENSE).first()
        if acc is None:
            code = _free_code()
            acc = Account.objects.create(code=code, name=PROMO_NAME, account_type=Account.EXPENSE, parent=parent,
                                         allow_direct_payment=False)
            logger.warning('الكود %s مستخدم لحساب «%s» — حساب «%s» اتعمل على الكود %s واتربط بعملية %s.',
                           PROMO_CODE, taken.name, PROMO_NAME, code, PROMO_CODE)
    elif acc is None:
        acc = Account.objects.create(code=PROMO_CODE, name=PROMO_NAME, account_type=Account.EXPENSE, parent=parent,
                                     allow_direct_payment=False)
    AccountMapping.objects.create(code=PROMO_CODE, account=acc)
    clear_cache()
    return acc
