from django.utils import timezone
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse_lazy
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.views.generic import ListView, CreateView, UpdateView, View, DetailView
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from apps.tenant.core.access import get_employee, is_tenant_admin
from apps.tenant.core.mixins import CustomPermissionRequiredMixin
from apps.tenant.core.decorators import custom_permission_required
from .models import Equipment, Rental
from .forms import EquipmentForm, RentalForm

def scope_rentals(qs, user):
    """Rentals this user may see or act on: admins every one; a branch user his branch's (by its invoice, else by its
    treasury) and the ones he made."""
    if is_tenant_admin(user):
        return qs
    employee = get_employee(user)
    if employee is None or not employee.branch_id:
        return qs.none()
    b = employee.branch_id
    return qs.filter(Q(service_invoice__branch=b) | Q(treasury__branch=b) | Q(created_by=user))


class RentalPrintView(CustomPermissionRequiredMixin, DetailView):
    permission_required = 'rentals.view_rental'
    model = Rental
    template_name = 'rentals/rental_print.html'
    context_object_name = 'rental'
    
    def get_queryset(self):
        return scope_rentals(Rental.objects, self.request.user).select_related('equipment', 'customer', 'created_by')

class EquipmentListView(CustomPermissionRequiredMixin, ListView):
    permission_required = 'rentals.view_equipment'
    model = Equipment
    template_name = 'rentals/equipment_list.html'
    context_object_name = 'equipments'
    paginate_by = 25
    ordering = ['name']

class EquipmentCreateView(CustomPermissionRequiredMixin, CreateView):
    permission_required = 'rentals.add_equipment'
    model = Equipment
    form_class = EquipmentForm

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), 'user': self.request.user}
    template_name = 'rentals/equipment_form.html'
    success_url = reverse_lazy('rentals:equipment_list')

    def form_valid(self, form):
        """The equipment and its fixed asset (rental equipment 1215, depreciation) in one transaction — booked by its
        cost source; a refusal keeps nothing and shows on the form."""
        from django.db import transaction
        from django.utils import timezone
        from apps.tenant.accounting.asset_services import book_asset_acquisition
        from apps.tenant.accounting.models import FixedAsset
        from apps.tenant.services.journal_service import _get_system_account
        cd = form.cleaned_data
        try:
            with transaction.atomic():
                self.object = form.save()
                cost = self.object.purchase_cost or 0
                if cost > 0:
                    source = cd.get('cost_source') or 'OPENING'
                    from .models import _system_account
                    asset_acc = _system_account('1215')
                    asset = FixedAsset.objects.create(
                        name=self.object.name, category=FixedAsset.AssetCategory.EQUIPMENT,
                        purchase_date=cd.get('purchase_date') or self.object.opening_balance_date or timezone.localdate(),
                        purchase_cost=cost, useful_life_years=cd.get('useful_life_years') or 5,
                        is_opening_balance=source == 'OPENING', opening_balance_date=self.object.opening_balance_date,
                        asset_account=asset_acc, accumulated_depreciation_account=_get_system_account('1220'),
                        depreciation_expense_account=_get_system_account('5220'), notes=f'معدة إيجار {self.object.code}')
                    book_asset_acquisition(asset, source, cd.get('treasury'), cd.get('bank_account'), cd.get('supplier'),
                                           user=self.request.user)
                    type(self.object).objects.filter(pk=self.object.pk).update(fixed_asset=asset)
        except ValidationError as e:
            form.add_error(None, ' '.join(e.messages))
            return self.form_invalid(form)
        messages.success(self.request, 'تمت إضافة المعدة وتسجيلها في سجل الأصول.')
        return redirect(self.success_url)

class EquipmentUpdateView(CustomPermissionRequiredMixin, UpdateView):
    permission_required = 'rentals.change_equipment'
    model = Equipment
    form_class = EquipmentForm

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), 'user': self.request.user}
    template_name = 'rentals/equipment_form.html'
    success_url = reverse_lazy('rentals:equipment_list')

    def form_valid(self, form):
        messages.success(self.request, 'تم تحديث المعدة بنجاح.')
        return super().form_valid(form)

class RentalListView(CustomPermissionRequiredMixin, ListView):
    permission_required = 'rentals.view_rental'
    model = Rental
    template_name = 'rentals/rental_list.html'
    context_object_name = 'rentals'
    paginate_by = 25
    
    def get_queryset(self):
        return scope_rentals(Rental.objects, self.request.user).select_related('equipment', 'customer').order_by('-created_at')

