"""تحليل المبيعات (من الفواتير) وتقرير المصروفات — قايمة الدخل نفسها: reports_views.statements."""
from django.db.models import Sum, F
from django.db.models.functions import Coalesce
from decimal import Decimal
from apps.tenant.core.mixins import CustomPermissionRequiredMixin
from django.contrib import messages
from apps.tenant.core.access import filter_by_branch
from django.views.generic import TemplateView

from ._common import BranchRestrictedDenyMixin, _date_param


def _get_operating_expense_account_ids():
    """
    Returns IDs of all operating expense accounts based on chart-of-accounts tree hierarchy
    and account_type, regardless of what code numbering convention the user used.
    Excludes COGS (Cost of Goods Sold) accounts which belong in Gross Profit.
    """
    from apps.tenant.accounting.models import Account
    from apps.tenant.services.journal_service import find_system_account
    # 1. Any account with account_type == EXPENSE
    expense_account_ids = set(Account.objects.filter(account_type=Account.EXPENSE).values_list('id', flat=True))

    # 2. Any descendant of root accounts of type EXPENSE
    root_expense_accounts = Account.objects.filter(parent__isnull=True, account_type=Account.EXPENSE)
    for root in root_expense_accounts:
        expense_account_ids.update(root.get_descendants(include_self=True).values_list('id', flat=True))

    # 3. Exclude COGS accounts (تكلفة البضاعة المباعة) - uses is_cogs=True flag
    cogs_account_ids = set(Account.objects.filter(id__in=expense_account_ids, is_cogs=True).values_list('id', flat=True))
    if not cogs_account_ids:
        cogs_account_ids = {acc.pk for acc in map(find_system_account, ('5100', '5105')) if acc}

    # Also exclude contra-purchases/returns (5110, by its mapping) if present
    returns = find_system_account('5110')
    if returns is not None and returns.pk in expense_account_ids:
        cogs_account_ids.add(returns.pk)

    return expense_account_ids - cogs_account_ids


class SalesAnalysisReportView(CustomPermissionRequiredMixin, TemplateView):
    """تحليل المبيعات — from the invoices, for analysis (the accounting figures are the income statement's):
    sales, their discounts, returns and cost of the goods sold, per the branch scope. An invoice's subtotal is already
    net of its discount."""
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/sales_analysis.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from django.db.models import Count, Q, Value
        from apps.tenant.invoicing.models import Invoice, InvoiceLine
        from .statements import _period
        date_from, date_to = _period(self.request, 'date_from', 'date_to')
        zero = Decimal('0.00')
        invoices = filter_by_branch(Invoice.objects.filter(
            invoice_type__in=(Invoice.SALE, Invoice.RETURN_SALE), status=Invoice.POSTED,
            date__range=(date_from, date_to)), self.request)
        sale, ret = Q(invoice_type=Invoice.SALE), Q(invoice_type=Invoice.RETURN_SALE)
        agg = invoices.aggregate(
            net_sales=Coalesce(Sum('subtotal', filter=sale), Value(zero)),
            sales_discount=Coalesce(Sum('discount_amount', filter=sale), Value(zero)),
            net_returns=Coalesce(Sum('subtotal', filter=ret), Value(zero)),
            invoices=Count('pk', filter=sale),
        )
        lines = filter_by_branch(InvoiceLine.objects.filter(
            is_bonus=False, invoice__invoice_type__in=(Invoice.SALE, Invoice.RETURN_SALE),
            invoice__status=Invoice.POSTED, invoice__date__range=(date_from, date_to)), self.request,
            'invoice__branch')
        cogs = lines.aggregate(
            sold=Coalesce(Sum('cogs_amount', filter=Q(invoice__invoice_type=Invoice.SALE)), Value(zero)),
            returned=Coalesce(Sum('cogs_amount', filter=Q(invoice__invoice_type=Invoice.RETURN_SALE)), Value(zero)))
        net_revenue = agg['net_sales'] - agg['net_returns']
        net_cogs = cogs['sold'] - cogs['returned']
        context.update({
            'title': 'تحليل المبيعات', 'date_from': date_from, 'date_to': date_to,
            'gross_sales': agg['net_sales'] + agg['sales_discount'],       # subtotal is after the discount
            'sales_discount': agg['sales_discount'], 'net_sales': agg['net_sales'],
            'net_returns': agg['net_returns'], 'net_revenue': net_revenue,
            'net_cogs': net_cogs, 'gross_profit': net_revenue - net_cogs, 'invoices_count': agg['invoices'],
        })
        return context


