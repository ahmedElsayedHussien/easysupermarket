"""تقرير الورديات وتفاصيل الوردية."""
from django.views.generic import DetailView
from django.db.models import Sum
from django.db.models.functions import Coalesce
from decimal import Decimal
from apps.tenant.core.mixins import CustomPermissionRequiredMixin
from apps.tenant.invoicing.models import POSSession
import io
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from django.http import HttpResponse
from django.contrib import messages
from apps.tenant.core.access import filter_by_branch, get_branch_scope, is_branch_unassigned
from apps.tenant.core.usernames import display_username
from apps.tenant.core.money import money
from django.views.generic import TemplateView
from django.contrib.auth.decorators import login_required
from apps.tenant.core.decorators import custom_permission_required


def get_pos_session_details(session):
    """Shift report figures — the SAME drawer arithmetic as the close screen
    (invoicing.shift_services.shift_cash_summary)."""
    from decimal import Decimal
    from apps.tenant.accounting.models import EServiceTransaction
    from apps.tenant.invoicing.shift_services import shift_cash_summary

    d = shift_cash_summary(session)
    d['posted_invoices'] = d['posted_invoices'].select_related('partner', 'branch', 'warehouse').order_by('-created_at')
    d['shift_vouchers'] = d['shift_vouchers'].select_related('partner').order_by('-created_at')
    d['shift_rentals'] = d['shift_rentals'].select_related('equipment', 'customer').order_by('-created_at')
    shift_eservices = (EServiceTransaction.objects.filter(pos_session=session, status=EServiceTransaction.POSTED)
                       .select_related('pos_machine', 'ewallet').order_by('-created_at'))

    live_expected = d['expected_balance']
    post_close_movements = Decimal('0')
    if session.status == 'CLOSED':
        # A closed shift shows what was counted and booked at close; anything added to
        # the shift afterwards is reported apart instead of silently moving the figures.
        expected = session.closing_balance_expected
        actual = session.closing_balance_actual
        difference = session.difference
        post_close_movements = live_expected + d.get('post_end_linked', Decimal('0')) - expected
        if abs(post_close_movements) < Decimal('0.01'):
            post_close_movements = Decimal('0')
    else:
        expected = live_expected
        actual = live_expected
        difference = Decimal('0')

    d.update({
        'session': session,
        'shift_eservices': shift_eservices,
        'eservices_count': shift_eservices.count(),
        'expected_balance': expected,
        'live_expected_balance': live_expected,
        'post_close_movements': post_close_movements,
        'actual_balance': actual,
        'difference': difference,
    })
    return d


