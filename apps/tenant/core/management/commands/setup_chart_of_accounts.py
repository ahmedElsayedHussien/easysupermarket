from django.core.management.base import BaseCommand
from django.conf import settings
from apps.tenant.accounting.models import Account
from apps.tenant.accounting.promotions_account import (DAMAGED_CODE, DAMAGED_NAME, PROMO_CODE, PROMO_NAME, SCRAP_CODE,
                                                        SCRAP_NAME, SERVICES_CODE, SERVICES_NAME)

import logging

logger = logging.getLogger(__name__)


# The default chart: (code, name, type, parent code, other fields). The ONE definition of every system account —
# setup_chart_of_accounts creates it, ensure_system_account() makes a missing one from it (never a second copy of a
# name / type / parent elsewhere).
CHART = [
    ('1000', 'أصول', Account.ASSET, None),
    ('1100', 'أصول متداولة', Account.ASSET, '1000'),
    ('1110', 'النقدية والخزينة', Account.ASSET, '1100', {'allow_reconcile': True}),
    ('1120', 'البنوك', Account.ASSET, '1100', {'allow_reconcile': True}),
    ('1130', 'ذمم مدينة - عملاء', Account.ASSET, '1100', {'allow_reconcile': True}),
    ('1135', 'ذمم الموظفين والعهد', Account.ASSET, '1100', {'allow_reconcile': True}),
    ('1140', 'المخزون', Account.ASSET, '1100'),
    ('1145', 'دفعات مقدمة للموردين', Account.ASSET, '1100', {'allow_reconcile': True}),
    ('1146', 'صيانة تحت التنفيذ (قطع على تذاكر مفتوحة)', Account.ASSET, '1100'),
    ('1150', 'عهد نقدية', Account.ASSET, '1100', {'allow_reconcile': True}),
    ('1152', 'مصروفات مدفوعة مقدماً', Account.ASSET, '1100'),
    ('1155', 'ضريبة خصم من المنبع لنا (مدينة)', Account.ASSET, '1100', {'allow_reconcile': True}),
    ('1157', 'مستحقات شركات التحصيل الوسيطة (فوري، أمان…)', Account.ASSET, '1100', {'allow_reconcile': True}),
    ('1160', 'المحافظ الإلكترونية', Account.ASSET, '1100', {'allow_reconcile': True}),
    ('1170', 'ماكينات الدفع الإلكتروني (POS)', Account.ASSET, '1100', {'allow_reconcile': True}),
    ('1180', 'أوراق قبض - حافظة الشيكات', Account.ASSET, '1100', {'allow_reconcile': True}),
    ('1185', 'شيكات برسم التحصيل', Account.ASSET, '1100', {'allow_reconcile': True}),
    ('1190', 'ضريبة القيمة المضافة - مدخلات (مشتريات)', Account.ASSET, '1100'),
    ('1195', 'نقدية بالطريق بين الفروع', Account.ASSET, '1100', {'allow_reconcile': True}),
    ('1200', 'أصول ثابتة', Account.ASSET, '1000'),
    ('1210', 'الأصول الثابتة والآلات', Account.ASSET, '1200'),
    ('1215', 'معدات التأجير', Account.ASSET, '1200'),
    ('1220', 'مجمع الإهلاك', Account.ASSET, '1200', {'is_contra': True}),
    ('2000', 'خصوم', Account.LIABILITY, None),
    ('2100', 'خصوم متداولة', Account.LIABILITY, '2000'),
    ('2110', 'ذمم دائنة - موردون', Account.LIABILITY, '2100', {'allow_reconcile': True}),
    ('2120', 'ضريبة الخصم والإضافة', Account.LIABILITY, '2100'),
    ('2130', 'ضريبة القيمة المضافة - مخرجات (مبيعات)', Account.LIABILITY, '2100'),
    ('2135', 'ضريبة القيمة المضافة المستحقة السداد', Account.LIABILITY, '2100'),
    ('2140', 'مصروفات مستحقة الدفع', Account.LIABILITY, '2100'),
    ('2150', 'أرصدة دائنة أخرى وتأمينات', Account.LIABILITY, '2100'),
    ('2155', 'دفعات مقدمة من العملاء', Account.LIABILITY, '2100', {'allow_reconcile': True}),
    ('2160', 'الرواتب والأجور المستحقة', Account.LIABILITY, '2100'),
    ('2165', 'التأمينات الاجتماعية المستحقة', Account.LIABILITY, '2100'),
    ('2166', 'ضريبة كسب العمل المستحقة', Account.LIABILITY, '2100'),
    ('2167', 'عمولات موظفين مستحقة', Account.LIABILITY, '2100'),
    ('2168', 'أرصدة المناديب تحت الحساب', Account.LIABILITY, '2100', {'allow_reconcile': True}),
    ('2170', 'أوراق دفع (شيكات برسم السداد)', Account.LIABILITY, '2100', {'allow_reconcile': True}),
    ('2180', 'أقساط قروض قصيرة الأجل ومستحقة', Account.LIABILITY, '2100', {'allow_reconcile': True}),
    ('2200', 'خصوم طويلة الأجل', Account.LIABILITY, '2000'),
    ('2210', 'قروض وتسهيلات بنكية طويلة الأجل', Account.LIABILITY, '2200'),
    ('3000', 'حقوق الملكية', Account.EQUITY, None),
    ('3100', 'رأس المال', Account.EQUITY, '3000'),
    ('3200', 'أرباح محتجزة', Account.EQUITY, '3000'),
    ('3300', 'ملخص الدخل', Account.EQUITY, '3000'),
    ('3400', 'جاري الشركاء', Account.EQUITY, '3000', {'allow_reconcile': True, 'allow_direct_payment': True}),
    ('3410', 'مسحوبات الشريك', Account.EQUITY, '3000', {'allow_reconcile': True, 'allow_direct_payment': True}),
    ('3999', 'أرصدة افتتاحية وتسويات رأس المال', Account.EQUITY, '3000'),
    ('4000', 'إيرادات', Account.REVENUE, None),
    ('4100', 'المبيعات', Account.REVENUE, '4000'),
    ('4110', 'إيرادات المصنعيات والخدمات', Account.REVENUE, '4000'),
    ('4120', 'مردودات ومسموحات المبيعات', Account.REVENUE, '4000', {'is_contra_revenue': True}),
    ('4130', 'خصم مسموح به', Account.REVENUE, '4000', {'is_contra_revenue': True}),
    ('4140', 'إيرادات تأجير المعدات', Account.REVENUE, '4000'),
    ('4200', 'إيرادات أخرى', Account.REVENUE, '4000'),
    ('4210', 'خصم مكتسب (موردين)', Account.REVENUE, '4000'),
    ('4220', 'إيرادات غرامات وتأخيرات', Account.REVENUE, '4000'),
    ('4230', 'أرباح بيع واستبعاد أصول ثابتة', Account.REVENUE, '4000'),
    ('4240', 'إيرادات عمولات خدمات الدفع', Account.REVENUE, '4000'),
    ('4300', 'إيرادات الصيانة والمصنعيات', Account.REVENUE, '4000'),
    ('4999', 'أرباح وإيرادات فروق جرد وتسويات بالزيادة', Account.REVENUE, '4000'),
    ('5000', 'مصروفات', Account.EXPENSE, None, {'allow_direct_payment': False}),
    ('5100', 'تكلفة البضاعة المباعة', Account.EXPENSE, '5000', {'is_cogs': True, 'allow_direct_payment': False}),
    ('5105', 'تكلفة قطع الغيار المستهلكة في الصيانة', Account.EXPENSE, '5000', {'is_cogs': True, 'allow_direct_payment': False}),
    ('5110', 'مردودات ومسموحات المشتريات', Account.EXPENSE, '5000', {'allow_direct_payment': False, 'is_contra': True}),
    ('5115', 'فروق تقريب نقطة البيع', Account.EXPENSE, '5000', {'allow_direct_payment': False}),
    ('5200', 'مصاريف تشغيلية', Account.EXPENSE, '5000', {'allow_direct_payment': False}),
    ('5210', 'رواتب وأجور', Account.EXPENSE, '5200', {'allow_direct_payment': True}),
    ('5212', 'حصة المنشأة في التأمينات الاجتماعية', Account.EXPENSE, '5200'),
    ('5215', 'مصروف عمولات الموظفين', Account.EXPENSE, '5200', {'allow_direct_payment': True}),
    ('5220', 'مصروف الإهلاك', Account.EXPENSE, '5200', {'allow_direct_payment': False}),
    ('5230', 'مصاريف إيجار مقرات ومستودعات', Account.EXPENSE, '5200', {'allow_direct_payment': True}),
    ('5240', 'مصاريف مرافق (كهرباء ومياه وإنترنت)', Account.EXPENSE, '5200', {'allow_direct_payment': True}),
    ('5241', 'مصروف كهرباء', Account.EXPENSE, '5200', {'allow_direct_payment': True}),
    ('5242', 'مصروف مياه', Account.EXPENSE, '5200', {'allow_direct_payment': True}),
    ('5250', 'مصاريف تالف وهالك وعجز مخزون', Account.EXPENSE, '5200', {'allow_direct_payment': False}),
    ('5300', 'مصاريف إدارية وعمولات بنكية', Account.EXPENSE, '5000', {'allow_direct_payment': False}),
    ('5305', 'عمولات ماكينات الدفع والمحافظ والبنوك', Account.EXPENSE, '5300', {'allow_direct_payment': False}),
    ('5306', 'رسوم تحصيل الشركات الوسيطة', Account.EXPENSE, '5300', {'allow_direct_payment': False}),
    ('5310', 'مصاريف صيانة ونظافة المقرات', Account.EXPENSE, '5300', {'allow_direct_payment': True}),
    ('5320', 'مصاريف دعاية وإعلان وتسويق', Account.EXPENSE, '5300', {'allow_direct_payment': True}),
    ('5330', 'مصاريف ضيافة ومستلزمات', Account.EXPENSE, '5300', {'allow_direct_payment': True}),
    ('5331', 'مصروف بوفية', Account.EXPENSE, '5300', {'allow_direct_payment': True}),
    ('5332', 'مصروف تغذية', Account.EXPENSE, '5300', {'allow_direct_payment': True}),
    ('5340', 'تبرعات وإعانات', Account.EXPENSE, '5300', {'allow_direct_payment': True}),
    ('5350', 'مصاريف انتقالات ومواصلات', Account.EXPENSE, '5300', {'allow_direct_payment': True}),
    ('5360', 'مصاريف رسوم واشتراكات حكومية وتراخيص', Account.EXPENSE, '5300', {'allow_direct_payment': True}),
    ('5370', 'خسائر بيع واستبعاد أصول ثابتة', Account.EXPENSE, '5300', {'allow_direct_payment': False}),
    ('5400', 'عجز وزيادة الخزينة (الورديات)', Account.EXPENSE, '5000', {'allow_direct_payment': False}),
    ('5500', 'مصاريف فوائد وتمويل بنكي', Account.EXPENSE, '5000', {'allow_direct_payment': False}),
]
# Added to an existing chart and found by their MAPPING (accounting.promotions_account): a company may already have
# an account on the code made by hand for something else — never in default_chart_codes (their code is not locked).
MAPPED_CHART = [
    (PROMO_CODE, PROMO_NAME, Account.EXPENSE, '5200', {'allow_direct_payment': False}),
    (SERVICES_CODE, SERVICES_NAME, Account.EXPENSE, '5200', {'allow_direct_payment': False}),
    (DAMAGED_CODE, DAMAGED_NAME, Account.ASSET, '1100', {'allow_direct_payment': False}),
    (SCRAP_CODE, SCRAP_NAME, Account.REVENUE, '4000'),
]
# Older versions made the rental equipment account '1110-EQ' under cash: it answers for 1215 (moved under 1200).
LEGACY_CODES = {'1215': '1110-EQ'}


