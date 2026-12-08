"""The shared dimensions, defined once: every source builds its own from these with the path to the field in its
rows, under the SAME key — so a later report can put figures of several sources (sales + stock per product) side
by side on one dimension."""
import datetime

from django.db.models import Case, CharField, DateField, F, Func, OuterRef, Subquery, Value, When
from django.db.models.functions import ExtractHour, ExtractIsoWeekDay, ExtractYear, TruncMonth, TruncQuarter

from .datasets import Dimension, Lookup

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


def product(path='product'):
    return Dimension('الصنف', f'{path}_id', f'{path}__name', drill_filter=f'{path}_id',
                     lookup=Lookup('inventory.Product', 'name', ('name', 'barcode')))


def category(path='product__category'):
    return Dimension('الفئة', f'{path}_id', f'{path}__name', drill_filter=f'{path}_id', empty_label='بدون فئة',
                     lookup=Lookup('inventory.Category', 'name', small=True))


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
                                   extra={'partner_type__in': ('CUSTOMER', 'BOTH')}))


def supplier(path='invoice__partner'):
    return Dimension('المورد', f'{path}_id', f'{path}__name', drill_filter=f'{path}_id', empty_label='بدون مورد',
                     lookup=Lookup('partners.Partner', 'name', ('name', 'phone'),
                                   extra={'partner_type__in': ('SUPPLIER', 'BOTH')}))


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
