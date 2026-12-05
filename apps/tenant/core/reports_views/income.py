"""قايمة الدخل وتفصيلها وتقرير المصروفات."""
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
    # 1. Any account with account_type == EXPENSE
    expense_account_ids = set(Account.objects.filter(account_type=Account.EXPENSE).values_list('id', flat=True))

    # 2. Any descendant of root accounts of type EXPENSE
    root_expense_accounts = Account.objects.filter(parent__isnull=True, account_type=Account.EXPENSE)
    for root in root_expense_accounts:
        expense_account_ids.update(root.get_descendants(include_self=True).values_list('id', flat=True))

    # 3. Exclude COGS accounts (تكلفة البضاعة المباعة) - uses is_cogs=True flag
    cogs_account_ids = set(Account.objects.filter(id__in=expense_account_ids, is_cogs=True).values_list('id', flat=True))
    if not cogs_account_ids:
        cogs_account_ids = set(Account.objects.filter(code__in=['5100', '5105']).values_list('id', flat=True))
    
    # Also exclude contra-purchases/returns (5110) if present
    cogs_account_ids.update(Account.objects.filter(id__in=expense_account_ids, code='5110').values_list('id', flat=True))

    return expense_account_ids - cogs_account_ids


class IncomeStatementReportView(BranchRestrictedDenyMixin, CustomPermissionRequiredMixin, TemplateView):
    # Depending on your permissions, you can use something appropriate
    permission_required = 'core.view_accounting_reports'
    template_name = 'reports/accounting_income_statement.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.tenant.invoicing.models import Invoice, InvoiceLine
        from apps.tenant.accounting.models import Expense
        from django.db.models import Sum
        from django.utils import timezone
        import datetime

        date_from = _date_param(self.request, 'date_from')
        date_to = _date_param(self.request, 'date_to')
        
        today = timezone.localdate()
        if date_from:
            try:
                date_from_obj = datetime.datetime.strptime(date_from, '%Y-%m-%d').date()
            except ValueError:
                messages.warning(self.request, 'تاريخ البداية غير صالح، تم استخدام القيمة الافتراضية.')
                date_from = None
        if not date_from:
            date_from_obj = today.replace(day=1)
            date_from = date_from_obj.strftime('%Y-%m-%d')

        if date_to:
            try:
                date_to_obj = datetime.datetime.strptime(date_to, '%Y-%m-%d').date()
            except ValueError:
                messages.warning(self.request, 'تاريخ النهاية غير صالح، تم استخدام القيمة الافتراضية.')
                date_to = None
        if not date_to:
            date_to_obj = today
            date_to = date_to_obj.strftime('%Y-%m-%d')

        # 1. Sales Revenue
        sales_invoices = Invoice.objects.filter(
            invoice_type=Invoice.SALE,
            status=Invoice.POSTED,
            date__range=[date_from_obj, date_to_obj]
        )
        sales_invoices = filter_by_branch(sales_invoices, self.request)
        sales_data = sales_invoices.aggregate(
            total_subtotal=Sum('subtotal'),
            total_discount=Sum('discount_amount')
        )
        gross_sales = sales_data['total_subtotal'] or 0
        sales_discount = sales_data['total_discount'] or 0
        net_sales = gross_sales - sales_discount

        # 2. Sales Returns
        return_invoices = Invoice.objects.filter(
            invoice_type=Invoice.RETURN_SALE,
            status=Invoice.POSTED,
            date__range=[date_from_obj, date_to_obj]
        )
        return_invoices = filter_by_branch(return_invoices, self.request)
        returns_data = return_invoices.aggregate(
            total_subtotal=Sum('subtotal'),
            total_discount=Sum('discount_amount')
        )
        gross_returns = returns_data['total_subtotal'] or 0
        returns_discount = returns_data['total_discount'] or 0
        net_returns = gross_returns - returns_discount

        # Actual Net Revenue
        net_revenue = net_sales - net_returns

        # 3. Cost of Goods Sold (COGS)
        sales_cogs = filter_by_branch(InvoiceLine.objects.filter(is_bonus=False, 
            invoice__invoice_type=Invoice.SALE,
            invoice__status=Invoice.POSTED,
            invoice__date__range=[date_from_obj, date_to_obj]
        ), self.request, 'invoice__branch').aggregate(total_cogs=Sum('cogs_amount'))['total_cogs'] or 0
        
        returns_cogs = filter_by_branch(InvoiceLine.objects.filter(is_bonus=False, 
            invoice__invoice_type=Invoice.RETURN_SALE,
            invoice__status=Invoice.POSTED,
            invoice__date__range=[date_from_obj, date_to_obj]
        ), self.request, 'invoice__branch').aggregate(total_cogs=Sum('cogs_amount'))['total_cogs'] or 0
        
        net_cogs = sales_cogs - returns_cogs

        # 4. Gross Profit
        gross_profit = net_revenue - net_cogs

        # 5. Operating Expenses (All posted ledger movements on expense accounts hierarchy)
        from apps.tenant.accounting.models import JournalItem, Account, JournalEntry
        operating_expense_account_ids = _get_operating_expense_account_ids()
        operating_expense_items = JournalItem.objects.filter(
            account_id__in=operating_expense_account_ids,
            entry__status=JournalEntry.POSTED,
            entry__date__range=[date_from_obj, date_to_obj]
        ).select_related('account')

        # تجميع وحساب المصروفات وتصنيفها في قاعدة البيانات مباشرة بـ SQL
        total_expenses = operating_expense_items.aggregate(
            total=Coalesce(Sum(F('debit') - F('credit')), Decimal('0.00'))
        )['total']

        expenses_by_account = [
            {'expense_account__code': row['account__code'], 'expense_account__name': row['account__name'], 'total_amount': row['total_amount']}
            for row in operating_expense_items.values('account__code', 'account__name').annotate(
                total_amount=Coalesce(Sum(F('debit') - F('credit')), Decimal('0.00'))
            ).filter(total_amount__gt=0).order_by('-total_amount')
        ]

        # 6. Net Profit
        net_profit = gross_profit - total_expenses

        context.update({
            'date_from': date_from,
            'date_to': date_to,
            'gross_sales': gross_sales,
            'sales_discount': sales_discount,
            'net_sales': net_sales,
            'net_returns': net_returns,
            'net_revenue': net_revenue,
            'net_cogs': net_cogs,
            'gross_profit': gross_profit,
            'total_expenses': total_expenses,
            'expenses_by_account': expenses_by_account,
            'net_profit': net_profit,
            'title': 'قائمة الدخل (الأرباح والخسائر)'
        })
        return context


