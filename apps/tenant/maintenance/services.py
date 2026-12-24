"""
Accounting service for maintenance tickets.
Posts a compound journal entry on delivery:

  Dr. Treasury / Bank / Wallet / Customer  ← total_revenue
  Dr. COGS-Maintenance (تكلفة قطع الغيار)  ← parts_cost_total

  Cr. Revenue-Maintenance (إيرادات الصيانة)← labor_cost
  Cr. Revenue-Sales (إيرادات مبيعات)        ← parts_selling_total
  Cr. Inventory (المخزون)                  ← parts_cost_total
"""
from decimal import Decimal

from django.utils import timezone

from django.core.exceptions import ValidationError
from apps.tenant.services.journal_service import _get_system_account
from apps.tenant.accounting.models import JournalEntry, JournalItem


def _get_customer_account(customer):
    """The customer's OWN account for a credit part — never a general receivable (refused instead)."""
    acc = (getattr(customer, 'receivable_account', None) or getattr(customer, 'account', None)) if customer else None
    if acc is None or acc.code in ('1130', '1210') or acc.children.exists():
        raise ValidationError(f'العميل «{getattr(customer, "name", "—")}» مالوش حساب خاص بيه — الآجل محتاج حساب العميل.')
    return acc


def _money_box_account(box, label):
    """The ledger account of the treasury / bank / wallet that receives the money — chosen, with an account, or
    refused (never the customer's account as a stand-in)."""
    if box is None:
        raise ValidationError(f'حدد {label}.')
    acc = box.ensure_account()
    if acc is None:
        raise ValidationError(f'{label} «{box}» مش مربوطة بحساب في الشجرة.')
    return acc


def check_ticket_credit(ticket, user):
    """A credit / split delivery: never to the walk-in cash customer, within his credit limit — the same rule and
    override as an office sale (invoicing.override_overdue_block, logged on the ticket). Lateness never blocks."""
    from apps.tenant.invoicing.credit_control import check_credit_limit
    from apps.tenant.invoicing.sale_rules import is_generic_cash_customer
    credit = ticket.remaining_amount if ticket.payment_method == ticket.PAYMENT_SPLIT else (
        ticket.total_revenue + (ticket.vat_amount or Decimal('0'))
        if ticket.payment_method == ticket.PAYMENT_CREDIT else Decimal('0'))
    credit = Decimal(str(credit or 0))
    if credit <= 0:
        return
    if is_generic_cash_customer(ticket.customer):
        raise ValidationError('الآجل لازم يكون لعميل مسجّل — مش «عميل نقدي».')
    check_credit_limit(ticket.customer, credit, user=user, invoice=ticket)


