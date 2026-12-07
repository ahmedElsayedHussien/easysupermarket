"""تقارير الأصول الثابتة والقروض."""
from apps.tenant.core.mixins import CustomPermissionRequiredMixin
from django.http import HttpResponse
from apps.tenant.core.access import filter_by_branch
from django.views.generic import TemplateView

from ._common import CsvExportMixin, _date_param


def asset_ledger_check():
    """«مطابقة سجل الأصول» (no filter): the cost of the assets still held against their asset accounts, their
    accumulated depreciation against the accumulated-depreciation accounts — asset_services.register_vs_ledger,
    per account, and the totals."""
    from decimal import Decimal
    from apps.tenant.accounting.asset_services import register_vs_ledger
    rows = register_vs_ledger()

    def total(kind, field):
        return sum((r[field] for r in rows if r['kind'] == kind), Decimal('0'))
    cost, dep = 'تكلفة الأصول', 'مجمع الإهلاك'
    return {'rows': rows, 'cost': total(cost, 'register'), 'cost_ledger': total(cost, 'ledger'),
            'cost_gap': total(cost, 'diff'), 'depreciation': total(dep, 'register'),
            'depreciation_ledger': total(dep, 'ledger'), 'depreciation_gap': total(dep, 'diff')}


class FixedAssetReportView(CsvExportMixin, CustomPermissionRequiredMixin, TemplateView):
    """
    تقرير سجل الأصول الثابتة والإهلاك:
    يعرض كافة الأصول وتكلفتها ومجمع الإهلاك وصافي القيمة الدفترية ومعدلات الاستهلاك مع إمكانية التصدير.
    """
    permission_required = 'core.view_accounting_reports'
    template_name = 'reports/fixed_assets_report.html'
    csv_filename = "fixed_assets_report.csv"

    def get_csv_headers(self):
        return [
            'كود الأصل', 'اسم الأصل', 'التصنيف', 'تاريخ الشراء',
            'تكلفة الشراء', 'مجمع الإهلاك', 'صافي القيمة الدفترية',
            'نسبة الاستهلاك %', 'القسط الشهري', 'الحالة'
        ]

    def get_csv_row(self, obj):
        return [
            obj['code'],
            obj['name'],
            obj['category_display'],
            obj['purchase_date'].strftime('%Y-%m-%d') if hasattr(obj['purchase_date'], 'strftime') else str(obj['purchase_date']),
            float(obj['purchase_cost']),
            float(obj['total_accumulated_depreciation']),
            float(obj['current_book_value']),
            f"{obj['depreciation_progress_percent']}%",
            float(obj['monthly_depreciation_amount']),
            obj['status_display'],
        ]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.tenant.accounting.models import FixedAsset
        from decimal import Decimal

        qs = FixedAsset.with_totals(FixedAsset.objects.select_related('branch', 'asset_account')).order_by('-purchase_date', '-id')
        qs = filter_by_branch(qs, self.request)

        category = self.request.GET.get('category')
        status = self.request.GET.get('status')
        date_from = _date_param(self.request, 'date_from')
        date_to = _date_param(self.request, 'date_to')
        q = self.request.GET.get('q')

        if category:
            qs = qs.filter(category=category)
        if status:
            qs = qs.filter(status=status)
        if date_from:
            qs = qs.filter(purchase_date__gte=date_from)
        if date_to:
            qs = qs.filter(purchase_date__lte=date_to)
        if q:
            from django.db.models import Q
            qs = qs.filter(Q(name__icontains=q) | Q(code__icontains=q) | Q(location__icontains=q))

        asset_rows = []
        total_cost = Decimal('0.00')
        total_acc_dep = Decimal('0.00')
        total_book_val = Decimal('0.00')
        total_monthly_dep = Decimal('0.00')

        for a in qs:
            cost = a.purchase_cost
            acc_dep = a.total_accumulated_depreciation
            book_val = a.current_book_value
            monthly_dep = a.monthly_depreciation_amount

            if a.status != FixedAsset.AssetStatus.DISPOSED:
                total_cost += cost
                total_acc_dep += acc_dep
                total_book_val += book_val
                if a.status == FixedAsset.AssetStatus.ACTIVE:
                    total_monthly_dep += monthly_dep

            asset_rows.append({
                'id': a.id,
                'code': a.code,
                'name': a.name,
                'category': a.category,
                'category_display': a.get_category_display(),
                'location': a.location,
                'purchase_date': a.purchase_date,
                'purchase_cost': cost,
                'total_accumulated_depreciation': acc_dep,
                'current_book_value': book_val,
                'depreciation_progress_percent': a.depreciation_progress_percent,
                'monthly_depreciation_amount': monthly_dep,
                'useful_life_years': a.useful_life_years,
                'depreciation_rate': a.depreciation_rate,
                'status': a.status,
                'status_display': a.get_status_display(),
            })

        from apps.tenant.core.access import is_branch_restricted
        if not is_branch_restricted(self.request):
            context['ledger_check'] = asset_ledger_check()     # the whole register, never the filtered rows

        context.update({
            'title': 'سجل الأصول الثابتة والإهلاك',
            'assets': asset_rows,
            'categories': FixedAsset.AssetCategory.choices,
            'statuses': FixedAsset.AssetStatus.choices,
            'selected_category': category or '',
            'selected_status': status or '',
            'date_from': date_from or '',
            'date_to': date_to or '',
            'search_query': q or '',
            'total_cost': total_cost,
            'total_accumulated_depreciation': total_acc_dep,
            'total_book_value': total_book_val,
            'total_monthly_depreciation': total_monthly_dep,
            'total_count': len(asset_rows),
            'report_data': asset_rows,
        })

        return context

    def get(self, request, *args, **kwargs):
        # CSV export must be handled here, not in get_context_data(): returning
        # an HttpResponse from get_context_data() crashes the template render.
        if request.GET.get('export') == 'csv':
            context = self.get_context_data(**kwargs)
            return self.export_csv(context.get('report_data') or [])
        return super().get(request, *args, **kwargs)

    def export_csv(self, rows):
        import csv
        response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
        response['Content-Disposition'] = f'attachment; filename="{self.csv_filename}"'
        response.write('\ufeff')
        writer = csv.writer(response)
        writer.writerow(self.get_csv_headers())
        for row in rows:
            writer.writerow(self.get_csv_row(row))
        return response