class RentalCreateView(CustomPermissionRequiredMixin, CreateView):
    permission_required = 'rentals.add_rental'
    model = Rental
    form_class = RentalForm
    template_name = 'rentals/rental_form.html'
    success_url = reverse_lazy('rentals:rental_list')

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def form_valid(self, form):
        from django.db import transaction
        from apps.tenant.invoicing.models import POSSession
        rental = form.save(commit=False)
        rental.created_by = self.request.user
        
        open_session = POSSession.objects.filter(user=self.request.user, status=POSSession.OPEN).first()
        if open_session:
            rental.pos_session = open_session

        try:
            with transaction.atomic():
                rental.save()
                rental.post_rental(user=self.request.user)
            messages.success(self.request, 'تم إنشاء عقد الإيجار وتسجيل القيود المحاسبية بنجاح.')
            return redirect(f"{self.success_url}?print_contract={rental.id}")
        except Exception as e:
            form.add_error(None, str(e))
            return self.form_invalid(form)

class RentalDetailView(CustomPermissionRequiredMixin, View):
    permission_required = 'rentals.view_rental'
    def get(self, request, pk):
        rental = get_object_or_404(scope_rentals(Rental.objects, request.user).select_related('equipment', 'customer', 'accrual_journal_entry', 'payment_journal_entry'), pk=pk)
        return render(request, 'rentals/rental_detail.html', {'rental': rental})

def _refund_boxes(user):
    """(treasuries, e-wallets) this user may refund a rental from."""
    from apps.tenant.accounting.forms import document_treasuries
    from apps.tenant.accounting.models import Treasury
    from apps.tenant.accounting.money_access import scoped_wallets
    return (document_treasuries(user).filter(pk__in=Treasury.objects.business().values('pk')),
            scoped_wallets(user))


class RentalReturnView(CustomPermissionRequiredMixin, View):
    permission_required = 'rentals.change_rental'
    def get(self, request, pk):
        rental = get_object_or_404(scope_rentals(Rental.objects.all(), request.user), pk=pk)
        treasuries, ewallets = _refund_boxes(request.user)
        
        return render(request, 'rentals/rental_return.html', {
            'rental': rental,
            'treasuries': treasuries,
            'ewallets': ewallets
        })

    def post(self, request, pk):
        rental = get_object_or_404(scope_rentals(Rental.objects.all(), request.user), pk=pk)
        refund_amount = request.POST.get('refund_amount', 0)
        penalty_amount = request.POST.get('penalty_amount', 0)
        refund_method = request.POST.get('refund_method', 'none')
        treasury_id = request.POST.get('treasury')
        ewallet_id = request.POST.get('ewallet')
        
        treasuries, ewallets = _refund_boxes(request.user)
        treasury = treasuries.filter(pk=treasury_id).first() if treasury_id else None
        ewallet = ewallets.filter(pk=ewallet_id).first() if ewallet_id else None
        
        try:
            rental.return_equipment(
                refund_amount=refund_amount,
                refund_method=refund_method,
                treasury=treasury,
                ewallet=ewallet,
                penalty_amount=penalty_amount,
                user=request.user,
            )
            messages.success(request, 'تم تسجيل عودة المعدة بنجاح وأصبحت متاحة للإيجار.')
            return redirect('rentals:rental_list')
        except Exception as e:
            messages.error(request, 'خطأ: ' + (' '.join(e.messages) if isinstance(e, ValidationError) else str(e)))
            return redirect('rentals:rental_return', pk=pk)

from django.db.models import Sum, Count

class RentalReportsView(CustomPermissionRequiredMixin, View):
    permission_required = 'rentals.view_rental'
    def get(self, request):
        equipment_status = Equipment.objects.values('status').annotate(count=Count('id'))
        active_rentals = scope_rentals(Rental.objects, request.user).filter(status=Rental.STATUS_ACTIVE).select_related('equipment', 'customer').order_by('end_date')
        
        from django.db.models import F
        equipment_profitability = Equipment.objects.annotate(
            total_revenue=Sum(F('rentals__total_amount') - F('rentals__refund_amount'),
                              filter=Q(rentals__in=scope_rentals(Rental.objects.all(), request.user)))
        ).order_by('-total_revenue')

        total_profits = scope_rentals(Rental.objects, request.user).aggregate(
            total=Sum(F('total_amount') - F('refund_amount'))
        )['total'] or 0
        
        context = {
            'equipment_status': equipment_status,
            'active_rentals': active_rentals,
            'equipment_profitability': equipment_profitability,
            'total_profits': total_profits,
            'title': 'تقارير تأجير المعدات'
        }
        return render(request, 'rentals/reports.html', context)

