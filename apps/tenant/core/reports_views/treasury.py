"""الخزن والسيولة: كشف الخزنة، مركز السيولة، سندات النقدية، التحويلات الداخلية، التدفق النقدي."""
from django.db import models
from apps.tenant.core.mixins import CustomPermissionRequiredMixin
from apps.tenant.core.access import filter_by_branch, get_branch_scope, is_branch_restricted, is_branch_unassigned
from django.utils import timezone
from django.views.generic import TemplateView

from ._common import BranchRestrictedDenyMixin, _date_param


def _scope_treasuries(qs, request):
    """Restrict a Treasury queryset to the request's branch scope."""
    return filter_by_branch(qs, request, 'branch')


class TreasuryStatementReportView(CustomPermissionRequiredMixin, TemplateView):
    permission_required = 'core.view_accounting_reports'
    template_name = 'reports/accounting_treasury.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.tenant.accounting.models import Treasury, BankAccount, EWallet, JournalItem, JournalEntry
        from django.db.models import Sum
        from django.utils import timezone
        import datetime
        from decimal import Decimal

        treasuries = list(_scope_treasuries(Treasury.objects.all(), self.request).select_related('branch', 'account'))
        if is_branch_restricted(self.request):
            # Bank accounts / e-wallets are company-level (no branch): hidden from branch staff.
            bank_accounts = []
            ewallets = []
        else:
            bank_accounts = list(BankAccount.objects.select_related('account'))
            ewallets = list(EWallet.objects.select_related('account'))

        # Compute every dropdown balance in one batch (read-only).
        from apps.tenant.services.journal_service import with_balances
        with_balances(treasuries + bank_accounts + ewallets)

        selected_account_val = self.request.GET.get('account') or self.request.GET.get('treasury')
        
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

        selected_obj = None
        statement_lines = []
        starting_balance = Decimal('0')
        total_in = Decimal('0')
        total_out = Decimal('0')
        ending_balance = Decimal('0')
        selected_account_type = ''
        val_str = ''

        if selected_account_val:
            val_str = str(selected_account_val).strip()
            if val_str.startswith('treasury_'):
                t_id = val_str.split('_')[1]
                selected_obj = next((t for t in treasuries if str(t.id) == str(t_id)), None)
                selected_account_type = 'خزينة نقدية'
            elif val_str.startswith('bank_'):
                b_id = val_str.split('_')[1]
                selected_obj = next((b for b in bank_accounts if str(b.id) == str(b_id)), None)
                selected_account_type = 'حساب بنكي'
            elif val_str.startswith('wallet_'):
                w_id = val_str.split('_')[1]
                selected_obj = next((w for w in ewallets if str(w.id) == str(w_id)), None)
                selected_account_type = 'محفظة إلكترونية'
            else:
                # Backward compatibility for plain integer ID
                selected_obj = next((t for t in treasuries if str(t.id) == str(val_str)), None)
                if selected_obj:
                    selected_account_type = 'خزينة نقدية'
                    val_str = f"treasury_{selected_obj.id}"
                else:
                    selected_obj = next((b for b in bank_accounts if str(b.id) == str(val_str)), None)
                    if selected_obj:
                        selected_account_type = 'حساب بنكي'
                        val_str = f"bank_{selected_obj.id}"
                    else:
                        selected_obj = next((w for w in ewallets if str(w.id) == str(val_str)), None)
                        if selected_obj:
                            selected_account_type = 'محفظة إلكترونية'
                            val_str = f"wallet_{selected_obj.id}"

            if selected_obj:
                account = selected_obj.account
                if account:
                    # the posted entries before «from» only: the opening balance is booked by an entry
                    # (book_opening_balance) — adding the field on top counted it twice
                    prev_items = JournalItem.objects.filter(
                        account=account,
                        entry__status=JournalEntry.POSTED,
                        entry__date__lt=date_from_obj
                    ).aggregate(
                        total_debit=Sum('debit'),
                        total_credit=Sum('credit')
                    )
                    
                    prev_debit = prev_items['total_debit'] or Decimal('0')
                    prev_credit = prev_items['total_credit'] or Decimal('0')
                    
                    starting_balance = prev_debit - prev_credit
                    
                    period_items = JournalItem.objects.filter(
                        account=account,
                        entry__status=JournalEntry.POSTED,
                        entry__date__range=[date_from_obj, date_to_obj]
                    ).select_related('entry').order_by('entry__date', 'entry__id')
                    
                    current_bal = starting_balance
                    for item in period_items:
                        debit = item.debit or Decimal('0')
                        credit = item.credit or Decimal('0')
                        
                        total_in += debit
                        total_out += credit
                        current_bal += (debit - credit)
                        
                        statement_lines.append({
                            'date': item.entry.date,
                            'reference': item.entry.reference,
                            'description': item.description or item.entry.description,
                            'debit': debit,
                            'credit': credit,
                            'balance': current_bal
                        })
                        
                    ending_balance = current_bal
                    statement_lines.reverse()

        context.update({
            'treasuries': treasuries,
            'bank_accounts': bank_accounts,
            'ewallets': ewallets,
            'selected_obj': selected_obj,
            'selected_treasury': selected_obj,  # for backward compatibility
            'selected_account_val': val_str,
            'selected_account_type': selected_account_type,
            'date_from': date_from,
            'date_to': date_to,
            'starting_balance': starting_balance,
            'total_in': total_in,
            'total_out': total_out,
            'ending_balance': ending_balance,
            'statement_lines': statement_lines,
            'title': 'كشف حساب وحركات الخزن والبنوك والمحافظ'
        })
        return context


