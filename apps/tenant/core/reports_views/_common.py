"""What several report modules share: the date parameter, the branch guard, the CSV / Excel export."""
from django.shortcuts import redirect
from django.contrib import messages
from apps.tenant.core.access import is_branch_restricted


# the base-unit quantity lives in the advanced reports engine (one definition for both)
from apps.tenant.advanced_reports.engine.expressions import base_qty  # noqa: E402,F401


def base_price(prefix=''):
    """An invoice line's unit price per ONE base unit: unit_price ÷ the line's factor (same rule as base_qty), so
    a carton bought at 120 (12 pieces) compares with a piece bought at 11 as 10 against 11."""
    from decimal import Decimal
    from django.db.models import DecimalField, ExpressionWrapper, F, Value
    from django.db.models.functions import Coalesce, NullIf
    factor = NullIf(Coalesce(F(f'{prefix}conversion_factor'), F(f'{prefix}uom__conversion_factor'),
                             Value(Decimal('1'))), Value(Decimal('0')))
    return ExpressionWrapper(F(f'{prefix}unit_price') / factor, output_field=DecimalField(max_digits=24, decimal_places=8))


def base_unit_name(field='product__unit'):
    """The product's base unit name (its UNIT_CHOICES label) as a query expression."""
    from django.db.models import Case, CharField, F, Value, When
    from apps.tenant.inventory.models import Product
    return Case(*[When(**{field: code}, then=Value(label)) for code, label in Product.UNIT_CHOICES],
                default=F(field), output_field=CharField())


# Hard cap on the number of rows written to an Excel export.
EXPORT_MAX_ROWS = 50000


def _date_param(request, name):
    """Return the GET date param if it is a valid YYYY-MM-DD date, else None
    (invalid input must never reach a queryset filter and raise a 500)."""
    import datetime as _dt
    value = (request.GET.get(name) or '').strip()
    if not value:
        return None
    try:
        _dt.datetime.strptime(value, '%Y-%m-%d')
    except ValueError:
        return None
    return value


class BranchRestrictedDenyMixin:
    """
    For reports built purely on company-wide data (journal entries, partner
    balances) that cannot be scoped to a branch: deny access to non-admin
    employees who are pinned to a branch instead of leaking company figures.
    """
    branch_restricted_message = 'عفواً، هذا التقرير يعرض بيانات على مستوى الشركة بالكامل ولا يتاح لموظفي الفروع.'

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and is_branch_restricted(request):
            messages.error(request, self.branch_restricted_message)
            return redirect('core:reports_index')
        return super().dispatch(request, *args, **kwargs)


class CsvExportMixin:
    """
    Mixin to allow exporting any report View directly to a real Microsoft Excel (.xlsx) file.
    The view defines `csv_filename`, `get_csv_headers()`, and `get_csv_row(obj)`.
    """
    csv_filename = "report_export.xlsx"
    
    def get_csv_headers(self):
        return []
        
    def get_csv_row(self, obj):
        return []

    def get(self, request, *args, **kwargs):
        if request.GET.get('export') == 'excel':
            # Disable pagination for complete export
            self.paginate_by = None
            
            response = super().get(request, *args, **kwargs)
            context = getattr(response, 'context_data', {}) or {}
            obj_name = getattr(self, 'context_object_name', None)
            object_list = (context.get(obj_name) if obj_name else None) or context.get('object_list') or context.get('transactions') or context.get('report_data') or []
            # Cap the number of exported rows to protect the server.
            try:
                object_list = object_list[:EXPORT_MAX_ROWS]
            except TypeError:
                object_list = list(object_list)[:EXPORT_MAX_ROWS]
            
            from apps.tenant.core.excel import build_workbook, excel_response
            headers = self.get_csv_headers() or []
            date_from, date_to = context.get('date_from'), context.get('date_to')
            period = f'من {date_from} إلى {date_to}' if date_from and date_to else ''
            wb = build_workbook(context.get('title') or 'تقرير', [(h, None, 'auto') for h in headers],
                                [list(self.get_csv_row(obj)) for obj in object_list], period=period,
                                sheet_name='تقرير', request=request)
            filename = self.csv_filename
            if filename.endswith('.csv'):
                filename = filename[:-4] + '.xlsx'
            elif not filename.endswith('.xlsx'):
                filename += '.xlsx'
            return excel_response(wb, filename)
            
        return super().get(request, *args, **kwargs)
