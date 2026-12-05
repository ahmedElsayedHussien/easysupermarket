"""ميزان المراجعة والأستاذ العام."""
from decimal import Decimal
from apps.tenant.core.mixins import CustomPermissionRequiredMixin
from django.utils import timezone
from django.views.generic import TemplateView

from ._common import BranchRestrictedDenyMixin, CsvExportMixin, _date_param


class TrialBalanceReportView(BranchRestrictedDenyMixin, CsvExportMixin, CustomPermissionRequiredMixin, TemplateView):
    permission_required = 'core.view_accounting_reports'
    template_name = 'reports/trial_balance.html'
    csv_filename = "trial_balance_report.csv"

    def get_csv_headers(self):
        return ['كود الحساب', 'اسم الحساب', 'النوع', 'افتتاحي مدين', 'افتتاحي دائن',
                'حركة مدين', 'حركة دائن', 'رصيد مدين', 'رصيد دائن']

    def get_csv_row(self, obj):
        return [obj['code'], obj['name'], obj['type'], obj['opening_debit'], obj['opening_credit'],
                obj['debit'], obj['credit'], obj['net_debit'], obj['net_credit']]

    def get_context_data(self, **kwargs):
        """
        ميزان مجاميع وأرصدة: رصيد أول المدة (قبل «من») + حركة الفترة = الرصيد في آخر يوم «إلى».
        كل ده في استعلام تجميعي واحد (Sum بـ filter)، والقيود المرحّلة بس.
        """
        context = super().get_context_data(**kwargs)
        start_date = _date_param(self.request, 'start_date')
        end_date = _date_param(self.request, 'end_date')

        from apps.tenant.accounting.models import Account, JournalItem
        from django.db.models import Q, Sum

        items = JournalItem.objects.filter(entry__status='POSTED')
        if end_date:
            items = items.filter(entry__date__lte=end_date)
        if start_date:
            before, inside = Q(entry__date__lt=start_date), Q(entry__date__gte=start_date)
        else:
            before, inside = Q(pk__in=[]), Q()

        rows = items.values('account__id', 'account__code', 'account__name', 'account__account_type').annotate(
            op_d=Sum('debit', filter=before), op_c=Sum('credit', filter=before),
            per_d=Sum('debit', filter=inside), per_c=Sum('credit', filter=inside),
        ).order_by('account__code')

        zero = Decimal('0')
        types = dict(Account.ACCOUNT_TYPES)
        accounts_list = []
        for r in rows:
            op = (r['op_d'] or zero) - (r['op_c'] or zero)
            td, tc = r['per_d'] or zero, r['per_c'] or zero
            close = op + td - tc
            if not (op or td or tc or close):
                continue
            accounts_list.append({
                'code': r['account__code'], 'name': r['account__name'],
                'type': types.get(r['account__account_type'], r['account__account_type']),
                'opening_debit': op if op > 0 else zero, 'opening_credit': -op if op < 0 else zero,
                'debit': td, 'credit': tc,
                'net_debit': close if close > 0 else zero, 'net_credit': -close if close < 0 else zero,
            })

        def total(key):
            return sum((acc[key] for acc in accounts_list), zero)
        context.update({
            'accounts': accounts_list, 'object_list': accounts_list,
            'total_opening_debit': total('opening_debit'), 'total_opening_credit': total('opening_credit'),
            'total_debit': total('debit'), 'total_credit': total('credit'),
            'total_net_debit': total('net_debit'), 'total_net_credit': total('net_credit'),
            'start_date': start_date, 'end_date': end_date, 'title': 'ميزان المراجعة',
        })
        context['is_balanced'] = (context['total_debit'] == context['total_credit']
                                  and context['total_net_debit'] == context['total_net_credit'])
        return context