def chart_entry(code):
    """(code, name, type, parent code, other fields) of a default-chart account, or None."""
    for row in CHART + MAPPED_CHART:
        if row[0] == str(code):
            return row
    return None


def chart_defaults(code, parent=None):
    """The create() fields of a chart account (name, type, the given parent, the other fields)."""
    _, name, account_type, _, *extra = chart_entry(code)
    return {'name': name, 'account_type': account_type, 'parent': parent, **(extra[0] if extra else {})}


def default_chart_codes():
    """Every code this setup creates (CHART). The system looks these accounts up by code, so their code is locked
    (Account.save)."""
    return frozenset(row[0] for row in CHART)


def _get_or_create(code, defaults):
    """get_or_create by code — except a missing default code whose operation the admin mapped to another account
    (ربط الحسابات): the mapped account answers for it and no second account is created."""
    acc = Account.objects.filter(code=code).first()
    if acc is not None:
        return acc, False
    from apps.tenant.accounting.models import AccountMapping
    mapping = AccountMapping.objects.filter(code=code, account__isnull=False).select_related('account').first()
    if mapping is not None:
        return mapping.account, False
    if 'parent' in defaults and defaults['parent'] is None:
        # its parent could not be made: never created as a root by mistake
        logger.warning('chart setup: account %s not created — its parent account is missing.', code)
        return None, False
    from django.core.exceptions import ValidationError
    from django.db import transaction
    try:
        with transaction.atomic():                  # one refused account never stops the rest of the chart
            return Account.objects.create(code=code, **defaults), True
    except ValidationError as e:
        logger.warning('chart setup: account %s «%s» not created — %s', code, defaults.get('name', ''),
                       ' '.join(e.messages))
        return None, False


