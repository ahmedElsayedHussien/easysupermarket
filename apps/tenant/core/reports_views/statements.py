"""القوايم المالية: قايمة الدخل وميزان المراجعة والميزانية — one screen each, all three from
accounting.statements (posted journal entries only). The accounting menu's links redirect here."""
import datetime

from django.utils import timezone
from django.views.generic import TemplateView

from apps.tenant.core.mixins import CustomPermissionRequiredMixin

from ._common import BranchRestrictedDenyMixin, CsvExportMixin, _date_param

STATEMENT_PERMISSIONS = ('core.view_accounting_reports', 'accounting.view_account')


class StatementPermissionMixin(CustomPermissionRequiredMixin):
    """Either the financial reports permission or the chart of accounts one (the accounting menu's)."""
    permission_required = (STATEMENT_PERMISSIONS[0],)

    def has_permission(self):
        user = self.request.user
        if not user.is_authenticated:
            return False
        return super().has_permission() or any(user.has_perm(p) for p in STATEMENT_PERMISSIONS)


def _date(request, name, default):
    value = _date_param(request, name)
    return datetime.date.fromisoformat(value) if value else default


def _period(request, from_name, to_name):
    """The period of the request, by default from the start of the year to today."""
    today = timezone.localdate()
    return _date(request, from_name, today.replace(month=1, day=1)), _date(request, to_name, today)


class IncomeStatementReportView(BranchRestrictedDenyMixin, StatementPermissionMixin, TemplateView):
    template_name = 'reports/income_statement.html'

    def get_context_data(self, **kwargs):
        from apps.tenant.accounting.statements import income_statement
        context = super().get_context_data(**kwargs)
        date_from, date_to = _period(self.request, 'date_from', 'date_to')
        context.update(income_statement(date_from, date_to))
        context.update(title='قائمة الدخل', ledger_from=date_from, ledger_to=date_to)
        return context


class BalanceSheetReportView(BranchRestrictedDenyMixin, StatementPermissionMixin, TemplateView):
    template_name = 'reports/balance_sheet.html'

    def get_context_data(self, **kwargs):
        from apps.tenant.accounting.statements import balance_sheet
        context = super().get_context_data(**kwargs)
        as_of = _date(self.request, 'as_of', timezone.localdate())
        context.update(balance_sheet(as_of))
        context.update(title='الميزانية العمومية', ledger_from=None, ledger_to=as_of)
        return context


class TrialBalanceReportView(BranchRestrictedDenyMixin, CsvExportMixin, StatementPermissionMixin, TemplateView):
    template_name = 'reports/trial_balance.html'
    csv_filename = "trial_balance_report.csv"

    def get_csv_headers(self):
        return ['كود الحساب', 'اسم الحساب', 'النوع', 'افتتاحي مدين', 'افتتاحي دائن',
                'حركة مدين', 'حركة دائن', 'رصيد مدين', 'رصيد دائن']

    def get_csv_row(self, obj):
        return [obj['code'], obj['name'], obj['type'], obj['opening_debit'], obj['opening_credit'],
                obj['debit'], obj['credit'], obj['net_debit'], obj['net_credit']]

    def get_context_data(self, **kwargs):
        from apps.tenant.accounting.statements import trial_balance
        context = super().get_context_data(**kwargs)
        start, end = _period(self.request, 'start_date', 'end_date')
        tb = trial_balance(start, end)
        context.update(tb)
        context.update(object_list=tb['accounts'], start_date=start.isoformat(), end_date=end.isoformat(),
                       title='ميزان المراجعة')
        return context
