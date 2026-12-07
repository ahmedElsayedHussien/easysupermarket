"""What several report modules share: the date parameter, the branch guard, the CSV / Excel export."""
from django.shortcuts import redirect
import io
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from django.http import HttpResponse
from django.contrib import messages
from apps.tenant.core.access import is_branch_restricted


def base_qty(prefix=''):
    """An invoice line's quantity in the product's BASE unit: quantity × the factor saved on the line, else its
    unit's (an old line), else 1 — the same rule as returns and cancellations (InvoiceLine.factor). ``prefix``
    reaches the line through a relation (e.g. 'lines__')."""
    from decimal import Decimal
    from django.db.models import DecimalField, F, Value
    from django.db.models.functions import Coalesce
    qty = DecimalField(max_digits=24, decimal_places=8)
    return F(f'{prefix}quantity') * Coalesce(F(f'{prefix}conversion_factor'), F(f'{prefix}uom__conversion_factor'),
                                             Value(Decimal('1')), output_field=qty)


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
            
            # Create Workbook using openpyxl
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "تقرير"
            
            # Set Right-To-Left view for Arabic text in Excel
            ws.views.sheetView[0].rightToLeft = True
            
            # Formatting styles
            header_font = Font(name='Calibri', size=12, bold=True, color='FFFFFF')
            header_fill = PatternFill(start_color='1F4E79', end_color='1F4E79', fill_type='solid')
            data_font = Font(name='Calibri', size=11)
            alignment_right = Alignment(horizontal='right', vertical='center')
            alignment_center = Alignment(horizontal='center', vertical='center')
            thin_border = Border(
                left=Side(style='thin', color='D9D9D9'),
                right=Side(style='thin', color='D9D9D9'),
                top=Side(style='thin', color='D9D9D9'),
                bottom=Side(style='thin', color='D9D9D9')
            )
            
            # Write Header Row
            headers = self.get_csv_headers()
            if headers:
                ws.append(headers)
                for col_num, header in enumerate(headers, 1):
                    cell = ws.cell(row=1, column=col_num)
                    cell.font = header_font
                    cell.fill = header_fill
                    cell.alignment = alignment_center
                    cell.border = thin_border
            
            # Write Data Rows
            for row_idx, obj in enumerate(object_list, start=2):
                row_data = self.get_csv_row(obj)
                ws.append(row_data)
                for col_num, val in enumerate(row_data, 1):
                    cell = ws.cell(row=row_idx, column=col_num)
                    cell.font = data_font
                    cell.alignment = alignment_right
                    cell.border = thin_border
            
            # Auto-fit Column Widths
            for col in ws.columns:
                max_len = 0
                col_letter = get_column_letter(col[0].column)
                for cell in col:
                    val_str = str(cell.value or '')
                    if len(val_str) > max_len:
                        max_len = len(val_str)
                ws.column_dimensions[col_letter].width = max(max_len + 5, 14)
                
            # Build filename with .xlsx extension
            filename = self.csv_filename
            if filename.endswith('.csv'):
                filename = filename[:-4] + '.xlsx'
            elif not filename.endswith('.xlsx'):
                filename += '.xlsx'
                
            # Save Workbook to memory stream
            output = io.BytesIO()
            wb.save(output)
            output.seek(0)
            
            excel_resp = HttpResponse(
                output.getvalue(),
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
            excel_resp['Content-Disposition'] = f'attachment; filename="{filename}"'
            return excel_resp
            
        return super().get(request, *args, **kwargs)
