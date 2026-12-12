"""تصدير تفاصيل الوردية إلى Excel."""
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
    from django.shortcuts import get_object_or_404
    from django.utils import timezone
    from apps.tenant.invoicing.models import POSSession

    session = get_object_or_404(filter_by_branch(POSSession.objects.all(), request), pk=pk)
    dt = get_pos_session_details(session)

    def to_dec(val):
        if val is None:
            return Decimal('0.00')
        return money(Decimal(str(val)))

    from apps.tenant.core.excel import Row, Sheet, build_workbook, excel_response
    notes = [f"الكاشير المسؤول: {session.user.get_full_name() or display_username(session.user)} — "
             f"الخزينة المعتمدة: {session.treasury.name if session.treasury else '-'}",
             f"الفرع: {session.branch.name if session.branch else '-'} — حالة الوردية: {session.get_status_display()}",
             f"تاريخ ووقت الفتح: {timezone.localtime(session.start_time).strftime('%Y-%m-%d %H:%M') if session.start_time else '-'}"
             f" — تاريخ ووقت الإغلاق: "
             f"{timezone.localtime(session.end_time).strftime('%Y-%m-%d %H:%M') if session.end_time else 'مفتوحة حالياً'}"]
    if session.notes:
        notes.append(f"ملاحظات الإغلاق: {session.notes}")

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
    diff = to_dec(dt['difference'])
    recon_rows += [
        Row(["(=) النقدية المتوقعة بالدرج (دفترياً)", to_dec(dt['expected_balance']), "الرصيد الدفتري المفترض"], bold=True),
        Row(["النقدية الفعلية المسلمة عند الإغلاق", to_dec(dt['actual_balance']), "الجرد الفعلي للكاش"], bold=True),
        Row(["الفارق النهائي (العجز / الزيادة)", diff, "مطابق" if diff == 0 else ("زيادة" if diff > 0 else "عجز")],
            bold=True, fill='' if diff == 0 else ('C6EFCE' if diff > 0 else 'FFC7CE')),
    ]
    recon = Sheet('مطابقة النقدية', [("بيان الحركة النقدية", None), ("المبلغ (ج.م)", None, 'money'),
                                    ("طبيعة الحركة", None)], recon_rows,
                  title=f"تقرير تسوية وتقفيل الوردية رقم #{session.id}", notes=notes)

    pay = Sheet('ملخص المبيعات', [("طريقة التحصيل / البيان", None), ("المبلغ (ج.م)", None, 'money'),
                                  ("ملاحظات وتفاصيل", None)], [
        Row(["صافي إجمالي المبيعات (Net Sales)", to_dec(dt['net_sales_amount']),
             f"إجمالي البيع: {to_dec(dt['total_gross_sales'])} | المرتجع: {to_dec(dt['total_returns_amount'])}"], bold=True),
        ["- مبيعات نقدية (كاش بالدرج)", to_dec(dt['total_cash_sales']), "مقبوضات كاش"],
        ["- مبيعات بطاقات (فيزا / شبكة)", to_dec(dt['total_card_sales']), "نقاط البيع الإلكترونية POS"],
        ["- مبيعات محافظ إلكترونية", to_dec(dt['total_ewallet_sales']), "محافظ الهاتف الذكي"],
        ["- مبيعات تحويلات بنكية", to_dec(dt['total_bank_sales']), "حسابات البنوك"],
        ["- مبيعات آجلة (ذمم عملاء)", to_dec(dt['total_credit_sales']), "حسابات العملاء الآجلة"],
    ], title=f"ملخص مبيعات الوردية #{session.id} وتوزيع طرق التحصيل",
        footer=[f"عدد الفواتير الصادرة: {len(dt['posted_invoices'])} (بيع: {dt['sales_count']} | مرتجع: {dt['returns_count']})"])

    invoices = Sheet('الفواتير', [("رقم الفاتورة", None), ("الوقت", None, 'time'), ("النوع", None), ("العميل", None),
                                  ("طريقة الدفع", None), ("المبلغ الإجمالي", None, 'money')], [
        [inv.invoice_number, timezone.localtime(inv.created_at).time() if inv.created_at else None,
         inv.get_invoice_type_display(), inv.partner.name if inv.partner else 'عميل نقدي',
         inv.get_payment_type_display(),
         to_dec(inv.total_amount) * (Decimal('1') if inv.invoice_type == 'SALE' else Decimal('-1'))]
        for inv in dt['posted_invoices']],
        totals=["الإجمالي", None, "", "", f"{len(dt['posted_invoices'])} فاتورة", to_dec(dt['net_sales_amount'])],
        title=f"فواتير الوردية #{session.id} ({len(dt['posted_invoices'])} فاتورة)")
    sheets = [recon, pay, invoices]

    if dt['shift_vouchers']:
        sheets.append(Sheet('السندات', [("رقم السند", None), ("الوقت", None, 'time'), ("النوع", None),
                                        ("المحرر / الطرف", None), ("البيان", None), ("المبلغ", None, 'money')], [
            [v.voucher_number, timezone.localtime(v.created_at).time() if v.created_at else None,
             v.get_voucher_type_display(), v.partner.name if v.partner else 'سند كاش / مصروف', v.description or '-',
             to_dec(v.amount) * (Decimal('1') if v.voucher_type == 'RECEIPT' else Decimal('-1'))]
            for v in dt['shift_vouchers']],
            totals=["الإجمالي (صافي حركة السندات)", None, "", "", f"{len(dt['shift_vouchers'])} سند",
                    to_dec(dt['total_cash_receipts']) - to_dec(dt['total_cash_payments'])],
            title=f"سندات القبض والصرف والمصروفات ({len(dt['shift_vouchers'])} سند)"))

    if dt['shift_rentals']:
        sheets.append(Sheet('الإيجارات', [("رقم العقد", None), ("الوقت", None, 'time'), ("المعدة", None),
                                          ("العميل", None), ("طريقة الدفع", None), ("المبلغ الإجمالي", None, 'money')], [
            [f"#{r.id}", timezone.localtime(r.created_at).time() if r.created_at else None,
             f"{r.equipment.name} ({r.equipment.code})", r.customer.name if r.customer else '-',
             "كاش" if r.payment_method == 'CASH' else "آجل", to_dec(r.total_amount or 0)]
            for r in dt['shift_rentals']],
            totals=["الإجمالي", None, "", "", f"{len(dt['shift_rentals'])} عقد", to_dec(dt['total_rentals_amount'])],
            title=f"عقود إيجار المعدات بالوردية ({len(dt['shift_rentals'])} عقد)"))

    wb = build_workbook(f"تقرير الوردية #{session.id}", sheets=sheets, request=request)
    return excel_response(wb, f"Shift_Report_#{session.id}.xlsx")