def _create_from_chart(code):
    """The account on ``code`` (or its mapped one), created from CHART when missing, its parent first."""
    row = chart_entry(code)
    parent = None
    if row[3]:
        parent = _create_from_chart(row[3])
        if parent is None:
            return None
    defaults = chart_defaults(code, parent)
    if parent is None:
        defaults.pop('parent')                      # a root of the chart (1000, 2000 …)
    return _get_or_create(code, defaults)[0]


def ensure_system_account(code, operation=''):
    """A system account, made when missing: the account the admin mapped the operation to (ربط الحسابات), else the
    one on its code, else created from the default chart's own definition (CHART — its name, type and parent, the
    parent made first). A stopped one (or a stopped chart parent of it) is turned back on — the system posts to
    it — with a line in the audit log and a notice on the accounting dashboard (``operation``: what posts to it).
    Raises ValueError for a code not in the chart."""
    from apps.tenant.services.journal_service import find_system_account
    code = str(code)
    row = chart_entry(code)
    if row is None:
        raise ValueError(f'الكود {code} مش من حسابات النظام.')
    operation = operation or f'{code} {row[1]}'
    if row[3]:
        parent = Account.objects.filter(code=row[3]).first()
        if parent is not None and not parent.is_active:
            ensure_system_account(row[3], operation)            # its group back on first
    acc = find_system_account(code)
    if acc is None and code in LEGACY_CODES:
        acc = Account.objects.filter(code=LEGACY_CODES[code]).first()
        if acc is not None:
            parent = ensure_system_account(row[3], operation)
            if acc.parent_id != parent.pk:
                acc.parent = parent
                acc.save()
    if acc is None:
        acc = Account.objects.filter(code=code).first() or _create_from_chart(code)
    if acc is not None and not acc.is_active:
        reactivate(acc, operation)
    return acc