class ShiftReportView(CustomPermissionRequiredMixin, TemplateView):
    permission_required = 'core.view_sales_reports'
    template_name = 'reports/sales_shifts.html'

    DEFAULT_RANGE_DAYS = 31
    MAX_RANGE_DAYS = 92
    SESSIONS_PER_PAGE = 50
    EXPORT_MAX_SESSIONS = 500

    def _parse_date(self, value, label):
        import datetime
        if not value:
            return None
        try:
            return datetime.datetime.strptime(value, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            messages.warning(self.request, f'{label} غير صالح، تم استخدام القيمة الافتراضية.')
            return None

    @staticmethod
    def _period_methods(scoped_sessions, date_from, date_to):
        """Sales per payment method for the period, to match the bank / card-machine statements:
        the shifts' invoices DATED in the period as recorded (a shift running past midnight splits as the books
        do), plus the closed-shift corrections whose ENTRY is dated in the period — whatever the shift's date,
        since that entry is where the books show the money.
        Rows: (label, recorded, corrections, total)."""
        from apps.tenant.invoicing.closed_shift_correction import correction_adjustments
        from apps.tenant.invoicing.models import ClosedShiftPaymentCorrection, Invoice
        from apps.tenant.invoicing.shift_services import invoice_figure_expressions
        f = Invoice.objects.filter(pos_session__in=scoped_sessions.values('id'), status=Invoice.POSTED,
                                   date__gte=date_from, date__lte=date_to).order_by().aggregate(
            **invoice_figure_expressions())
        adj = correction_adjustments(ClosedShiftPaymentCorrection.objects.filter(
            session__in=scoped_sessions.values('id'),
            journal_entry__date__gte=date_from, journal_entry__date__lte=date_to))
        recorded = (('كاش', f['total_cash_sales'] - f['total_cash_refunds'], 'cash'),
                    ('فيزا / كارت', f['total_card_sales'], 'card'),
                    ('محفظة إلكترونية', f['total_ewallet_sales'], 'ewallet'),
                    ('تحويل بنكي', f['total_bank_sales'], 'bank'))
        return [(label, value, adj[key], value + adj[key]) for label, value, key in recorded]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.tenant.invoicing.models import POSSession
        from django.contrib.auth import get_user_model
        from django.core.paginator import Paginator
        from django.db.models import Q
        from django.utils import timezone
        import datetime
        from decimal import Decimal

        User = get_user_model()
        # auth_user is global across tenants: only list users that belong to
        # this tenant (have an Employee profile), and only the branch's staff
        # for branch-scoped viewers.
        users = User.objects.filter(employee_profile__isnull=False)
        branch = get_branch_scope(self.request)
        if is_branch_unassigned(self.request):
            users = users.filter(pk=self.request.user.pk)
        elif branch is not None:
            users = users.filter(employee_profile__branch=branch)
        users = users.order_by('first_name', 'username')

        selected_user_id = self.request.GET.get('user') or ''
        if selected_user_id and not str(selected_user_id).isdigit():
            selected_user_id = ''

        today = timezone.localdate()
        date_to_obj = self._parse_date(self.request.GET.get('date_to'), 'تاريخ النهاية') or today
        date_from_obj = self._parse_date(self.request.GET.get('date_from'), 'تاريخ البداية')             or (date_to_obj - datetime.timedelta(days=self.DEFAULT_RANGE_DAYS))
        if date_from_obj > date_to_obj:
            date_from_obj, date_to_obj = date_to_obj, date_from_obj
        if (date_to_obj - date_from_obj).days > self.MAX_RANGE_DAYS:
            date_from_obj = date_to_obj - datetime.timedelta(days=self.MAX_RANGE_DAYS)
            messages.warning(
                self.request,
                f'أقصى مدة مسموح بها للتقرير هي {self.MAX_RANGE_DAYS} يوماً، تم ضبط تاريخ البداية تلقائياً.'
            )
        date_from = date_from_obj.strftime('%Y-%m-%d')
        date_to = date_to_obj.strftime('%Y-%m-%d')

        scoped_sessions = filter_by_branch(POSSession.objects.all(), self.request)
        if selected_user_id:
            scoped_sessions = scoped_sessions.filter(user_id=selected_user_id)
        sessions_qs = scoped_sessions.filter(
            Q(start_time__date__gte=date_from_obj, start_time__date__lte=date_to_obj) |
            Q(end_time__date__gte=date_from_obj, end_time__date__lte=date_to_obj) |
            Q(status=POSSession.OPEN)
        ).select_related('user', 'branch', 'treasury').order_by('-start_time').distinct()

        exporting = self.request.GET.get('export') == 'excel'
        if exporting:
            page_obj = None
            page_sessions = list(sessions_qs[:self.EXPORT_MAX_SESSIONS])
        else:
            paginator = Paginator(sessions_qs, self.SESSIONS_PER_PAGE)
            page_obj = paginator.get_page(self.request.GET.get('page', 1))
            page_sessions = list(page_obj.object_list)

        from apps.tenant.invoicing.shift_services import shifts_list_rows
        from apps.tenant.invoicing.closed_shift_correction import corrections_by_session
        sessions_data = shifts_list_rows(page_sessions)
        # payment-method corrections made after a shift closed: an adjustment column, so the cash / electronic
        # figures per method can be brought to what the books say (the shift's own figures stay as closed)
        adjustments = corrections_by_session(s.id for s in page_sessions)
        for row in sessions_data:
            row['correction'] = adjustments.get(row['session'].id)
            # what is left of the shortage / overage once the corrections explained it: a cash sale really paid
            # by card took cash -X off the sales, so the drawer was never short of it (and the other way round)
            row['difference_after'] = (row['difference'] or Decimal('0')) - row['correction']['cash']                 if row['correction'] else None

        # Grand totals over the whole filtered range (not just the current page).
        # Closed shifts use the figures stored when the shift was closed (one
        # aggregate query); open shifts (few) are computed live.
        total_expected = Decimal('0')
        total_actual = Decimal('0')
        total_diff = Decimal('0')
        closed_agg = sessions_qs.filter(status=POSSession.CLOSED).order_by().aggregate(
            exp=Coalesce(Sum('closing_balance_expected'), Decimal('0')),
            act=Coalesce(Sum('closing_balance_actual'), Decimal('0')),
            diff=Coalesce(Sum('difference'), Decimal('0')),
        )
        total_expected += closed_agg['exp']
        total_actual += closed_agg['act']
        total_diff += closed_agg['diff']
        computed = {dt['session'].id: dt for dt in sessions_data}
        for session in sessions_qs.filter(status=POSSession.OPEN):
            dt = computed.get(session.id) or shifts_list_rows([session])[0]
            total_expected += dt['expected_balance']
            total_actual += dt['actual_balance']
            total_diff += dt['difference']

        context['period_methods'] = self._period_methods(scoped_sessions, date_from_obj, date_to_obj)
        context.update({
            'date_from': date_from,
            'date_to': date_to,
            'users': users,
            'selected_user_id': selected_user_id,
            'sessions_data': sessions_data,
            'page_obj': page_obj,
            'is_paginated': bool(page_obj and page_obj.has_other_pages()),
            'total_expected': total_expected,
            'total_actual': total_actual,
            'total_diff': total_diff,
            'title': 'يومية الكاشير (الورديات)'
        })
        return context

    def get(self, request, *args, **kwargs):
        if request.GET.get('export') == 'excel':
            context = self.get_context_data(**kwargs)
            sessions_data = context.get('sessions_data', [])

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "يومية الورديات"
            ws.views.sheetView[0].rightToLeft = True

            # Styles
            title_font = Font(name='Calibri', size=14, bold=True, color='1F4E79')
            header_font = Font(name='Calibri', size=11, bold=True, color='FFFFFF')
            header_fill = PatternFill(start_color='1F4E79', end_color='1F4E79', fill_type='solid')
            summary_fill = PatternFill(start_color='F2F4F8', end_color='F2F4F8', fill_type='solid')
            summary_font = Font(name='Calibri', size=11, bold=True)
            data_font = Font(name='Calibri', size=10)
            align_center = Alignment(horizontal='center', vertical='center')
            align_right = Alignment(horizontal='right', vertical='center')
            thin_border = Border(
                left=Side(style='thin', color='D9D9D9'),
                right=Side(style='thin', color='D9D9D9'),
                top=Side(style='thin', color='D9D9D9'),
                bottom=Side(style='thin', color='D9D9D9')
            )

            # Title
            ws.merge_cells('A1:M1')
            ws['A1'] = f"تقرير يومية الكاشير (الورديات) — الفترة من {context['date_from']} إلى {context['date_to']}"
            ws['A1'].font = title_font
            ws['A1'].alignment = align_center

            def to_dec(val):
                if val is None:
                    return Decimal('0.00')
                return money(Decimal(str(val)))

            # KPI Summary
            ws.append([])
            ws.append([
                "إجمالي النقدية المتوقعة بالدرج", to_dec(context.get('total_expected')),
                "إجمالي النقدية الفعلية (المسلمة)", to_dec(context.get('total_actual')),
                "إجمالي العجز / الزيادة", to_dec(context.get('total_diff'))
            ])
            for col in range(1, 7):
                cell = ws.cell(row=3, column=col)
                cell.font = summary_font
                cell.fill = summary_fill
                cell.border = thin_border
                cell.alignment = align_center

            ws.append([])

            # Headers
            headers = [
                'رقم الوردية', 'تاريخ الفتح', 'تاريخ الإغلاق', 'الكاشير', 'الخزنة',
                'صافي المبيعات', 'مبيعات كاش', 'إلكتروني/شبكة', 'عهدة افتتاحية',
                'متوقع بالدرج', 'فعلي مسلّم', 'العجز / الزيادة', 'الحالة',
                'تسوية تصحيحات: كاش', 'تسوية تصحيحات: إلكتروني', 'كاش بعد التصحيح', 'إلكتروني بعد التصحيح',
                'العجز / الزيادة بعد التصحيح',
            ]
            ws.append(headers)
            header_row_idx = ws.max_row
            for col_idx, h in enumerate(headers, 1):
                cell = ws.cell(row=header_row_idx, column=col_idx)
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = align_center
                cell.border = thin_border

            # Data rows
            for item in sessions_data:
                s = item['session']
                status_str = 'مفتوحة' if s.status == 'OPEN' else 'مغلقة'
                start_str = s.start_time.strftime('%Y-%m-%d %H:%M') if s.start_time else ''
                end_str = s.end_time.strftime('%Y-%m-%d %H:%M') if s.end_time else '—'
                digital_sales = to_dec(item.get('total_card_sales')) + to_dec(item.get('total_ewallet_sales')) + to_dec(item.get('total_bank_sales'))
                row = [
                    f"#{s.id}",
                    start_str,
                    end_str,
                    s.user.get_full_name() or display_username(s.user),
                    s.treasury.name if s.treasury else '',
                    to_dec(item.get('net_sales_amount')),
                    to_dec(item.get('total_cash_sales')),
                    digital_sales,
                    to_dec(s.opening_balance),
                    to_dec(item.get('expected_balance')),
                    to_dec(item.get('actual_balance')),
                    to_dec(item.get('difference')),
                    status_str,
                ]
                corr = item.get('correction') or {}
                adj_cash, adj_digital = to_dec(corr.get('cash')), to_dec(corr.get('digital'))
                row += [adj_cash, adj_digital, to_dec(item.get('total_cash_sales')) + adj_cash,
                        digital_sales + adj_digital, to_dec(item.get('difference')) - adj_cash]
                ws.append(row)
                r_idx = ws.max_row
                for col_idx in range(1, len(row) + 1):
                    cell = ws.cell(row=r_idx, column=col_idx)
                    cell.font = data_font
                    cell.border = thin_border
                    if col_idx in [6, 7, 8, 9, 10, 11, 12, 14, 15, 16, 17, 18]:
                        cell.number_format = '#,##0.00'
                        cell.alignment = align_right
                    else:
                        cell.alignment = align_center

            # period totals per payment method — corrections counted by the date of their entry
            ws.append([])
            ws.append(['إجمالي الفترة حسب طريقة الدفع', 'كما اتسجّل في الورديات', 'تصحيحات بعد القفل',
                       'الإجمالي (زي الدفاتر)'])
            for col_idx in range(1, 5):
                cell = ws.cell(row=ws.max_row, column=col_idx)
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = align_center
            for label, recorded, adj, total in context.get('period_methods', []):
                ws.append([label, to_dec(recorded), to_dec(adj), to_dec(total)])
                for col_idx in range(2, 5):
                    ws.cell(row=ws.max_row, column=col_idx).number_format = '#,##0.00'
            ws.append(['التصحيحات محسوبة بتاريخ قيد التصحيح، مش بتاريخ ورديتها.'])

            for col in ws.columns:
                max_len = 0
                col_letter = get_column_letter(col[0].column)
                for cell in col:
                    val_str = str(cell.value or '')
                    if len(val_str) > max_len:
                        max_len = len(val_str)
                ws.column_dimensions[col_letter].width = max(max_len + 4, 13)

            output = io.BytesIO()
            wb.save(output)
            output.seek(0)
            resp = HttpResponse(
                output.getvalue(),
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
            resp['Content-Disposition'] = f'attachment; filename="cashier_shifts_{context["date_from"]}_{context["date_to"]}.xlsx"'
            return resp

        return super().get(request, *args, **kwargs)


class ShiftDetailView(CustomPermissionRequiredMixin, DetailView):
    permission_required = 'core.view_sales_reports'
    model = POSSession
    template_name = 'reports/pos_session_detail.html'
    context_object_name = 'session_obj'

    def get_queryset(self):
        # Non-admins may only open shifts of their own branch (others -> 404).
        return filter_by_branch(POSSession.objects.all(), self.request)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        details = get_pos_session_details(self.object)
        context['details'] = details
        context['title'] = f"تقرير مفصل للوردية #{self.object.id}"
        from apps.tenant.core.decorators import is_admin_user
        context['can_charge_cashier'] = is_admin_user(self.request.user)
        # corrections made after the close: shown as notes, the shift's own figures never change
        corrections = list(self.object.payment_corrections.select_related('invoice', 'journal_entry', 'created_by'))
        context['payment_corrections'] = corrections
        if corrections:
            # sales by method as recorded, the corrections' adjustment, and the result that matches the books
            from apps.tenant.invoicing.closed_shift_correction import correction_adjustments
            adj = correction_adjustments(corrections)
            context['correction_rows'] = [
                (label, details.get(key) or Decimal('0'), adj[short], (details.get(key) or Decimal('0')) + adj[short])
                for label, key, short in (('كاش', 'total_cash_sales', 'cash'), ('فيزا / كارت', 'total_card_sales', 'card'),
                                          ('محفظة إلكترونية', 'total_ewallet_sales', 'ewallet'),
                                          ('تحويل بنكي', 'total_bank_sales', 'bank'))]
        return context


@login_required
@custom_permission_required('core.view_sales_reports', redirect_url='core:report_shifts')
def shift_detail_api(request, pk):
    from django.http import JsonResponse
    from django.shortcuts import get_object_or_404
    from apps.tenant.invoicing.models import POSSession

    session = get_object_or_404(filter_by_branch(POSSession.objects.all(), request), pk=pk)
    dt = get_pos_session_details(session)

    invoices_json = [
        {
            'id': inv.id,
            'number': inv.invoice_number,
            'time': inv.created_at.strftime('%H:%M:%S') if inv.created_at else '',

            'type': inv.get_invoice_type_display(),
            'type_code': inv.invoice_type,
            'customer': inv.partner.name if inv.partner else 'عميل نقدي',
            'payment_type': inv.get_payment_type_display(),
            'total': float(inv.total_amount)
        } for inv in dt['posted_invoices']
    ]

    vouchers_json = [
        {
            'id': v.id,
            'number': v.voucher_number,
            'time': v.created_at.strftime('%H:%M:%S') if v.created_at else '',
            'type': v.get_voucher_type_display(),
            'type_code': v.voucher_type,
            'partner': v.partner.name if v.partner else 'سند كاش',
            'notes': v.description or '-',
            'amount': float(v.amount)

        } for v in dt['shift_vouchers']
    ]

    data = {
        'id': session.id,
        'user': session.user.get_full_name() or display_username(session.user),
        'treasury': session.treasury.name if session.treasury else '-',
        'branch': session.branch.name if session.branch else '-',
        'start_time': session.start_time.strftime('%Y-%m-%d %H:%M') if session.start_time else '',
        'end_time': session.end_time.strftime('%Y-%m-%d %H:%M') if session.end_time else 'مفتوحة حالياً',
        'status': session.get_status_display(),
        'status_code': session.status,
        'notes': session.notes or '',
        'opening_balance': float(session.opening_balance),
        'sales_count': dt['sales_count'],
        'returns_count': dt['returns_count'],
        'net_sales_amount': float(dt['net_sales_amount']),
        'total_cash_sales': float(dt['total_cash_sales']),
        'total_cash_refunds': float(dt['total_cash_refunds']),
        'total_card_sales': float(dt['total_card_sales']),
        'total_ewallet_sales': float(dt['total_ewallet_sales']),
        'total_bank_sales': float(dt['total_bank_sales']),
        'total_credit_sales': float(dt['total_credit_sales']),
        'total_cash_receipts': float(dt['total_cash_receipts']),
        'total_cash_payments': float(dt['total_cash_payments']),
        'total_eservice_cash': float(dt['total_eservice_cash']),
        'total_transfers_net': float(dt['total_transfers_net']),
        'expected_balance': float(dt['expected_balance']),
        'actual_balance': float(dt['actual_balance']),
        'difference': float(dt['difference']),
        'invoices': invoices_json,
        'vouchers': vouchers_json
    }
    return JsonResponse(data)
