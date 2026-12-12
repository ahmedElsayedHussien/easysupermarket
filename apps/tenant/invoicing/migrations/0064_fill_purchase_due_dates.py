"""Old credit purchases had no due date (only sales got one): each gets the supplier's terms now, from the invoice
date (the basis is new, every supplier starts «من تاريخ الفاتورة» — partners 0019). Printed per schema."""
import calendar
import datetime

from django.db import migrations


def fill(apps, schema_editor):
    Invoice = apps.get_model('invoicing', 'Invoice')
    qs = (Invoice.objects.filter(invoice_type='PURCHASE', due_date__isnull=True, payment_type__in=['CREDIT', 'SPLIT'])
          .exclude(status='CANCELLED').select_related('partner'))
    n = 0
    for inv in qs.iterator():
        if inv.payment_type == 'SPLIT' and not (inv.paid_credit or 0) > 0:
            continue
        p = inv.partner
        days = max(int(getattr(p, 'payment_terms_days', 0) or 0), 0)
        start = inv.date
        if getattr(p, 'payment_terms_basis', '') == 'MONTH_END':
            start = start.replace(day=calendar.monthrange(start.year, start.month)[1])
        Invoice.objects.filter(pk=inv.pk).update(due_date=start + datetime.timedelta(days=days))
        n += 1
    if n:
        print(f'  [{getattr(schema_editor.connection, "schema_name", "")}] تاريخ استحقاق لـ {n} فاتورة مشتريات آجلة قديمة')


class Migration(migrations.Migration):

    dependencies = [
        ('invoicing', '0063_invoice_cancel_reason_invoice_return_reason_and_more'),
        ('partners', '0019_payment_terms_basis'),
    ]

    operations = [migrations.RunPython(fill, migrations.RunPython.noop)]