class LiquidityPositionReportView(CustomPermissionRequiredMixin, TemplateView):
    """
    تقرير موقف وأرصدة السيولة النقدية الشامل:
    يعرض أرصدة الخزن النقدية، الحسابات البنكية، والمحافظ الإلكترونية، وإجمالي السيولة المتاحة فوراً.
    """
    permission_required = 'core.view_accounting_reports'
    template_name = 'reports/liquidity_position.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.tenant.accounting.models import Treasury, BankAccount, EWallet
        from decimal import Decimal

        treasuries = list(_scope_treasuries(Treasury.objects.all(), self.request).select_related('branch', 'account'))
        if is_branch_restricted(self.request):
            # Bank accounts / e-wallets are company-level (no branch): hidden from branch staff.
            bank_accounts = []
            ewallets = []
        else:
            bank_accounts = list(BankAccount.objects.select_related('account').all())
            ewallets = list(EWallet.objects.select_related('account').all())

        # تجميع وحساب أرصدة كافة الخزن والحسابات دفعة واحدة في استعلام تجميعي واحد (SQL)
        from apps.tenant.services.journal_service import batch_get_account_balances
        all_accounts = [t.account for t in treasuries if t.account] + \
                       [b.account for b in bank_accounts if b.account] + \
                       [w.account for w in ewallets if w.account]
        batch_get_account_balances(account_qs=all_accounts)

        total_treasuries = sum((t.current_balance for t in treasuries), Decimal('0'))
        total_banks = sum((b.current_balance for b in bank_accounts), Decimal('0'))
        total_wallets = sum((w.current_balance for w in ewallets), Decimal('0'))
        grand_total_liquidity = total_treasuries + total_banks + total_wallets

        pos_treasuries = max(total_treasuries, Decimal('0'))
        pos_banks = max(total_banks, Decimal('0'))
        pos_wallets = max(total_wallets, Decimal('0'))
        total_positive = pos_treasuries + pos_banks + pos_wallets

        if total_positive > Decimal('0'):
            treasury_pct = round((pos_treasuries / total_positive) * 100, 1)
            bank_pct = round((pos_banks / total_positive) * 100, 1)
            wallet_pct = round((pos_wallets / total_positive) * 100, 1)
            is_deficit = False
        elif (abs(total_treasuries) + abs(total_banks) + abs(total_wallets)) > Decimal('0'):
            # In case accounts have negative balance (net deficit / overdraft share)
            total_abs = abs(total_treasuries) + abs(total_banks) + abs(total_wallets)
            treasury_pct = round((abs(total_treasuries) / total_abs) * 100, 1)
            bank_pct = round((abs(total_banks) / total_abs) * 100, 1)
            wallet_pct = round((abs(total_wallets) / total_abs) * 100, 1)
            is_deficit = True
        else:
            treasury_pct = bank_pct = wallet_pct = Decimal('0')
            is_deficit = False

        context.update({
            'title': 'تقرير موقف وأرصدة السيولة النقدية الشامل',
            'treasuries': treasuries,
            'bank_accounts': bank_accounts,
            'ewallets': ewallets,
            'total_treasuries': total_treasuries,
            'total_banks': total_banks,
            'total_wallets': total_wallets,
            'grand_total_liquidity': grand_total_liquidity,
            'treasury_pct': treasury_pct,
            'bank_pct': bank_pct,
            'wallet_pct': wallet_pct,
            'is_deficit': is_deficit,
        })
        return context