def post_maintenance_journal(ticket, user) -> JournalEntry:
    """
    Create and post the accounting journal entry for a delivered maintenance ticket.
    Called inside ticket.deliver() which is already atomic.
    """
    labor   = ticket.labor_cost
    parts_s = ticket.parts_selling_total   # parts at selling price
    parts_c = ticket.parts_cost_total      # parts at actual FIFO cost
    vat     = ticket.vat_amount or Decimal('0')
    total   = ticket.total_revenue + vat   # labor + parts_selling + VAT: what the customer pays

    if total == Decimal('0') and parts_c == Decimal('0'):
        return None  # Nothing to record (free warranty ticket)

    acc_revenue_m  = _get_system_account('4300')   # إيرادات الصيانة والمصنعيات
    acc_revenue_s  = _get_system_account('4100')   # المبيعات (قطع الغيار)
    acc_cogs_m     = _get_system_account('5105')   # تكلفة قطع الغيار المستهلكة

    lines = []
    pm = ticket.payment_method
    paid = Decimal('0')
    if pm == ticket.PAYMENT_CASH:
        paid, box_acc = total, (_money_box_account(ticket.treasury, 'الخزنة') if total > 0 else None)
    elif pm == ticket.PAYMENT_BANK_TRANSFER:
        paid, box_acc = total, (_money_box_account(ticket.bank_account, 'الحساب البنكي') if total > 0 else None)
    elif pm == ticket.PAYMENT_EWALLET:
        paid, box_acc = total, (_money_box_account(ticket.ewallet, 'المحفظة') if total > 0 else None)
    elif pm == ticket.PAYMENT_CREDIT:
        box_acc = None
    elif pm == ticket.PAYMENT_SPLIT:
        paid = ticket.paid_amount or Decimal('0')
        box = ticket.treasury or ticket.bank_account or ticket.ewallet
        box_acc = _money_box_account(box, 'الخزنة / البنك / المحفظة للدفعة الفورية') if paid > 0 else None
    else:
        raise ValidationError('طريقة الدفع غير صالحة.')
    credit = total - paid if pm in (ticket.PAYMENT_CREDIT, ticket.PAYMENT_SPLIT) else Decimal('0')
    if pm == ticket.PAYMENT_SPLIT:
        credit = ticket.remaining_amount or Decimal('0')
    if box_acc is not None and paid > 0:
        lines.append((box_acc, paid, Decimal('0'), f'تحصيل صيانة #{ticket.id}'))
    if credit > 0:
        lines.append((_get_customer_account(ticket.customer), credit, Decimal('0'),
                      f'آجل صيانة #{ticket.id} على العميل {ticket.customer.name}'))

    # the parts' cost: from «صيانة تحت التنفيذ» for parts booked there, from inventory for older ones
    wip_cost = sum((Decimal(str(p.actual_cost or 0)) for p in ticket.parts.all() if p.wip_entry_id), Decimal('0'))
    stock_cost = parts_c - wip_cost
    if parts_c > 0:
        lines.append((acc_cogs_m, parts_c, Decimal('0'), 'تكلفة قطع الغيار المستهلكة'))
    if labor > 0:
        lines.append((acc_revenue_m, Decimal('0'), labor, 'إيرادات المصنعية'))
    if parts_s > 0:
        lines.append((acc_revenue_s, Decimal('0'), parts_s, 'إيرادات بيع قطع الغيار'))
    # each added tax on its own account — from its service document's tax lines (none without one)
    from apps.tenant.invoicing.line_taxes import document_tax_postings
    for acc, amount, names in document_tax_postings(ticket.service_invoice if ticket.service_invoice_id else None):
        lines.append((acc, Decimal('0'), amount, f'{"، ".join(names)} - صيانة #{ticket.id}'))
    if wip_cost > 0:
        lines.append((_get_system_account('1146'), Decimal('0'), wip_cost, 'قطع الغيار من «تحت التنفيذ»'))
    if stock_cost > 0:
        from apps.tenant.inventory.inventory_account import split_by_store
        for acc, amount in split_by_store([(p.warehouse, Decimal(str(p.actual_cost or 0)))
                                           for p in ticket.parts.all() if not p.wip_entry_id]):
            lines.append((acc, Decimal('0'), amount, 'خصم تكلفة قطع الغيار من المخزون'))

    from apps.tenant.accounting.posting import post_entry
    from apps.tenant.inventory.stock_value import stock_operation
    # an older part (added before «تحت التنفيذ») leaves 1140 only now, its goods long gone: a cost adjustment
    legacy = next((p for p in ticket.parts.all() if not p.wip_entry_id and (p.actual_cost or 0) > 0), None)
    with stock_operation(product=legacy.product if legacy else None, warehouse=legacy.warehouse if legacy else None,
                         reference=f'صيانة-#{ticket.id}'):
        return post_entry(
            date=timezone.localdate(ticket.delivered_at), reference=f'صيانة-#{ticket.id}',   # the local day, not UTC's
            description=f'تسليم تذكرة صيانة #{ticket.id} — {ticket.device_model} '
                        f'({ticket.get_payment_method_display()})',
            lines=lines, user=user, source=ticket)


def wip_report(user=None):
    """«صيانة تحت التنفيذ»: the account's balance against the cost of the parts on open tickets — for a branch user his
    branch's entries and tickets."""
    from django.db.models import Sum
    from apps.tenant.accounting.models import JournalItem
    from .models import MaintenanceTicket, TicketPart
    acc = _get_system_account('1146')
    from apps.tenant.core.access import filter_by_user_branch
    items, parts = JournalItem.objects.filter(account=acc, entry__status='POSTED'), TicketPart.objects.all()
    if user is not None:
        items = filter_by_user_branch(items, user, 'entry__branch')
        parts = filter_by_user_branch(parts, user, 'ticket__branch')
    agg = items.aggregate(d=Sum('debit'), c=Sum('credit'))
    ledger = (agg['d'] or Decimal('0')) - (agg['c'] or Decimal('0'))
    open_parts = parts.exclude(ticket__status__in=MaintenanceTicket.CLOSED_STATUSES) \
        .exclude(ticket__status=MaintenanceTicket.STATUS_DONE, ticket__journal_entry__isnull=False)
    booked = open_parts.filter(wip_entry__isnull=False).aggregate(s=Sum('actual_cost'))['s'] or Decimal('0')
    unbooked = open_parts.filter(wip_entry__isnull=True, actual_cost__gt=0)
    return {'ledger': ledger, 'parts_cost': booked, 'diff': booked - ledger, 'unbooked': unbooked.count(),
            'tickets': (open_parts.values('ticket_id', 'ticket__device_model', 'ticket__customer__name')
                        .annotate(cost=Sum('actual_cost')).order_by('ticket_id'))}


def technicians_for(branch):
    """The users a ticket of ``branch`` may be given to: the active employees of that branch (no branch: every active
    user — a ticket always has one, from the user's or the header's branch)."""
    from django.contrib.auth import get_user_model
    users = get_user_model().objects.filter(is_active=True).order_by('first_name', 'username')
    return users.filter(employee_profile__branch=branch) if branch is not None else users


def check_technician(value, branch):
    """The technician's id from a form (None for none) — refused when he is not one of technicians_for(branch)."""
    value = str(value or '').strip()
    if not value:
        return None
    if not value.isdigit() or not technicians_for(branch).filter(pk=int(value)).exists():
        raise ValueError('الفني لازم يكون من موظفين فرع التذكرة.')
    return int(value)
