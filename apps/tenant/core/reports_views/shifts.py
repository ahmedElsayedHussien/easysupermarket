"""تقرير الورديات وتفاصيل الوردية."""
from django.views.generic import DetailView
from django.db.models import Sum
from django.db.models.functions import Coalesce
from decimal import Decimal
from apps.tenant.core.mixins import CustomPermissionRequiredMixin
from apps.tenant.invoicing.models import POSSession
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
        from apps.tenant.core.decorators import is_admin_user
        from apps.tenant.invoicing.models import POSSession
        from django.contrib.auth import get_user_model
        from django.core.paginator import Paginator
        context['can_close_shifts'] = is_admin_user(self.request.user)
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

            from apps.tenant.core.excel import Sheet, build_workbook, excel_response

            def to_dec(val):
                return money(Decimal(str(val))) if val is not None else Decimal('0.00')

            rows = []
            for item in sessions_data:
                s = item['session']
                digital_sales = (to_dec(item.get('total_card_sales')) + to_dec(item.get('total_ewallet_sales'))
                                 + to_dec(item.get('total_bank_sales')))
                corr = item.get('correction') or {}
                adj_cash, adj_digital = to_dec(corr.get('cash')), to_dec(corr.get('digital'))
                rows.append([f"#{s.id}", s.start_time, s.end_time or '—',
                             s.user.get_full_name() or display_username(s.user), s.treasury.name if s.treasury else '',
                             to_dec(item.get('net_sales_amount')), to_dec(item.get('total_cash_sales')), digital_sales,
                             to_dec(s.opening_balance), to_dec(item.get('expected_balance')),
                             to_dec(item.get('actual_balance')), to_dec(item.get('difference')),
                             'مفتوحة' if s.status == 'OPEN' else 'مغلقة', adj_cash, adj_digital,
                             to_dec(item.get('total_cash_sales')) + adj_cash, digital_sales + adj_digital,
                             to_dec(item.get('difference')) - adj_cash])
            m = 'money'
            columns = [('رقم الوردية', None), ('تاريخ الفتح', None, 'datetime'), ('تاريخ الإغلاق', None, 'datetime'),
                       ('الكاشير', None), ('الخزنة', None), ('صافي المبيعات', None, m), ('مبيعات كاش', None, m),
                       ('إلكتروني/شبكة', None, m), ('عهدة افتتاحية', None, m), ('متوقع بالدرج', None, m),
                       ('فعلي مسلّم', None, m), ('العجز / الزيادة', None, m), ('الحالة', None),
                       ('تسوية تصحيحات: كاش', None, m), ('تسوية تصحيحات: إلكتروني', None, m),
                       ('كاش بعد التصحيح', None, m), ('إلكتروني بعد التصحيح', None, m),
                       ('العجز / الزيادة بعد التصحيح', None, m)]
            notes = [f"إجمالي النقدية المتوقعة بالدرج: {to_dec(context.get('total_expected')):,.2f} — "
                     f"إجمالي النقدية الفعلية (المسلمة): {to_dec(context.get('total_actual')):,.2f} — "
                     f"إجمالي العجز / الزيادة: {to_dec(context.get('total_diff')):,.2f}"]
            methods = Sheet('حسب طريقة الدفع', [('طريقة الدفع', None), ('كما اتسجّل في الورديات', None, m),
                                                ('تصحيحات بعد القفل', None, m), ('الإجمالي (زي الدفاتر)', None, m)],
                            [[label, to_dec(recorded), to_dec(adj), to_dec(total)]
                             for label, recorded, adj, total in context.get('period_methods', [])],
                            title='إجمالي الفترة حسب طريقة الدفع',
                            footer=['التصحيحات محسوبة بتاريخ قيد التصحيح، مش بتاريخ ورديتها.'])
            wb = build_workbook('تقرير يومية الكاشير (الورديات)', columns, rows,
                                period=f"من {context['date_from']} إلى {context['date_to']}", notes=notes,
                                sheet_name='يومية الورديات', sheets=[methods], request=request)
            return excel_response(wb, f'cashier_shifts_{context["date_from"]}_{context["date_to"]}.xlsx')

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