class CashVouchersReportView(CustomPermissionRequiredMixin, TemplateView):
    """
    تقرير المقبوضات والمدفوعات وسندات النقدية:
    تتبع سندات القبض والصرف، الإيرادات والمصروفات النقدية وصافي التدفق النقدي.
    """
    permission_required = 'core.view_accounting_reports'
    template_name = 'reports/liquidity_vouchers.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.tenant.accounting.models import Voucher, Treasury, BankAccount, EWallet
        from django.utils import timezone
        import datetime
        from decimal import Decimal

        date_from = _date_param(self.request, 'date_from')
        date_to = _date_param(self.request, 'date_to')
        voucher_type = self.request.GET.get('voucher_type')
        payment_method = self.request.GET.get('payment_method')
        account_filter = self.request.GET.get('account')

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

        queryset = Voucher.objects.filter(
            date__range=[date_from_obj, date_to_obj]
        ).select_related('partner', 'account', 'treasury', 'bank_account', 'ewallet').order_by('-date', '-id')
        _branch = get_branch_scope(self.request)
        if is_branch_unassigned(self.request):
            queryset = queryset.none()
        elif _branch is not None:
            # Voucher.branch may be unset on legacy rows: fall back to the treasury's branch.
            queryset = queryset.filter(
                models.Q(branch=_branch) | models.Q(branch__isnull=True, treasury__branch=_branch)
            )

        if voucher_type:
            queryset = queryset.filter(voucher_type=voucher_type)

        if payment_method:
            queryset = queryset.filter(payment_method=payment_method)

        if account_filter:
            if account_filter.startswith('treasury_'):
                queryset = queryset.filter(treasury_id=account_filter.split('_')[1])
            elif account_filter.startswith('bank_'):
                queryset = queryset.filter(bank_account_id=account_filter.split('_')[1])
            elif account_filter.startswith('wallet_'):
                queryset = queryset.filter(ewallet_id=account_filter.split('_')[1])

        from django.db.models import Sum, Q
        from django.db.models.functions import Coalesce

        v_agg = queryset.aggregate(
            total_receipts=Coalesce(Sum('amount', filter=Q(voucher_type=Voucher.RECEIPT)), Decimal('0.00')),
            total_payments=Coalesce(Sum('amount', filter=Q(voucher_type=Voucher.PAYMENT)), Decimal('0.00')),
        )
        total_receipts = v_agg['total_receipts']
        total_payments = v_agg['total_payments']
        net_flow = total_receipts - total_payments

        vouchers = list(queryset)

        treasuries = _scope_treasuries(Treasury.objects.all(), self.request)
        if is_branch_restricted(self.request):
            bank_accounts = BankAccount.objects.none()
            ewallets = EWallet.objects.none()
        else:
            bank_accounts = BankAccount.objects.all()
            ewallets = EWallet.objects.all()

        context.update({
            'title': 'تقرير المقبوضات والمدفوعات (سندات النقدية)',
            'vouchers': vouchers,
            'date_from': date_from,
            'date_to': date_to,
            'selected_voucher_type': voucher_type or '',
            'selected_payment_method': payment_method or '',
            'selected_account': account_filter or '',
            'total_receipts': total_receipts,
            'total_payments': total_payments,
            'net_flow': net_flow,
            'treasuries': treasuries,
            'bank_accounts': bank_accounts,
            'ewallets': ewallets,
        })
        return context


