"""تصدير تفاصيل الوردية إلى Excel."""
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from apps.tenant.core.access import filter_by_branch
from apps.tenant.core.usernames import display_username
from apps.tenant.core.money import money
from django.contrib.auth.decorators import login_required
from apps.tenant.core.decorators import custom_permission_required

from .shifts import get_pos_session_details


@login_required
@custom_permission_required('core.view_sales_reports', redirect_url='core:report_shifts')
def export_shift_detail_excel(request, pk):
    """Exports a comprehensive Excel report (.xlsx) for a POS Session / Shift."""
    from decimal import Decimal
    from django.http import HttpResponse
    from django.shortcuts import get_object_or_404
    from apps.tenant.invoicing.models import POSSession

    session = get_object_or_404(filter_by_branch(POSSession.objects.all(), request), pk=pk)
    dt = get_pos_session_details(session)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"وردية #{session.id}"
    ws.views.sheetView[0].rightToLeft = True

    # Formatting styles
    title_font = Font(name='Calibri', size=15, bold=True, color='1F4E79')
    header_font = Font(name='Calibri', size=11, bold=True, color='FFFFFF')
    header_fill = PatternFill(start_color='1F4E79', end_color='1F4E79', fill_type='solid')
    section_fill = PatternFill(start_color='D9E1F2', end_color='D9E1F2', fill_type='solid')
    section_font = Font(name='Calibri', size=12, bold=True, color='1F4E79')
    total_fill = PatternFill(start_color='F2F2F2', end_color='F2F2F2', fill_type='solid')
    data_font = Font(name='Calibri', size=11)
    bold_font = Font(name='Calibri', size=11, bold=True)
    align_center = Alignment(horizontal='center', vertical='center')
    align_right = Alignment(horizontal='right', vertical='center')
    thin_border = Border(
        left=Side(style='thin', color='D9D9D9'),
        right=Side(style='thin', color='D9D9D9'),
        top=Side(style='thin', color='D9D9D9'),
        bottom=Side(style='thin', color='D9D9D9')
    )

    def to_dec(val):
        if val is None:
            return Decimal('0.00')
        return money(Decimal(str(val)))

    # 1. Main Title
    ws.merge_cells('A1:F1')
    cell_title = ws['A1']
    from apps.tenant.core.company import company_profile
    _org = company_profile(request)['name']
    cell_title.value = f"تقرير تسوية وتقفيل الوردية رقم #{session.id}" + (f" - {_org}" if _org else "")
    cell_title.font = title_font
    cell_title.alignment = align_center

    # 2. Metadata Section
    metadata = [
        ["الكاشير المسؤول", session.user.get_full_name() or display_username(session.user), "الخزينة المعتمدة", session.treasury.name if session.treasury else '-'],
        ["الفرع", session.branch.name if session.branch else '-', "حالة الوردية", session.get_status_display()],
        ["تاريخ ووقت الفتح", session.start_time.strftime('%Y-%m-%d %H:%M') if session.start_time else '-', "تاريخ ووقت الإغلاق", session.end_time.strftime('%Y-%m-%d %H:%M') if session.end_time else 'مفتوحة حالياً'],
    ]
    if session.notes:
        metadata.append(["ملاحظات الإغلاق", session.notes, "", ""])

    for row in metadata:
        ws.append(row)
        for col_idx in range(1, len(row) + 1):
            cell = ws.cell(row=ws.max_row, column=col_idx)
            cell.font = bold_font if col_idx % 2 != 0 else data_font
            cell.border = thin_border
            cell.alignment = align_right

    ws.append([])

    # 3. Cash Reconciliation Table
    ws.append(["💵 مطابقة وحركة النقدية بالدرج (Cash Drawer Settlement)", "", "", "", "", ""])
    ws.merge_cells(f'A{ws.max_row}:F{ws.max_row}')
    sec_cell = ws.cell(row=ws.max_row, column=1)
    sec_cell.font = section_font
    sec_cell.fill = section_fill

    recon_headers = ["بيان الحركة النقدية", "المبلغ (ج.م)", "طبيعة الحركة"]
    ws.append(recon_headers)
    for c_idx in [1, 2, 3]:
        cell = ws.cell(row=ws.max_row, column=c_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = align_center

    recon_rows = [
        ["الرصيد الافتتاحي (العهدة المستلمة)", to_dec(session.opening_balance), "رصيد بدء الوردية"],
        ["(+) المقبوضات النقدية من المبيعات", to_dec(dt['total_cash_sales']), "مقبوض كاش من نقاط البيع"],
    ]
    if to_dec(dt['total_cash_rentals']) > 0:
        recon_rows.append(["(+) المقبوضات النقدية من إيجار المعدات", to_dec(dt['total_cash_rentals']), "عقود إيجار مسددة نقداً"])
    if to_dec(dt.get('total_rental_settlements') or 0) != 0:
        recon_rows.append(["(±) تسويات إرجاع المعدات النقدية", to_dec(dt['total_rental_settlements']), "مرتجع إيجار − غرامة نقداً"])
    if to_dec(dt.get('total_cash_maintenance') or 0) > 0:
        recon_rows.append(["(+) تحصيلات الصيانة النقدية", to_dec(dt['total_cash_maintenance']), "تذاكر صيانة مسلّمة نقداً"])
    if to_dec(dt['total_cash_receipts']) > 0:
        recon_rows.append(["(+) سندات القبض النقدية المقبوضة بالوردية", to_dec(dt['total_cash_receipts']), "مقبوضات سندات كاش"])
    recon_rows.append(["(-) المرتجعات النقدية المسددة من الدرج", -to_dec(dt['total_cash_refunds']), "مرتجعات مبيعات كاش"])
    if to_dec(dt['total_cash_payments']) > 0:
        recon_rows.append(["(-) سندات الصرف النقدية والمصروفات", -to_dec(dt['total_cash_payments']), "مصروفات مسددة نقداً"])
    if to_dec(dt['total_eservice_cash']) != 0:
        recon_rows.append(["(±) خدمات الدفع الإلكتروني (صافي نقدي)", to_dec(dt['total_eservice_cash']), "سحب / إيداع / شحن ماكينات"])
    if to_dec(dt.get('total_transfers_net', 0)) != 0:
        recon_rows.append(["(±) تحويلات أموال من/إلى الدرج", to_dec(dt['total_transfers_net']), "توريد / تغذية الدرج خلال الوردية"])
    recon_rows.extend([
        ["(=) النقدية المتوقعة بالدرج (دفترياً)", to_dec(dt['expected_balance']), "الرصيد الدفتري المفترض"],
        ["(📥) النقدية الفعلية المسلمة عند الإغلاق", to_dec(dt['actual_balance']), "الجرد الفعلي للكاش"],
        ["(⚖️) الفارق النهائي (العجز / الزيادة)", to_dec(dt['difference']), "مطابق" if to_dec(dt['difference']) == 0 else ("زيادة" if to_dec(dt['difference']) > 0 else "عجز")],
    ])

    for r in recon_rows:
        ws.append(r)
        cell_label = ws.cell(row=ws.max_row, column=1)
        cell_val = ws.cell(row=ws.max_row, column=2)
        cell_desc = ws.cell(row=ws.max_row, column=3)
        cell_label.font = bold_font
        cell_label.border = thin_border
        cell_val.font = bold_font
        cell_val.border = thin_border
        cell_val.alignment = align_right
        cell_val.number_format = '#,##0.00'
        cell_desc.font = data_font
        cell_desc.border = thin_border
        cell_desc.alignment = align_center

        if "العجز / الزيادة" in r[0]:
            diff_val = to_dec(dt['difference'])
            if diff_val < 0:
                cell_val.font = Font(name='Calibri', size=11, bold=True, color='9C0006')
                cell_val.fill = PatternFill(start_color='FFC7CE', end_color='FFC7CE', fill_type='solid')
            elif diff_val > 0:
                cell_val.font = Font(name='Calibri', size=11, bold=True, color='006100')
                cell_val.fill = PatternFill(start_color='C6EFCE', end_color='C6EFCE', fill_type='solid')

    ws.append([])

    # 4. Payment Types Breakdown & Sales Summary
    ws.append(["💳 ملخص مبيعات الوردية وتوزيع طرق التحصيل", "", "", "", "", ""])
    ws.merge_cells(f'A{ws.max_row}:F{ws.max_row}')
    sec_cell = ws.cell(row=ws.max_row, column=1)
    sec_cell.font = section_font
    sec_cell.fill = section_fill

    pay_headers = ["طريقة التحصيل / البيان", "المبلغ (ج.م)", "ملاحظات وتفاصيل"]
    ws.append(pay_headers)
    for c_idx in [1, 2, 3]:
        cell = ws.cell(row=ws.max_row, column=c_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = align_center

    pay_rows = [
        ["صافي إجمالي المبيعات (Net Sales)", to_dec(dt['net_sales_amount']), f"إجمالي البيع: {to_dec(dt['total_gross_sales'])} | المرتجع: {to_dec(dt['total_returns_amount'])}"],
        ["- مبيعات نقدية (كاش بالدرج)", to_dec(dt['total_cash_sales']), "مقبوضات كاش"],
        ["- مبيعات بطاقات (فيزا / شبكة)", to_dec(dt['total_card_sales']), "نقاط البيع الإلكترونية POS"],
        ["- مبيعات محافظ إلكترونية", to_dec(dt['total_ewallet_sales']), "محافظ الهاتف الذكي"],
        ["- مبيعات تحويلات بنكية", to_dec(dt['total_bank_sales']), "حسابات البنوك"],
        ["- مبيعات آجلة (ذمم عملاء)", to_dec(dt['total_credit_sales']), "حسابات العملاء الآجلة"],
        ["عدد الفواتير الصادرة", len(dt['posted_invoices']), f"بيع: {dt['sales_count']} | مرتجع: {dt['returns_count']}"],
    ]
    for r in pay_rows:
        ws.append(r)
        c1 = ws.cell(row=ws.max_row, column=1)
        c2 = ws.cell(row=ws.max_row, column=2)
        c3 = ws.cell(row=ws.max_row, column=3)
        c1.font = bold_font
        c1.border = thin_border
        c2.font = bold_font
        c2.border = thin_border
        c2.alignment = align_right
        if isinstance(r[1], Decimal):
            c2.number_format = '#,##0.00'
        else:
            c2.alignment = align_center
        c3.font = data_font
        c3.border = thin_border
        c3.alignment = align_center

    ws.append([])

    # 5. Invoices Table
    ws.append([f"📄 فواتير الوردية ({len(dt['posted_invoices'])} فاتورة)", "", "", "", "", ""])
    ws.merge_cells(f'A{ws.max_row}:F{ws.max_row}')
    sec_cell = ws.cell(row=ws.max_row, column=1)
    sec_cell.font = section_font
    sec_cell.fill = section_fill

    inv_headers = ["رقم الفاتورة", "الوقت", "النوع", "العميل", "طريقة الدفع", "المبلغ الإجمالي"]
    ws.append(inv_headers)
    for c_idx in range(1, 7):
        cell = ws.cell(row=ws.max_row, column=c_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = align_center

    for inv in dt['posted_invoices']:
        mult = Decimal('1') if inv.invoice_type == 'SALE' else Decimal('-1')
        inv_amt = to_dec(inv.total_amount) * mult
        ws.append([
            inv.invoice_number,
            inv.created_at.strftime('%H:%M:%S') if inv.created_at else '',
            inv.get_invoice_type_display(),
            inv.partner.name if inv.partner else 'عميل نقدي',
            inv.get_payment_type_display(),
            inv_amt
        ])
        for c_idx in range(1, 7):
            cell = ws.cell(row=ws.max_row, column=c_idx)
            cell.font = data_font
            cell.border = thin_border
            if c_idx == 6:
                cell.alignment = align_right
                cell.number_format = '#,##0.00'
            else:
                cell.alignment = align_center

    # Invoices Total Row
    ws.append(["الإجمالي", "", "", "", f"{len(dt['posted_invoices'])} فاتورة", to_dec(dt['net_sales_amount'])])
    for c_idx in range(1, 7):
        cell = ws.cell(row=ws.max_row, column=c_idx)
        cell.font = bold_font
        cell.fill = total_fill
        cell.border = thin_border
        if c_idx == 6:
            cell.alignment = align_right
            cell.number_format = '#,##0.00'
        else:
            cell.alignment = align_center

    ws.append([])

    # 6. Vouchers Table
    if dt['shift_vouchers']:
        ws.append([f"🧾 سندات القبض والصرف والمصروفات ({len(dt['shift_vouchers'])} سند)", "", "", "", "", ""])
        ws.merge_cells(f'A{ws.max_row}:F{ws.max_row}')
        sec_cell = ws.cell(row=ws.max_row, column=1)
        sec_cell.font = section_font
        sec_cell.fill = section_fill

        vouch_headers = ["رقم السند", "الوقت", "النوع", "المحرر / الطرف", "البيان", "المبلغ"]
        ws.append(vouch_headers)
        for c_idx in range(1, 7):
            cell = ws.cell(row=ws.max_row, column=c_idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = align_center

        for v in dt['shift_vouchers']:
            mult = Decimal('1') if v.voucher_type == 'RECEIPT' else Decimal('-1')
            v_amt = to_dec(v.amount) * mult
            ws.append([
                v.voucher_number,
                v.created_at.strftime('%H:%M:%S') if v.created_at else '',
                v.get_voucher_type_display(),
                v.partner.name if v.partner else 'سند كاش / مصروف',
                v.description or '-',
                v_amt
            ])
            for c_idx in range(1, 7):
                cell = ws.cell(row=ws.max_row, column=c_idx)
                cell.font = data_font
                cell.border = thin_border
                if c_idx == 6:
                    cell.alignment = align_right
                    cell.number_format = '#,##0.00'
                else:
                    cell.alignment = align_center

        # Vouchers Total Row
        net_vouchers = to_dec(dt['total_cash_receipts']) - to_dec(dt['total_cash_payments'])
        ws.append(["الإجمالي (صافي حركة السندات)", "", "", "", f"{len(dt['shift_vouchers'])} سند", net_vouchers])
        for c_idx in range(1, 7):
            cell = ws.cell(row=ws.max_row, column=c_idx)
            cell.font = bold_font
            cell.fill = total_fill
            cell.border = thin_border
            if c_idx == 6:
                cell.alignment = align_right
                cell.number_format = '#,##0.00'
            else:
                cell.alignment = align_center

        ws.append([])

    # 7. Rentals Table
    if dt['shift_rentals']:
        ws.append([f"🚜 عقود إيجار المعدات بالوردية ({len(dt['shift_rentals'])} عقد)", "", "", "", "", ""])
        ws.merge_cells(f'A{ws.max_row}:F{ws.max_row}')
        sec_cell = ws.cell(row=ws.max_row, column=1)
        sec_cell.font = section_font
        sec_cell.fill = section_fill

        rent_headers = ["رقم العقد", "الوقت", "المعدة", "العميل", "طريقة الدفع", "المبلغ الإجمالي"]
        ws.append(rent_headers)
        for c_idx in range(1, 7):
            cell = ws.cell(row=ws.max_row, column=c_idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = align_center

        for r in dt['shift_rentals']:
            pm_str = "كاش" if r.payment_method == 'CASH' else "آجل"
            ws.append([
                f"#{r.id}",
                r.created_at.strftime('%H:%M:%S') if r.created_at else '',
                f"{r.equipment.name} ({r.equipment.code})",
                r.customer.name if r.customer else '-',
                pm_str,
                to_dec(r.total_amount or 0)
            ])
            for c_idx in range(1, 7):
                cell = ws.cell(row=ws.max_row, column=c_idx)
                cell.font = data_font
                cell.border = thin_border
                if c_idx == 6:
                    cell.alignment = align_right
                    cell.number_format = '#,##0.00'
                else:
                    cell.alignment = align_center

        # Rentals Total Row
        ws.append(["الإجمالي", "", "", "", f"{len(dt['shift_rentals'])} عقد", to_dec(dt['total_rentals_amount'])])
        for c_idx in range(1, 7):
            cell = ws.cell(row=ws.max_row, column=c_idx)
            cell.font = bold_font
            cell.fill = total_fill
            cell.border = thin_border
            if c_idx == 6:
                cell.alignment = align_right
                cell.number_format = '#,##0.00'
            else:
                cell.alignment = align_center

    # Auto-fit Column Widths
    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            if cell.coordinate in ['A1', 'A2']:
                continue
            val_str = str(cell.value or '')
            if len(val_str) > max_len:
                max_len = len(val_str)
        ws.column_dimensions[col_letter].width = max(max_len + 4, 16)

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="Shift_Report_#{session.id}.xlsx"'
    wb.save(response)
    return response