class LoanReportView(CsvExportMixin, CustomPermissionRequiredMixin, TemplateView):
    """
    تقرير القروض والتسهيلات البنكية وجداول الأقساط:
    يعرض كافة القروض والالتزامات القائمة، المسدد، الفوائد، الأقساط المتأخرة،
    مع إمكانية الفلترة وتصدير التقرير لـ Excel أو CSV.
    """
    permission_required = 'core.view_accounting_reports'
    template_name = 'reports/loans_report.html'
    csv_filename = "loans_and_financing_report.xlsx"

    def get_csv_headers(self):
        return [
            'كود القرض', 'اسم القرض', 'نوع التمويل', 'الجهة الممولة',
            'تاريخ البدء', 'أصل القرض', 'إجمالي الفوائد', 'إجمالي الالتزام',
            'المسدد (أصل)', 'المسدد (فوائد)', 'إجمالي المسدد',
            'المتبقي من أصل القرض', 'المتبقي الإجمالي', 'نسبة السداد %',
            'الأقساط المتأخرة', 'الحالة'
        ]

    def get_csv_row(self, obj):
        return [
            obj['code'],
            obj['name'],
            obj['loan_type_display'],
            obj['lender_name'],
            obj['start_date'].strftime('%Y-%m-%d') if hasattr(obj['start_date'], 'strftime') else str(obj['start_date']),
            float(obj['principal_amount']),
            float(obj['total_interest_amount']),
            float(obj['total_amount']),
            float(obj['paid_principal']),
            float(obj['paid_interest']),
            float(obj['total_paid']),
            float(obj['remaining_principal']),
            float(obj['remaining_total']),
            f"{obj['repayment_progress_percent']}%",
            int(obj['overdue_count']),
            obj['status_display'],
        ]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.tenant.accounting.models import Loan
        from decimal import Decimal

        qs = Loan.with_totals(Loan.objects.select_related('loan_account', 'interest_expense_account')).order_by('-start_date', '-id')
        qs = filter_by_branch(qs, self.request)

        loan_type = self.request.GET.get('loan_type')
        status = self.request.GET.get('status')
        date_from = _date_param(self.request, 'date_from')
        date_to = _date_param(self.request, 'date_to')
        q = self.request.GET.get('q')

        if loan_type:
            qs = qs.filter(loan_type=loan_type)
        if status:
            qs = qs.filter(status=status)
        if date_from:
            qs = qs.filter(start_date__gte=date_from)
        if date_to:
            qs = qs.filter(start_date__lte=date_to)
        if q:
            from django.db.models import Q
            qs = qs.filter(Q(name__icontains=q) | Q(code__icontains=q) | Q(lender_name__icontains=q) | Q(contract_number__icontains=q))

        loan_rows = []
        total_principal = Decimal('0.00')
        total_interest = Decimal('0.00')
        total_amount = Decimal('0.00')
        total_paid_principal = Decimal('0.00')
        total_paid_interest = Decimal('0.00')
        total_paid = Decimal('0.00')
        total_remaining_principal = Decimal('0.00')
        total_remaining_total = Decimal('0.00')
        total_overdue_count = 0

        for loan in qs:
            p = loan.principal_amount
            i = loan.total_interest_amount
            tot = loan.total_amount
            paid_p = loan.paid_principal
            paid_i = loan.paid_interest
            tot_paid = loan.total_paid
            rem_p = loan.remaining_principal
            rem_tot = loan.remaining_total
            overdue = loan.overdue_count

            total_principal += p
            total_interest += i
            total_amount += tot
            total_paid_principal += paid_p
            total_paid_interest += paid_i
            total_paid += tot_paid
            total_remaining_principal += rem_p
            total_remaining_total += rem_tot
            total_overdue_count += overdue

            loan_rows.append({
                'id': loan.id,
                'code': loan.code,
                'name': loan.name,
                'loan_type': loan.loan_type,
                'loan_type_display': loan.get_loan_type_display(),
                'lender_name': loan.lender_name,
                'contract_number': loan.contract_number or '',
                'start_date': loan.start_date,
                'installments_count': loan.installments_count,
                'interest_rate': loan.interest_rate,
                'principal_amount': p,
                'total_interest_amount': i,
                'total_amount': tot,
                'paid_principal': paid_p,
                'paid_interest': paid_i,
                'total_paid': tot_paid,
                'remaining_principal': rem_p,
                'remaining_total': rem_tot,
                'repayment_progress_percent': loan.repayment_progress_percent,
                'overdue_count': overdue,
                'status': loan.status,
                'status_display': loan.get_status_display(),
            })

        context.update({
            'title': 'تقرير القروض والتسهيلات البنكية',
            'report_data': loan_rows,
            'loans': loan_rows,
            'loan_types': Loan.LoanType.choices,
            'statuses': Loan.LoanStatus.choices,
            'selected_loan_type': loan_type or '',
            'selected_status': status or '',
            'date_from': date_from or '',
            'date_to': date_to or '',
            'search_query': q or '',
            'total_principal': total_principal,
            'total_interest': total_interest,
            'total_amount': total_amount,
            'total_paid_principal': total_paid_principal,
            'total_paid_interest': total_paid_interest,
            'total_paid': total_paid,
            'total_remaining_principal': total_remaining_principal,
            'total_remaining_total': total_remaining_total,
            'total_overdue_count': total_overdue_count,
            'total_count': len(loan_rows),
        })

        return context

    def get(self, request, *args, **kwargs):
        # CSV export must be handled here, not in get_context_data(): returning
        # an HttpResponse from get_context_data() crashes the template render.
        if request.GET.get('export') == 'csv':
            context = self.get_context_data(**kwargs)
            return self.export_csv(context.get('report_data') or [])
        return super().get(request, *args, **kwargs)

    def export_csv(self, rows):
        import csv
        response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
        response['Content-Disposition'] = 'attachment; filename="loans_report.csv"'
        response.write('\ufeff')
        writer = csv.writer(response)
        writer.writerow(self.get_csv_headers())
        for row in rows:
            writer.writerow(self.get_csv_row(row))
        return response