class EquipmentUtilizationReportView(CustomPermissionRequiredMixin, View):
    permission_required = 'rentals.view_equipment'
    def get(self, request):
        import datetime
        today = timezone.localdate()
        equipments = Equipment.objects.prefetch_related('rentals').all()
        
        report_data = []
        for eq in equipments:
            total_days_since_added = max(1, (today - eq.created_at.date()).days)
            
            actual_rented_days = 0
            for r in eq.rentals.all():
                if r.status == Rental.STATUS_RETURNED:
                    days = (r.updated_at.date() - r.start_date).days
                    actual_rented_days += max(1, days)
                else:
                    days = (today - r.start_date).days
                    actual_rented_days += max(0, days)
                    
            utilization_pct = min(100, round((actual_rented_days / total_days_since_added) * 100, 1))
            
            report_data.append({
                'equipment': eq,
                'total_days_available': total_days_since_added,
                'actual_rented_days': actual_rented_days,
                'utilization_pct': utilization_pct,
            })
            
        report_data = sorted(report_data, key=lambda x: x['utilization_pct'], reverse=True)
        
        return render(request, 'rentals/report_utilization.html', {
            'report_data': report_data,
            'title': 'معدل تشغيل المعدات'
        })

class OverdueRentalsReportView(CustomPermissionRequiredMixin, View):
    permission_required = 'rentals.view_rental'
    def get(self, request):
        import datetime
        today = timezone.localdate()
        
        overdue_rentals = scope_rentals(Rental.objects, request.user).filter(
            status=Rental.STATUS_ACTIVE,
            end_date__lt=today
        ).select_related('equipment', 'customer').order_by('end_date')
        
        report_data = []
        for r in overdue_rentals:
            days_overdue = (today - r.end_date).days
            report_data.append({
                'rental': r,
                'days_overdue': days_overdue
            })
            
        return render(request, 'rentals/report_overdue.html', {
            'report_data': report_data,
            'title': 'المتأخرات'
        })

from decimal import Decimal
from apps.tenant.partners.models import Partner

class DetailedRentalsReportView(CustomPermissionRequiredMixin, View):
    permission_required = 'rentals.view_rental'

    def get(self, request):
        import datetime
        today = timezone.localdate()
        
        start_date_str = request.GET.get('start_date', '').strip()
        end_date_str = request.GET.get('end_date', '').strip()
        equipment_id = request.GET.get('equipment_id', '').strip()
        customer_id = request.GET.get('customer_id', '').strip()
        status_filter = request.GET.get('status', '').strip()
        payment_method = request.GET.get('payment_method', '').strip()

        qs = scope_rentals(Rental.objects, request.user).select_related('equipment', 'customer', 'created_by')

        if start_date_str:
            try:
                s_date = datetime.datetime.strptime(start_date_str, '%Y-%m-%d').date()
                qs = qs.filter(start_date__gte=s_date)
            except ValueError:
                pass

        if end_date_str:
            try:
                e_date = datetime.datetime.strptime(end_date_str, '%Y-%m-%d').date()
                qs = qs.filter(start_date__lte=e_date)
            except ValueError:
                pass

        if equipment_id:
            qs = qs.filter(equipment_id=equipment_id)

        if customer_id:
            qs = qs.filter(customer_id=customer_id)

        if status_filter == 'ACTIVE':
            qs = qs.filter(status=Rental.STATUS_ACTIVE)
        elif status_filter == 'RETURNED':
            qs = qs.filter(status=Rental.STATUS_RETURNED)
        elif status_filter == 'OVERDUE':
            qs = qs.filter(status=Rental.STATUS_ACTIVE, end_date__lt=today)

        if payment_method in ['CASH', 'CREDIT']:
            qs = qs.filter(payment_method=payment_method)

        rentals_list = []
        total_gross = Decimal('0')
        total_refunds = Decimal('0')
        total_penalties = Decimal('0')
        total_net_profit = Decimal('0')
        total_days = 0

        for r in qs.order_by('-start_date', '-id'):
            gross = r.total_amount or Decimal('0')
            refund = r.refund_amount or Decimal('0')
            penalty = r.penalty_amount or Decimal('0')
            net = gross - refund + penalty
            days = r.days_rented or 1
            is_overdue = (r.status == Rental.STATUS_ACTIVE and r.end_date and r.end_date < today)

            rentals_list.append({
                'rental': r,
                'gross': gross,
                'refund': refund,
                'penalty': penalty,
                'net_profit': net,
                'days': days,
                'is_overdue': is_overdue,
            })

            total_gross += gross
            total_refunds += refund
            total_penalties += penalty
            total_net_profit += net
            total_days += days

        context = {
            'title': 'تقرير المعدات المؤجرة التفصيلي',
            'rentals_list': rentals_list,
            'summary': {
                'count': len(rentals_list),
                'total_days': total_days,
                'total_gross': total_gross,
                'total_refunds': total_refunds,
                'total_penalties': total_penalties,
                'total_net_profit': total_net_profit,
            },
            'equipments': Equipment.objects.filter(is_active=True).order_by('name'),
            'customers': Partner.objects.filter(partner_type__in=['CUSTOMER', 'BOTH']).order_by('name'),
            'filters': {
                'start_date': start_date_str,
                'end_date': end_date_str,
                'equipment_id': equipment_id,
                'customer_id': customer_id,
                'status': status_filter,
                'payment_method': payment_method,
            }
        }
        return render(request, 'rentals/report_detailed_rentals.html', context)