def reactivate(acc, operation):
    """Turn a stopped system account back on: one line in the audit log saying why (not the generic «is_active»
    one — the update skips the signal) and a notice on the accounting dashboard until someone sees it."""
    from apps.tenant.accounting.models import AccountReactivation
    from apps.tenant.core.audit import _write
    Account.objects.filter(pk=acc.pk).update(is_active=True)
    acc.is_active = True
    why = f'اتفعّل تلقائيًا لأن النظام بيرحّل عليه: {operation}'
    _write('UPDATE', acc, changes={'نشط': ['لا', 'نعم'], 'السبب': ['', why]})
    AccountReactivation.objects.create(account=acc, operation=operation)
    logger.warning('system account %s reactivated — %s', acc.code, operation)


def setup_chart_of_accounts_data():
    """
    Core function to populate standard Chart of Accounts.
    Safe to execute within any active database / tenant schema or standalone SQLite.
    """
    made = {}
    for code, _, _, parent_code, *_ in CHART:
        if code in LEGACY_CODES and Account.objects.filter(code=LEGACY_CODES[code]).exists():
            continue                                # the legacy account answers for it (moved below)
        if parent_code is not None and made.get(parent_code) is None:
            logger.warning('chart setup: account %s not created — its parent account is missing.', code)
            made[code] = Account.objects.filter(code=code).first()
            continue
        defaults = chart_defaults(code, made.get(parent_code))
        if parent_code is None:
            defaults.pop('parent')
        made[code], _ = _get_or_create(code=code, defaults=defaults)
    for code, legacy in LEGACY_CODES.items():
        parent = made.get(chart_entry(code)[3])
        if parent is not None:
            Account.objects.filter(code=legacy).exclude(parent=parent).update(parent=parent)

    # the cost of the free goods of «اشتري X خد Y» promotions — found by its MAPPING (5260 may be taken by hand);
    # a purchase's service lines (transport, installation…) — an expense, never the inventory account
    from apps.tenant.accounting.promotions_account import ensure_promotions_account, ensure_purchased_services_account
    if made.get('5200') is not None:
        ensure_promotions_account(made['5200'])
        ensure_purchased_services_account(made['5200'])
    # the damaged goods' stock (1141) and a scrap sale's revenue (4150) — found by their mapping too
    from apps.tenant.accounting.promotions_account import ensure_damaged_stock_account, ensure_scrap_revenue_account
    if made.get('1100') is not None:
        ensure_damaged_stock_account(made['1100'])
    if made.get('4000') is not None:
        ensure_scrap_revenue_account(made['4000'])

    Account.objects.filter(code='5360', name__contains='وااشتراكات').update(name='مصاريف رسوم واشتراكات حكومية وتراخيص')
    Account.objects.filter(code='2130', name='ضريبة القيمة المضافة').update(name='ضريبة القيمة المضافة - مخرجات (مبيعات)')

    Account.objects.rebuild()

    # the financial statements' lines of the main accounts — only those still unclassified (a choice stays)
    from apps.tenant.accounting.statement_lines import apply_defaults
    apply_defaults()

    # ── Auto-link / heal all existing Treasuries, BankAccounts, and EWallets
    try:
        from apps.tenant.accounting.models import Treasury, BankAccount, EWallet
        from apps.tenant.core.models import Branch, SystemSetting

        for t in Treasury.objects.all():
            t.ensure_account()
        for b in BankAccount.objects.all():
            b.ensure_account()
        for w in EWallet.objects.all():
            w.ensure_account()
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"Error linking treasuries in setup_chart_of_accounts: {e}")



