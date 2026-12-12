"""Payment terms — the one place: the allowed terms, the basis, and the due date they give.

The card, the API and any import take a term only from PAYMENT_TERMS_CHOICES; the invoices' due date comes only
from compute_due_date (services.invoice_service.fill_due_date and the screens' live example)."""
import calendar
import datetime

from django.core.exceptions import ValidationError

PAYMENT_TERMS_DAYS = (0, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60)
PAYMENT_TERMS_CHOICES = [(d, 'فوري' if d == 0 else f'{d} يوم') for d in PAYMENT_TERMS_DAYS]

BASIS_INVOICE_DATE = 'INVOICE_DATE'
BASIS_MONTH_END = 'MONTH_END'
PAYMENT_TERMS_BASIS_CHOICES = [
    (BASIS_INVOICE_DATE, 'من تاريخ الفاتورة'),
    (BASIS_MONTH_END, 'من نهاية شهر الفاتورة'),
]


def month_end(d):
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def compute_due_date(invoice_date, days, basis=BASIS_INVOICE_DATE):
    """from the invoice date: date + days; from the month end: the last day of the invoice's month + days."""
    days = max(int(days or 0), 0)
    start = month_end(invoice_date) if basis == BASIS_MONTH_END else invoice_date
    return start + datetime.timedelta(days=days)


def round_up_term(days):
    """an old term not in the list -> the nearest larger one (above 60 -> 60)."""
    days = max(int(days or 0), 0)
    return next((d for d in PAYMENT_TERMS_DAYS if d >= days), PAYMENT_TERMS_DAYS[-1])


def clean_payment_terms(days, basis=None):
    """(days, basis) as stored, or ValidationError — the form, the API and any import use this."""
    try:
        days = int(str(days).strip()) if days not in (None, '') else 0
    except (TypeError, ValueError):
        raise ValidationError('مدة السداد لازم تكون رقم من القايمة.')
    if days not in PAYMENT_TERMS_DAYS:
        raise ValidationError('مدة السداد لازم تكون واحدة من: '
                              + '، '.join(label for _, label in PAYMENT_TERMS_CHOICES) + '.')
    basis = basis or BASIS_INVOICE_DATE
    if basis not in dict(PAYMENT_TERMS_BASIS_CHOICES):
        raise ValidationError('أساس الاستحقاق غير صالح.')
    return days, basis