@login_required
@custom_permission_required('rentals.view_rental')
def export_detailed_rentals_excel(request):
    import datetime

    today = timezone.localdate()
    start_date_str = request.GET.get('start_date', '').strip()
    end_date_str = request.GET.get('end_date', '').strip()
    equipment_id = request.GET.get('equipment_id', '').strip()
    customer_id = request.GET.get('customer_id', '').strip()
    status_filter = request.GET.get('status', '').strip()
    payment_method = request.GET.get('payment_method', '').strip()

    qs = scope_rentals(Rental.objects, request.user).select_related('equipment', 'customer', 'created_by')

    if start_date_str:
        try:
            s_date = datetime.datetime.strptime(start_date_str, '%Y-%m-%d').date()
            qs = qs.filter(start_date__gte=s_date)
        except ValueError:
            pass

    if end_date_str:
        try:
            e_date = datetime.datetime.strptime(end_date_str, '%Y-%m-%d').date()
            qs = qs.filter(start_date__lte=e_date)
        except ValueError:
            pass

    if equipment_id:
        qs = qs.filter(equipment_id=equipment_id)

    if customer_id:
        qs = qs.filter(customer_id=customer_id)

    if status_filter == 'ACTIVE':
        qs = qs.filter(status=Rental.STATUS_ACTIVE)
    elif status_filter == 'RETURNED':
        qs = qs.filter(status=Rental.STATUS_RETURNED)
    elif status_filter == 'OVERDUE':
        qs = qs.filter(status=Rental.STATUS_ACTIVE, end_date__lt=today)

    if payment_method in ['CASH', 'CREDIT']:
        qs = qs.filter(payment_method=payment_method)

    from apps.tenant.core.excel import build_workbook, excel_response
    rows = []
    tot = {'days': 0, 'gross': Decimal('0'), 'refund': Decimal('0'), 'penalty': Decimal('0'), 'net': Decimal('0')}
    for r in qs.order_by('-start_date', '-id'):
        gross = r.total_amount or Decimal('0')
        refund = r.refund_amount or Decimal('0')
        penalty = r.penalty_amount or Decimal('0')
        line = {'id': f"#{r.id}", 'equipment': r.equipment.name, 'code': r.equipment.code, 'customer': r.customer.name,
                'start': r.start_date, 'end': r.end_date, 'days': r.days_rented or 1, 'rate': r.daily_rate or 0,
                'gross': gross, 'refund': refund, 'penalty': penalty, 'net': gross - refund + penalty,
                'payment': "كاش" if r.payment_method == Rental.PAYMENT_CASH else "آجل",
                'status': ("متأخر (تجاوز الموعد)" if r.end_date and r.end_date < today else "نشط (مؤجرة)")
                          if r.status == Rental.STATUS_ACTIVE else "تم الإرجاع"}
        rows.append(line)
        for k in tot:
            tot[k] += line[k]
    columns = [("رقم العقد", 'id'), ("اسم المعدة", 'equipment'), ("كود المعدة", 'code'), ("اسم العميل", 'customer'),
               ("تاريخ البدء", 'start', 'date'), ("تاريخ العودة المتوقع", 'end', 'date'), ("عدد الأيام", 'days', 'int'),
               ("السعر اليومي", 'rate', 'money'), ("إجمالي المبلغ", 'gross', 'money'),
               ("المرتجع/المسترد", 'refund', 'money'), ("الغرامات/التلفيات", 'penalty', 'money'),
               ("صافي المكسب/الإيراد", 'net', 'money'), ("طريقة الدفع", 'payment'), ("حالة العقد", 'status')]
    period = ' — '.join(x for x in (f'من {start_date_str}' if start_date_str else '',
                                    f'إلى {end_date_str}' if end_date_str else '') if x)
    wb = build_workbook('تقرير المعدات المؤجرة التفصيلي', columns, rows, period=period,
                        notes=[f"تاريخ الاستخراج: {timezone.localtime().strftime('%Y-%m-%d %H:%M')}"],
                        totals=["الإجمالي الكلي", "", "", f"عدد العقود: {len(rows)}", None, None, tot['days'], None,
                                tot['gross'], tot['refund'], tot['penalty'], tot['net']],
                        sheet_name='تقرير المعدات المؤجرة', request=request)
    return excel_response(wb, f'Detailed_Rentals_Report_{today.strftime("%Y%m%d")}.xlsx')