class Command(BaseCommand):
    help = 'Sets up the default chart of accounts for a tenant or standalone database'

    def add_arguments(self, parser):
        parser.add_argument('--schema', type=str, help='The schema name to run this for')

    def handle(self, *args, **options):
        schema_name = options.get('schema')
        has_tenants = 'django_tenants' in getattr(settings, 'INSTALLED_APPS', [])

        if has_tenants:
            try:
                from django_tenants.utils import schema_context
                from apps.public.tenants.models import Tenant

                if schema_name:
                    tenants = Tenant.objects.filter(schema_name=schema_name)
                else:
                    tenants = Tenant.objects.exclude(schema_name='public')

                if tenants.exists():
                    for tenant in tenants:
                        with schema_context(tenant.schema_name):
                            self.stdout.write(self.style.SUCCESS(f'Setting up Chart of Accounts for {tenant.schema_name}'))
                            setup_chart_of_accounts_data()
                    return
            except Exception as e:
                self.stdout.write(self.style.WARNING(f'Multi-tenant resolution bypassed: {e}'))

        # Fallback for standalone / SQLite or when no tenant schemas found
        self.stdout.write(self.style.SUCCESS('Setting up Chart of Accounts in current database/schema...'))
        setup_chart_of_accounts_data()
        self.stdout.write(self.style.SUCCESS('Chart of Accounts setup completed successfully!'))