def _ledger_quick_ranges():
    """[(label, start, end)] shortcuts for the date filter."""
    import datetime as _dt
    today = timezone.localdate()
    month_start = today.replace(day=1)
    prev_end = month_start - _dt.timedelta(days=1)
    q_start = today.replace(month=((today.month - 1) // 3) * 3 + 1, day=1)
    return [
        ('اليوم', today, today),
        ('هذا الشهر', month_start, today),
        ('الشهر الماضي', prev_end.replace(day=1), prev_end),
        ('هذا الربع', q_start, today),
        ('هذه السنة', today.replace(month=1, day=1), today),
        ('السنة الماضية', today.replace(year=today.year - 1, month=1, day=1), today.replace(year=today.year - 1, month=12, day=31)),
    ]


class GeneralLedgerReportView(BranchRestrictedDenyMixin, CsvExportMixin, CustomPermissionRequiredMixin, TemplateView):
    permission_required = 'core.view_accounting_reports'
    template_name = 'reports/general_ledger.html'
    csv_filename = "general_ledger_report.csv"
    context_object_name = 'transactions'

    def get_csv_headers(self):
        return ['التاريخ', 'رقم القيد', 'البيان', 'مدين', 'دائن', 'الرصيد التراكمي']

    def get_csv_row(self, obj):
        return [
            obj['date'].strftime('%Y-%m-%d') if hasattr(obj['date'], 'strftime') else obj['date'],
            obj['reference'],
            obj['description'],
            obj['debit'],
            obj['credit'],
            obj['balance']
        ]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.tenant.accounting.models import Account, JournalItem
        from django.db.models import Sum

        account_id = self.request.GET.get('account_id')
        start_date = _date_param(self.request, 'start_date')
        end_date = _date_param(self.request, 'end_date')

        context['accounts_list'] = Account.objects.filter(is_active=True).order_by('code')
        context['start_date'] = start_date
        context['end_date'] = end_date
        context['account_id'] = account_id
        context['quick_ranges'] = _ledger_quick_ranges()
        context['printed_at'] = timezone.localtime()

        if account_id and account_id.isdigit():
            try:
                account = Account.objects.get(id=account_id)
                context['selected_account'] = account
                
                opening_balance = Decimal('0')
                items = JournalItem.objects.filter(account=account, entry__status='POSTED')
                
                if start_date:
                    opening_items = items.filter(entry__date__lt=start_date)
                    sums = opening_items.aggregate(d=Sum('debit'), c=Sum('credit'))   # one query
                    od = sums['d'] or Decimal('0')
                    oc = sums['c'] or Decimal('0')
                    
                    if account.normal_balance == 'DEBIT':
                        opening_balance = od - oc
                    else:
                        opening_balance = oc - od
                        
                context['opening_balance'] = opening_balance
                
                period_items = items
                if start_date:
                    period_items = period_items.filter(entry__date__gte=start_date)
                if end_date:
                    period_items = period_items.filter(entry__date__lte=end_date)
                    
                period_items = period_items.select_related('entry').order_by('entry__date', 'entry__created_at', 'entry_id', 'id')
                
                transactions = []
                running_balance = opening_balance
                total_debit = Decimal('0')
                total_credit = Decimal('0')
                
                for item in period_items:
                    debit = item.debit
                    credit = item.credit
                    
                    if account.normal_balance == 'DEBIT':
                        running_balance += debit
                        running_balance -= credit
                    else:
                        running_balance += credit
                        running_balance -= debit
                        
                    transactions.append({
                        'date': item.entry.date,
                        'reference': item.entry.reference,
                        'description': item.description or item.entry.description,
                        'debit': debit,
                        'credit': credit,
                        'balance': running_balance
                    })
                    
                    total_debit += debit
                    total_credit += credit
                    
                # Ledger convention: chronological (oldest first), matching the running balance.
                context['transactions'] = transactions
                context['total_debit'] = total_debit
                context['total_credit'] = total_credit
                context['final_balance'] = running_balance
                context['title'] = f'دفتر الأستاذ - {account.name}'
                context['object_list'] = transactions
                
            except Account.DoesNotExist:
                pass

        return context