class ExpenseReportView(BranchRestrictedDenyMixin, CustomPermissionRequiredMixin, TemplateView):
    permission_required = 'core.view_accounting_reports'
    template_name = 'reports/accounting_expenses.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.tenant.accounting.models import JournalItem, JournalEntry, Voucher, Expense
        from django.utils import timezone
        import datetime
        from decimal import Decimal

        date_from = _date_param(self.request, 'date_from')
        date_to = _date_param(self.request, 'date_to')
        
        today = timezone.localdate()
        if not date_from:
            date_from_obj = today.replace(day=1)
            date_from = date_from_obj.strftime('%Y-%m-%d')
        else:
            try:
                date_from_obj = datetime.datetime.strptime(date_from, '%Y-%m-%d').date()
            except ValueError:
                date_from_obj = today.replace(day=1)
                date_from = date_from_obj.strftime('%Y-%m-%d')
            
        if not date_to:
            date_to_obj = today
            date_to = date_to_obj.strftime('%Y-%m-%d')
        else:
            try:
                date_to_obj = datetime.datetime.strptime(date_to, '%Y-%m-%d').date()
            except ValueError:
                date_to_obj = today
                date_to = date_to_obj.strftime('%Y-%m-%d')

        # Query all posted journal items on expense accounts hierarchy (regardless of code digits)
        operating_expense_account_ids = _get_operating_expense_account_ids()
        expense_items = JournalItem.objects.filter(
            account_id__in=operating_expense_account_ids,
            entry__status=JournalEntry.POSTED,
            entry__date__range=[date_from_obj, date_to_obj]
        ).select_related('entry', 'account').prefetch_related('entry__items__account').order_by('-entry__date', '-entry__id')

        # Cache voucher and expense lookups for fast linking
        all_vouchers = {v.voucher_number: v.id for v in Voucher.objects.all().only('id', 'voucher_number')}
        all_expenses = {e.expense_number: e.id for e in Expense.objects.all().only('id', 'expense_number')}

        items = []

        for it in expense_items:
            net_amt = (it.debit or Decimal('0')) - (it.credit or Decimal('0'))
            if net_amt <= Decimal('0'):
                continue

            ref = it.entry.reference or ''
            
            # Determine source type and url
            if ref.startswith('PAY-'):
                source_type = 'سند صرف'
                v_id = all_vouchers.get(ref)
                url = f"/accounting/vouchers/{v_id}/" if v_id else None
            elif ref.startswith('EXP-'):
                source_type = 'مصروف مباشر'
                e_id = all_expenses.get(ref)
                url = f"/accounting/expenses/{e_id}/" if e_id else None
            elif ref.startswith('STK-') or ref.startswith('ADJ-'):
                source_type = 'تسوية مخزنية'
                url = None
            elif ref.startswith('JRN-'):
                source_type = 'قيد يومية'
                url = None
            else:
                source_type = 'حركة محاسبية'
                url = None

            # Detect contra (payment/funding) account from the credit side of the entry
            credit_items = [ci for ci in it.entry.items.all() if ci.credit > 0 and ci.account_id != it.account_id]
            payment_name = ', '.join([ci.account.name for ci in credit_items]) if credit_items else '-'

            items.append({
                'date': it.entry.date,
                'number': ref or f"JE-{it.entry.id}",
                'source_type': source_type,
                'branch_name': 'المركز الرئيسي',
                'expense_account_name': it.account.name,
                'expense_account_code': it.account.code,
                'payment_name': payment_name,
                'amount': net_amt,
                'vat_amount': Decimal('0'),
                'total_amount': net_amt,
                'description': it.description or it.entry.description or '',
                'url': url,
            })

        # Total Expense & Grouping calculated in database via SQL aggregation
        total_expenses = expense_items.aggregate(
            total=Coalesce(Sum(F('debit') - F('credit')), Decimal('0.00'))
        )['total']

        expenses_by_account = [
            {'expense_account__code': row['account__code'], 'expense_account__name': row['account__name'], 'total_amount': row['total_amount']}
            for row in expense_items.order_by().values('account__code', 'account__name').annotate(
                total_amount=Coalesce(Sum(F('debit') - F('credit')), Decimal('0.00'))
            ).filter(total_amount__gt=0).order_by('-total_amount')
        ]

        context.update({
            'date_from': date_from,
            'date_to': date_to,
            'expenses': items,
            'total_expenses': total_expenses,
            'expenses_by_account': expenses_by_account,
            'title': 'المصروفات التفصيلية'
        })
        return context