class IncomeStatementDetailView(BranchRestrictedDenyMixin, CustomPermissionRequiredMixin, TemplateView):
    """
    تقرير تفصيلي لحركات وبنود قائمة الدخل (Drill-Down):
    يعرض الفواتير والقيود والعمليات المكونة لأي رقم في قائمة الدخل.
    """
    permission_required = 'core.view_accounting_reports'
    template_name = 'reports/accounting_income_statement_detail.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.tenant.invoicing.models import Invoice, InvoiceLine
        from apps.tenant.accounting.models import JournalItem, Account, JournalEntry
        from django.db.models import Sum, F, Case, When, Value, DecimalField
        from django.db.models.functions import Coalesce
        from django.utils import timezone
        import datetime
        from decimal import Decimal
        from django.core.paginator import Paginator
        from django.urls import reverse

        detail_type = self.request.GET.get('type', 'gross_sales')
        account_code = self.request.GET.get('account')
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

        title = ""
        badge_type = ""
        qs = None

        def get_inv_url(inv_id):
            try:
                return reverse('invoicing:invoice_detail', kwargs={'invoice_id': inv_id})
            except Exception:
                return f"/invoicing/invoice/{inv_id}/"

        def get_entry_url(entry_id):
            try:
                return reverse('accounting:journal_detail', kwargs={'pk': entry_id})
            except Exception:
                return f"/accounting/journals/{entry_id}/"

        if detail_type in ['gross_sales', 'sales_discount', 'net_sales']:
            qs = Invoice.objects.filter(
                invoice_type=Invoice.SALE,
                status=Invoice.POSTED,
                date__range=[date_from_obj, date_to_obj]
            ).select_related('partner', 'branch').order_by('-date', '-id')
            qs = filter_by_branch(qs, self.request)

            if detail_type == 'sales_discount':
                title = "تفاصيل خصومات المبيعات"
                badge_type = "discount"
                qs = qs.filter(discount_amount__gt=0)
                total_amount = qs.aggregate(t=Coalesce(Sum('discount_amount'), Value(0), output_field=DecimalField()))['t']
            elif detail_type == 'gross_sales':
                title = "تفاصيل إجمالي المبيعات (قبل الخصم)"
                badge_type = "sales"
                total_amount = qs.aggregate(t=Coalesce(Sum('subtotal'), Value(0), output_field=DecimalField()))['t']
            else: # net_sales
                title = "تفاصيل إجمالي المبيعات الصافية"
                badge_type = "sales"
                total_amount = qs.aggregate(
                    t=Coalesce(Sum(F('subtotal') - Coalesce(F('discount_amount'), Value(0), output_field=DecimalField())), Value(0), output_field=DecimalField())
                )['t']

        elif detail_type == 'sales_returns':
            title = "تفاصيل مردودات المبيعات (المرتجعات)"
            badge_type = "returns"
            qs = Invoice.objects.filter(
                invoice_type=Invoice.RETURN_SALE,
                status=Invoice.POSTED,
                date__range=[date_from_obj, date_to_obj]
            ).select_related('partner', 'branch').order_by('-date', '-id')
            qs = filter_by_branch(qs, self.request)
            total_amount = qs.aggregate(
                t=Coalesce(Sum(F('subtotal') - Coalesce(F('discount_amount'), Value(0), output_field=DecimalField())), Value(0), output_field=DecimalField())
            )['t']

        elif detail_type == 'net_revenue':
            title = "تفاصيل صافي الإيرادات (المبيعات والمردودات)"
            badge_type = "net_revenue"
            qs = Invoice.objects.filter(
                invoice_type__in=[Invoice.SALE, Invoice.RETURN_SALE],
                status=Invoice.POSTED,
                date__range=[date_from_obj, date_to_obj]
            ).select_related('partner', 'branch').order_by('-date', '-id')
            qs = filter_by_branch(qs, self.request)
            net_expr = F('subtotal') - Coalesce(F('discount_amount'), Value(0), output_field=DecimalField())
            total_amount = qs.aggregate(
                t=Coalesce(Sum(Case(When(invoice_type=Invoice.RETURN_SALE, then=-net_expr), default=net_expr, output_field=DecimalField())), Value(0), output_field=DecimalField())
            )['t']

        elif detail_type == 'cogs':
            title = "تفاصيل تكلفة البضاعة المباعة (COGS)"
            badge_type = "cogs"
            qs = InvoiceLine.objects.filter(is_bonus=False, 
                invoice__invoice_type__in=[Invoice.SALE, Invoice.RETURN_SALE],
                invoice__status=Invoice.POSTED,
                invoice__date__range=[date_from_obj, date_to_obj]
            ).select_related('invoice', 'product', 'invoice__partner', 'invoice__branch').order_by('-invoice__date', '-id')
            qs = filter_by_branch(qs, self.request, 'invoice__branch')
            total_amount = qs.aggregate(
                t=Coalesce(Sum(Case(When(invoice__invoice_type=Invoice.RETURN_SALE, then=-Coalesce(F('cogs_amount'), Value(0), output_field=DecimalField())), default=Coalesce(F('cogs_amount'), Value(0), output_field=DecimalField()), output_field=DecimalField())), Value(0), output_field=DecimalField())
            )['t']

        elif detail_type == 'expenses':
            badge_type = "expenses"
            operating_expense_account_ids = _get_operating_expense_account_ids()
            qs = JournalItem.objects.filter(
                account_id__in=operating_expense_account_ids,
                entry__status=JournalEntry.POSTED,
                entry__date__range=[date_from_obj, date_to_obj]
            ).select_related('account', 'entry').order_by('-entry__date', '-id')

            if account_code:
                qs = qs.filter(account__code=account_code)
                acc = Account.objects.filter(code=account_code).first()
                acc_name = acc.name if acc else account_code
                title = f"تفاصيل مصروف: {acc_name} ({account_code})"
            else:
                title = "تفاصيل المصروفات التشغيلية الإجمالية"

            total_amount = qs.aggregate(
                t=Coalesce(Sum(Coalesce(F('debit'), Value(0), output_field=DecimalField()) - Coalesce(F('credit'), Value(0), output_field=DecimalField())), Value(0), output_field=DecimalField())
            )['t']
        else:
            total_amount = Decimal('0')
            qs = Invoice.objects.none()

        # Database-level pagination (loads only 50 items instead of looping over thousands in memory)
        page_number = self.request.GET.get('page', 1)
        paginator = Paginator(qs, 50)
        page_obj = paginator.get_page(page_number)

        records = []
        for item in page_obj:
            if detail_type in ['sales_discount', 'gross_sales', 'net_sales', 'sales_returns', 'net_revenue']:
                inv = item
                is_return = inv.invoice_type == Invoice.RETURN_SALE
                sub = inv.subtotal or Decimal('0')
                disc = inv.discount_amount or Decimal('0')
                net_val = sub - disc
                if detail_type == 'sales_discount':
                    focus = disc
                elif detail_type == 'gross_sales':
                    focus = sub
                elif detail_type == 'sales_returns':
                    focus = net_val
                elif detail_type == 'net_revenue':
                    focus = -net_val if is_return else net_val
                else:
                    focus = net_val

                records.append({
                    'number': inv.invoice_number,
                    'id': inv.id,
                    'url': get_inv_url(inv.id),
                    'date': inv.date,
                    'partner': inv.partner.name if inv.partner else 'عميل نقدي',
                    'branch': inv.branch.name if inv.branch else '—',
                    'subtotal': -sub if (is_return and detail_type == 'net_revenue') else sub,
                    'discount': disc,
                    'net': -net_val if (is_return and detail_type == 'net_revenue') else net_val,
                    'tax': inv.tax_amount,
                    'total': -inv.total_amount if (is_return and detail_type == 'net_revenue') else inv.total_amount,
                    'amount_focus': focus,
                    'status': inv.get_payment_type_display(),
                    'is_return': is_return,
                    'doc_type': 'مرتجع بيع' if is_return else 'فاتورة بيع'
                })
            elif detail_type == 'cogs':
                l = item
                is_return = l.invoice.invoice_type == Invoice.RETURN_SALE
                line_cogs = l.cogs_amount or Decimal('0')
                signed_cogs = -line_cogs if is_return else line_cogs
                records.append({
                    'number': l.invoice.invoice_number,
                    'invoice_id': l.invoice.id,
                    'url': get_inv_url(l.invoice.id),
                    'date': l.invoice.date,
                    'product_name': l.product.name if l.product else '—',
                    'barcode': l.product.barcode if l.product else '',
                    'quantity': -l.quantity if is_return else l.quantity,
                    'unit_price': l.unit_price,
                    'unit_cost': (line_cogs / l.quantity if l.quantity else Decimal('0')),
                    'cogs_amount': signed_cogs,
                    'partner': l.invoice.partner.name if l.invoice.partner else 'عميل نقدي',
                    'doc_type': 'مرتجع بيع' if is_return else 'فاتورة بيع',
                    'is_return': is_return
                })
            elif detail_type == 'expenses':
                it = item
                net_val = (it.debit or Decimal('0')) - (it.credit or Decimal('0'))
                records.append({
                    'number': it.entry.reference or f"#{it.entry.id}",
                    'entry_id': it.entry.id,
                    'url': get_entry_url(it.entry.id),
                    'date': it.entry.date,
                    'account_code': it.account.code,
                    'account_name': it.account.name,
                    'description': it.description or it.entry.description or '—',
                    'debit': it.debit or Decimal('0'),
                    'credit': it.credit or Decimal('0'),
                    'net_amount': net_val,
                })

        context.update({
            'title': title,
            'detail_type': detail_type,
            'account_code': account_code,
            'badge_type': badge_type,
            'date_from': date_from,
            'date_to': date_to,
            'records': records,
            'page_obj': page_obj,
            'is_paginated': page_obj.has_other_pages(),
            'records_count': paginator.count,
            'total_amount': total_amount,
        })
        return context


class ExpenseReportView(BranchRestrictedDenyMixin, CustomPermissionRequiredMixin, TemplateView):
    permission_required = 'core.view_accounting_reports'
    template_name = 'reports/accounting_expenses.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.tenant.accounting.models import JournalItem, Account, JournalEntry, Voucher, Expense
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
        accounts_map = {}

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
