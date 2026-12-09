"""The shared dimensions, defined once: every source builds its own from these with the path to the field in its
rows, under the SAME key — so a later report can put figures of several sources (sales + stock per product) side
by side on one dimension."""
import datetime

from django.db.models import Case, CharField, DateField, F, Func, OuterRef, Subquery, Value, When
from django.db.models.functions import ExtractHour, ExtractIsoWeekDay, ExtractYear, TruncMonth, TruncQuarter

from dataclasses import dataclass

from .datasets import OPTIONS_LIMIT, Attribute, Dimension, Lookup

WEEKDAYS = {1: 'الاتنين', 2: 'التلات', 3: 'الأربع', 4: 'الخميس', 5: 'الجمعة', 6: 'السبت', 7: 'الحد'}
HOURS = {h: f'{h:02d}:00' for h in range(24)}


class SaturdayWeek(Func):
    """The Saturday on or before a date (the Egyptian week) — periods.week_start, in SQL."""
    output_field = DateField()

    def as_sql(self, compiler, connection, **extra):
        sql, params = compiler.compile(self.source_expressions[0])
        return f'({sql} - MOD(CAST(EXTRACT(ISODOW FROM {sql}) AS integer) + 1, 7))', [*params, *params]


def _day_label(value):
    return f'{WEEKDAYS[value.isoweekday()]} {value.isoformat()}' if isinstance(value, datetime.date) else '—'


def _week_label(value):
    return 'أسبوع يبدأ \u200e' + value.isoformat() + '\u200e' if isinstance(value, datetime.date) else '—'


def _username(value):
    from apps.tenant.core.usernames import display_username
    return display_username(value) if value else '—'


def _base_unit(path):
    """The product's base unit name — a reverse relation, so a Subquery (one value per product)."""
    from apps.tenant.inventory.models import ProductUoM
    return Subquery(ProductUoM.objects.filter(product_id=OuterRef(f'{path}_id'), is_base=True)
                    .values('uom__name')[:1])


def product_attributes(path='product'):
    return {
        'barcode': Attribute('الباركود', f'{path}__barcode'),
        'category': Attribute('الفئة', f'{path}__category__name'),
        'brand': Attribute('الماركة', f'{path}__brand__name'),
        'base_unit': Attribute('الوحدة الأساسية', _base_unit(path)),
        'sale_price': Attribute('سعر البيع', f'{path}__sale_price', 'money'),
    }


def product(path='product'):
    return Dimension('الصنف', f'{path}_id', f'{path}__name', drill_filter=f'{path}_id',
                     lookup=Lookup('inventory.Product', 'name', ('name', 'barcode')),
                     attributes=product_attributes(path))


def category(path='product__category'):
    return Dimension('الفئة', f'{path}_id', f'{path}__name', drill_filter=f'{path}_id', empty_label='بدون فئة',
                     lookup=Lookup('inventory.Category', 'name', small=True))


def brand(path='product__brand'):
    return Dimension('الماركة', f'{path}_id', f'{path}__name', drill_filter=f'{path}_id', empty_label='بدون ماركة',
                     lookup=Lookup('inventory.Brand', 'name', small=True))


def parent_category(path='product__category'):
    """The top category: the root of the category's tree (level 0, the same tree_id), however deep it is."""
    from apps.tenant.inventory.models import Category
    root = Category.objects.filter(tree_id=OuterRef(f'{path}__tree_id'), level=0)
    return Dimension('الفئة الرئيسية', Subquery(root.values('pk')[:1]), Subquery(root.values('name')[:1]),
                     empty_label='بدون فئة',
                     lookup=Lookup('inventory.Category', 'name', small=True, extra={'level': 0}))


def customer(path='invoice__partner'):
    return Dimension('العميل', f'{path}_id', f'{path}__name', drill_filter=f'{path}_id', empty_label='عميل نقدي',
                     lookup=Lookup('partners.Partner', 'name', ('name', 'phone'),
                                   extra={'partner_type__in': ('CUSTOMER', 'BOTH')}),
                     attributes={
                         'phone': Attribute('التليفون', f'{path}__phone'),
                         'region': Attribute('المنطقة', f'{path}__eta_region_city'),
                         'address': Attribute('العنوان', f'{path}__address'),
                         'sales_rep': Attribute('المندوب المسئول', f'{path}__sales_rep__employee__user__username',
                                                label_fn=_username),
                         'credit_limit': Attribute('حد الائتمان', f'{path}__credit_limit', 'money'),
                     })