class InternalTransfersReportView(CustomPermissionRequiredMixin, TemplateView):
    """
    تقرير التحويلات النقدية بين الحسابات:
    تتبع حركة نقل الأموال بين الخزن والبنوك والمحافظ الإلكترونية وحالات الترحيل.
    """
    permission_required = 'core.view_accounting_reports'
    template_name = 'reports/liquidity_transfers.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.tenant.accounting.models import InternalTransfer
        from django.utils import timezone
        import datetime
        from decimal import Decimal

        date_from = _date_param(self.request, 'date_from')
        date_to = _date_param(self.request, 'date_to')
        status = self.request.GET.get('status')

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

        queryset = InternalTransfer.objects.filter(
            date__range=[date_from_obj, date_to_obj]
        ).select_related(
            'from_treasury', 'from_bank_account', 'from_ewallet',
            'to_treasury', 'to_bank_account', 'to_ewallet',
            'created_by'
        ).order_by('-date', '-id')

        _branch = get_branch_scope(self.request)
        if is_branch_unassigned(self.request):
            queryset = queryset.none()
        elif _branch is not None:
            queryset = queryset.filter(models.Q(from_treasury__branch=_branch) | models.Q(to_treasury__branch=_branch))

        if status:
            queryset = queryset.filter(status=status)

        from django.db.models import Sum, Count, Q
        from django.db.models.functions import Coalesce

        agg = queryset.aggregate(
            total_amount=Coalesce(Sum('amount'), Decimal('0.00')),
            confirmed_count=Count('id', filter=Q(status=InternalTransfer.POSTED)),
            draft_count=Count('id', filter=Q(status=InternalTransfer.DRAFT)),
        )
        total_amount = agg['total_amount']
        confirmed_count = agg['confirmed_count']
        draft_count = agg['draft_count']

        transfers = list(queryset)

        context.update({
            'title': 'تقرير التحويلات النقدية بين الحسابات',
            'transfers': transfers,
            'date_from': date_from,
            'date_to': date_to,
            'selected_status': status or '',
            'total_amount': total_amount,
            'confirmed_count': confirmed_count,
            'draft_count': draft_count,
        })
        return context


class CashFlowReportView(BranchRestrictedDenyMixin, CustomPermissionRequiredMixin, TemplateView):
    """قائمة التدفقات النقدية (الطريقة المباشرة) — accounting.cash_flow."""
    template_name = 'reports/cash_flow.html'
    permission_required = 'core.view_accounting_reports'

    def get_context_data(self, **kwargs):
        import datetime
        from apps.tenant.accounting.cash_flow import cash_flow
        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        date_from = _date_param(self.request, 'date_from') or today.replace(day=1)
        date_to = _date_param(self.request, 'date_to') or today
        if isinstance(date_from, str):
            date_from = datetime.date.fromisoformat(date_from)
        if isinstance(date_to, str):
            date_to = datetime.date.fromisoformat(date_to)
        context.update({'title': 'قائمة التدفقات النقدية', 'date_from': date_from, 'date_to': date_to,
                        **cash_flow(date_from, date_to)})
        return context
