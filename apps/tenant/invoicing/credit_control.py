"""
التحكم في الآجل على مستوى العميل: no more credit for a customer whose open invoices are overdue by more than
SystemSetting.credit_overdue_block_days (0 = off). Cash is never stopped. A user holding
invoicing.override_overdue_block may go through (recorded in the AuditLog) — never the rep from his van.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError

from apps.tenant.core.money import money

ZERO = Decimal('0')


def worst_overdue(partner, block_days):
    """The open invoice of ``partner`` overdue the most, if it is overdue by more than ``block_days``:
    (days_overdue, invoice, outstanding) — else None. Read from open_invoices (one call)."""
    from apps.tenant.accounting.allocation_services import open_invoices
    rows = (open_invoices([partner], 'SALE').get(partner.pk) or {}).get('rows') or []
    late = [r for r in rows if r['outstanding'] > 0 and r['days_overdue'] > block_days]
    if not late:
        return None
    r = max(late, key=lambda x: (x['days_overdue'], -x['invoice'].id))
    return r['days_overdue'], r['invoice'], money(r['outstanding'])


def _is_van_sale(invoice):
    rep = invoice.sales_rep if invoice.sales_rep_id else None
    return rep is not None and rep.van_warehouse_id and rep.van_warehouse_id == invoice.warehouse_id


def check_overdue_block(invoice, user, new_credit):
    """Refuse ``new_credit`` (> 0) on ``invoice`` when its customer has an invoice overdue past the setting.
    A user with invoicing.override_overdue_block goes through and it is logged; a sale from a rep's van never."""
    from apps.tenant.core.models import SystemSetting
    if money(new_credit or ZERO) <= 0 or not invoice.partner_id:
        return
    block_days = int(getattr(SystemSetting.get_settings(), 'credit_overdue_block_days', 0) or 0)
    if block_days <= 0:
        return
    worst = worst_overdue(invoice.partner, block_days)
    if worst is None:
        return
    days, late_invoice, outstanding = worst
    detail = f'أقدم فاتورة متأخرة {late_invoice.invoice_number} — الباقي عليها {outstanding:,.2f}'
    if (user is not None and getattr(user, 'is_authenticated', False) and not _is_van_sale(invoice)
            and user.has_perm('invoicing.override_overdue_block')):
        from apps.tenant.core.audit import _write
        _write('UPDATE', invoice, changes={'تجاوز منع الآجل (عميل متأخر)': [
            f'متأخر {days} يوم — {detail}', f'بيع آجل {money(new_credit):,.2f}']}, user=user)
        return
    raise ValidationError(f'العميل عنده فواتير متأخرة بـ {days} يوم — حصّل الأول. {detail}.')


def check_credit_limit(partner, new_credit, user=None, invoice=None):
    """حد ائتمان العميل (Partner.credit_limit > 0): his balance + the new credit part must not pass it. One rule for
    the rep app and the office sale. ``user`` holding invoicing.override_overdue_block goes through and it is logged
    on ``invoice`` (AuditLog); pass no user where nobody may override (the rep from his van). The POS and the
    quotation conversion do not call it.

    Inside a transaction (the posting) the customer's row is locked first and his balance read fresh: two credit
    sales of one customer at the same moment are counted one after the other, never both against the same room
    (like check_rep_credit with the rep's row). Called outside a transaction it reads the balance unlocked —
    good enough for a screen (the customer panel's «المتاح»), never the judgement: THE check is the one inside the
    posting (post_office_sale / rep_sale), under the lock."""
    from django.db import transaction
    from apps.tenant.partners.models import Partner
    new_credit = money(new_credit or ZERO)
    limit = money(getattr(partner, 'credit_limit', None) or ZERO) if partner is not None else ZERO
    if new_credit <= 0 or limit <= 0:
        return
    rows = Partner.objects.filter(pk=partner.pk)
    if transaction.get_connection().in_atomic_block:
        rows = rows.select_for_update(of=('self',))
    partner = rows.get()                                      # a fresh row: no cached balance, the current limit
    limit = money(partner.credit_limit or ZERO)
    if limit <= 0:
        return
    balance = money(Decimal(str(partner.customer_balance or 0)))
    if balance + new_credit <= limit:
        return
    if (user is not None and invoice is not None and getattr(user, 'is_authenticated', False)
            and user.has_perm('invoicing.override_overdue_block')):
        from apps.tenant.core.audit import _write
        _write('UPDATE', invoice, changes={'تجاوز حد ائتمان العميل': [
            f'الحد {limit:,.2f} — الرصيد {balance:,.2f}', f'بيع آجل {new_credit:,.2f}']}, user=user)
        return
    raise ValidationError(f'العميل هيعدّي حد الائتمان ({limit:.2f}) — رصيده الحالي {balance:.2f}.')
