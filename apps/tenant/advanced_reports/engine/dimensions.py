"""The shared dimensions, defined once: every source builds its own from these with the path to the field in its
rows, under the SAME key — so a later report can put figures of several sources (sales + stock per product) side
by side on one dimension."""
from django.db.models import F
from django.db.models.functions import (Coalesce, ExtractHour, ExtractIsoWeekDay, ExtractYear, TruncMonth,
                                        TruncQuarter, TruncWeek)

from .datasets import Dimension, Lookup

WEEKDAYS = {1: 'الاتنين', 2: 'التلات', 3: 'الأربع', 4: 'الخميس', 5: 'الجمعة', 6: 'السبت', 7: 'الحد'}
HOURS = {h: f'{h:02d}:00' for h in range(24)}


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
    """The top category: a category's parent, or the category itself when it has none."""
    return Dimension('الفئة الرئيسية', Coalesce(F(f'{path}__parent_id'), F(f'{path}_id')),
                     Coalesce(F(f'{path}__parent__name'), F(f'{path}__name')), empty_label='بدون فئة',
                     lookup=Lookup('inventory.Category', 'name', small=True, extra={'parent__isnull': True}))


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


def user(path, label='المستخدم', empty_label='—'):
    return Dimension(label, f'{path}_id', f'{path}__username', drill_filter=f'{path}_id', label_fn=_username,
                     empty_label=empty_label,
                     lookup=Lookup('auth.User', 'username', ('username', 'first_name', 'last_name'), small=True,
                                   extra={'is_active': True}))


def dates(path):
    """day / week / month / quarter / year of a date field."""
    return {
        'day': Dimension('اليوم', path, kind='date', drill_filter=path),
        'week': Dimension('الأسبوع', TruncWeek(path), kind='date'),
        'month': Dimension('الشهر', TruncMonth(path), kind='date'),
        'quarter': Dimension('الربع', TruncQuarter(path), kind='date'),
        'year': Dimension('السنة', ExtractYear(path), kind='int'),
    }


def time_of_day(path):
    """hour / weekday of a moment, in Cairo time (the active time zone)."""
    return {
        'hour': Dimension('الساعة', ExtractHour(path), kind='int', choices=HOURS),
        'weekday': Dimension('يوم الأسبوع', ExtractIsoWeekDay(path), kind='int', choices=WEEKDAYS),
    }