def supplier(path='invoice__partner'):
    return Dimension('المورد', f'{path}_id', f'{path}__name', drill_filter=f'{path}_id', empty_label='بدون مورد',
                     lookup=Lookup('partners.Partner', 'name', ('name', 'phone'),
                                   extra={'partner_type__in': ('SUPPLIER', 'BOTH')}),
                     attributes={
                         'phone': Attribute('التليفون', f'{path}__phone'),
                         'tax_id': Attribute('الرقم الضريبي', f'{path}__tax_id'),
                     })


def branch(path='invoice__branch'):
    return Dimension('الفرع', f'{path}_id', f'{path}__name', drill_filter=f'{path}_id',
                     lookup=Lookup('core.Branch', 'name', small=True, branch_field='pk'))


def warehouse(path='invoice__warehouse'):
    return Dimension('المخزن', f'{path}_id', f'{path}__name', drill_filter=f'{path}_id',
                     lookup=Lookup('inventory.Warehouse', 'name', small=True, branch_field='branch_id'))


WAREHOUSE_KINDS = {'NORMAL': 'مخزن عادي', 'DAMAGED': 'مخزن توالف'}


def warehouse_kind(path='warehouse'):
    """A normal warehouse, or a damaged-goods one (is_damaged: what enters it is «تالف»)."""
    return Dimension('نوع المخزن', Case(When(**{f'{path}__is_damaged': True}, then=Value('DAMAGED')),
                                        default=Value('NORMAL'), output_field=CharField()),
                     kind='text', choices=WAREHOUSE_KINDS)


def user(path, label='المستخدم', empty_label='—'):
    return Dimension(label, f'{path}_id', f'{path}__username', drill_filter=f'{path}_id', label_fn=_username,
                     empty_label=empty_label,
                     lookup=Lookup('auth.User', 'username', ('username', 'first_name', 'last_name'), small=True,
                                   extra={'is_active': True}))


def dates(path):
    """day / week (from Saturday) / month / quarter / year / weekday of a date field (a document's date — the day
    it belongs to, not the moment it was keyed in)."""
    return {
        'day': Dimension('اليوم', path, kind='date', drill_filter=path, label_fn=_day_label),
        'week': Dimension('الأسبوع', SaturdayWeek(F(path)), kind='date', label_fn=_week_label),
        'month': Dimension('الشهر', TruncMonth(path), kind='date'),
        'quarter': Dimension('الربع', TruncQuarter(path), kind='date'),
        'year': Dimension('السنة', ExtractYear(path), kind='int'),
        'weekday': Dimension('يوم الأسبوع', ExtractIsoWeekDay(path), kind='int', choices=WEEKDAYS),
    }


def hour(path):
    """The hour of a moment (when it was keyed in), in Cairo time (the active time zone)."""
    return {'hour': Dimension('الساعة', ExtractHour(path), kind='int', choices=HOURS)}


@dataclass(frozen=True)
class ReasonLookup(Lookup):
    """أسباب الحركات of some kinds — their value is the reason's CODE (the same in every company, so a ready report
    can filter «تالف» by ADJ_DAMAGED)."""
    kinds: tuple = ()

    def options(self, request, q='', ids=None):
        from apps.tenant.core.models import ReasonCode
        qs = ReasonCode.objects.filter(kind__in=self.kinds)
        if ids is not None:
            qs = qs.filter(code__in=ids)
        elif q:
            qs = qs.filter(name__icontains=q)
        return list(qs.order_by('kind', 'sort', 'name').values_list('code', 'name')[:OPTIONS_LIMIT * 10])


def reason(group, display, kinds):
    """The reason of a movement (core.reasons) — none on older records («غير محدد»)."""
    return Dimension('السبب', group, display, kind='text', empty_label='غير محدد',
                     lookup=ReasonLookup('core.ReasonCode', 'name', small=True, kinds=tuple(kinds)))
