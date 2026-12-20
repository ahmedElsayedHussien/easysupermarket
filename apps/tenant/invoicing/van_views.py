"""شاشات الإدارة لبيع المناديب: طلبات التحميل والتفريغ وتوريد النقدية (القواعد في van_services)."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render

from apps.tenant.core.access import filter_by_branch
from apps.tenant.core.decorators import custom_permission_required
from apps.tenant.inventory.models import Warehouse

from . import van_services as van
from .models import LoadingOrder, RepCashHandover, SalesRep, UnloadingOrder
from apps.tenant.core.idempotency import idempotent_post


def _scoped(qs, request):
    return filter_by_branch(qs, request, 'rep__employee__branch')


def _error(request, e):
    messages.error(request, ' '.join(e.messages) if isinstance(e, ValidationError) else str(e))


def _status_list(request, model, template, title, open_statuses, extra=None):
    status = request.GET.get('status') or 'OPEN'
    qs = _scoped(model.objects.select_related('rep__employee__user', 'from_warehouse', 'to_warehouse'), request)
    rep_id = request.GET.get('rep') or ''
    if rep_id.isdigit():
        qs = qs.filter(rep_id=int(rep_id))
    if status == 'OPEN':
        qs = qs.filter(status__in=open_statuses)
    elif status != 'ALL':
        qs = qs.filter(status=status)
    qs = qs.annotate(lines_count=Count('lines'), **(extra or {})).order_by('-date', '-id')
    page = Paginator(qs, 30).get_page(request.GET.get('page'))
    return render(request, template, {
        'title': title, 'orders': page, 'page_obj': page, 'status': status, 'rep_id': rep_id,
        'status_choices': model.STATUS_CHOICES,
        'reps': filter_by_branch(SalesRep.objects.select_related('employee__user'), request, 'employee__branch').filter(is_active=True),
    })


@login_required
@custom_permission_required('invoicing.view_loadingorder', redirect_url='core:main_screen')
def loading_list(request):
    return _status_list(request, LoadingOrder, 'invoicing/loading_list.html', 'طلبات التحميل',
                        [LoadingOrder.PENDING, LoadingOrder.APPROVED])


@login_required
@custom_permission_required('invoicing.view_loadingorder', redirect_url='core:main_screen')
def loading_detail(request, pk):
    order = get_object_or_404(_scoped(LoadingOrder.objects.select_related(
        'rep__employee__user', 'from_warehouse', 'to_warehouse', 'requested_by', 'approved_by', 'issued_by',
        'transfer'), request), pk=pk)
    if request.method == 'POST':
        action = request.POST.get('action')
        try:
            if action == 'approve' and request.user.has_perm('invoicing.approve_loadingorder'):
                van.approve_loading(order, {l.id: request.POST.get(f'qty_{l.id}', l.requested_qty)
                                            for l in order.lines.all()}, request.user)
                messages.success(request, f'اتعمد طلب التحميل {order.number}: اطبع إذن الصرف، سلّم البضاعة '
                                          'للمندوب، وبعدين دوس «صرف وترحيل للعربية».')
            elif action == 'issue' and request.user.has_perm('invoicing.issue_loadingorder'):
                order = van.issue_loading(order, request.user)
                messages.success(request, f'اتصرف الطلب واترحل على عربية المندوب ({order.transfer.number}).')
            elif action == 'cancel' and (request.user.has_perm('invoicing.approve_loadingorder')
                                         or request.user.has_perm('invoicing.issue_loadingorder')):
                van.cancel_loading(order, request.user)
                messages.success(request, 'اتلغى الطلب.')
            else:
                messages.error(request, 'عفواً، لا تملك الصلاحية.')
        except ValidationError as e:
            _error(request, e)
        return redirect('invoicing:loading_detail', pk=order.pk)
    lines = list(order.lines.select_related('product', 'uom__uom'))
    available = van.van_stock(order.from_warehouse, [l.product_id for l in lines], sellable=True)
    van_has = van.van_stock(order.to_warehouse, [l.product_id for l in lines])
    for l in lines:
        l.available = available.get(l.product_id) or 0
        l.in_van = van_has.get(l.product_id) or 0
        l.requested_base = l.requested_qty * l.conversion_factor
    return render(request, 'invoicing/loading_detail.html', {
        'title': f'طلب تحميل {order.number}', 'order': order, 'lines': lines,
        'can_approve': request.user.has_perm('invoicing.approve_loadingorder'),
        'can_issue': request.user.has_perm('invoicing.issue_loadingorder'),
    })


@login_required
@custom_permission_required('invoicing.view_loadingorder', redirect_url='core:main_screen')
def loading_print(request, pk):
    """إذن الصرف المطبوع: بيتطبع بعد الاعتماد ويتسلّم مع البضاعة (المندوب يوقّع بالاستلام)."""
    from apps.tenant.core.company import company_profile
    order = get_object_or_404(_scoped(LoadingOrder.objects.select_related(
        'rep__employee__user', 'from_warehouse', 'to_warehouse', 'approved_by', 'issued_by'), request), pk=pk)
    if order.status not in (LoadingOrder.APPROVED, LoadingOrder.ISSUED):
        messages.error(request, 'الطلب لازم يتعمد الأول قبل ما يتطبع.')
        return redirect('invoicing:loading_detail', pk=order.pk)
    lines = [l for l in order.lines.select_related('product', 'uom__uom') if (l.final_qty or 0) > 0]
    return render(request, 'invoicing/loading_print.html', {'order': order, 'lines': lines,
                                                            'company': company_profile(request)})


@login_required
@custom_permission_required('invoicing.view_unloadingorder', redirect_url='core:main_screen')
def unloading_list(request):
    from django.db.models import Sum
    return _status_list(request, UnloadingOrder, 'invoicing/unloading_list.html', 'طلبات التفريغ',
                        [UnloadingOrder.PENDING], extra={'shortage': Sum('lines__shortage_qty')})


@login_required
@custom_permission_required('invoicing.view_unloadingorder', redirect_url='core:main_screen')
def unloading_detail(request, pk):
    order = get_object_or_404(_scoped(UnloadingOrder.objects.select_related(
        'rep__employee__user', 'from_warehouse', 'to_warehouse', 'damaged_warehouse', 'requested_by',
        'received_by', 'transfer', 'damaged_transfer'), request), pk=pk)
    warehouses = filter_by_branch(Warehouse.objects.filter(is_active=True), request).exclude(
        pk=order.from_warehouse_id)
    if request.method == 'POST':
        action = request.POST.get('action')
        try:
            if not request.user.has_perm('invoicing.receive_unloadingorder'):
                messages.error(request, 'عفواً، لا تملك الصلاحية.')
            elif action == 'receive':
                dmg = request.POST.get('damaged_warehouse') or ''
                order = van.receive_unloading(
                    order, {l.id: (request.POST.get(f'sound_{l.id}', l.sound_qty),
                                   request.POST.get(f'damaged_{l.id}', l.damaged_qty)) for l in order.lines.all()},
                    request.user, damaged_warehouse=warehouses.filter(pk=dmg).first() if dmg.isdigit() else None)
                messages.success(request, f'اتستلم طلب التفريغ {order.number} واترحل.')
            elif action == 'cancel':
                van.cancel_unloading(order, request.user)
                messages.success(request, 'اتلغى الطلب.')
        except ValidationError as e:
            _error(request, e)
        return redirect('invoicing:unloading_detail', pk=order.pk)
    lines = list(order.lines.select_related('product'))
    in_van = van.van_stock(order.from_warehouse, [l.product_id for l in lines])
    damaged_from = order.damaged_from_warehouse or order.from_warehouse
    in_damaged = van.van_stock(damaged_from, [l.product_id for l in lines])
    for l in lines:
        l.in_van = in_van.get(l.product_id) or 0
        l.in_damaged = in_damaged.get(l.product_id) or 0
    # damaged goods need their own warehouse: offer the one used last time (never the sound goods' warehouse)
    last_damaged = (UnloadingOrder.objects.filter(status=UnloadingOrder.RECEIVED, damaged_warehouse__isnull=False)
                    .exclude(damaged_warehouse=order.to_warehouse_id)
                    .filter(damaged_warehouse__in=warehouses).order_by('-received_at', '-id')
                    .values_list('damaged_warehouse_id', flat=True).first())
    # a real damaged-goods warehouse — never a rep's «توالف العربية» (that is where damaged returns come FROM)
    van_stores = set(SalesRep.objects.exclude(van_damaged_warehouse=None).values_list('van_damaged_warehouse_id',
                                                                                     flat=True))
    return render(request, 'invoicing/unloading_detail.html', {
        'title': f'طلب تفريغ {order.number}', 'order': order, 'lines': lines, 'warehouses': warehouses,
        'damaged_warehouses': [w for w in warehouses if w.is_damaged and w.pk != order.to_warehouse_id
                               and w.pk not in van_stores],
        'last_damaged_warehouse_id': last_damaged, 'has_damaged': any(l.damaged_qty > 0 for l in lines),
        'can_receive': request.user.has_perm('invoicing.receive_unloadingorder'),
    })


@login_required
@custom_permission_required('invoicing.add_rep_shortage_invoice', redirect_url='core:main_screen')
def rep_shortage_invoice(request):
    """فاتورة عجز مندوب: the accountant sells what is missing from a van / its «توالف العربية» to «عجز مبيعات»."""
    from . import rep_shortage as rs
    reps = list(filter_by_branch(SalesRep.objects.select_related('employee__user', 'van_warehouse',
                                                                'van_damaged_warehouse', 'treasury'),
                                 request, 'employee__branch').filter(is_active=True).exclude(van_warehouse=None))
    rep = next((r for r in reps if str(r.pk) == (request.POST.get('rep') or request.GET.get('rep') or '')), None)
    source = request.POST.get('source') or request.GET.get('source') or rs.VAN
    if source not in rs.SOURCES:
        source = rs.VAN
    if request.method == 'POST' and rep is not None:
        rows = [{'product_id': pid, 'qty': q, 'price': pr} for pid, q, pr in zip(
            request.POST.getlist('product_id'), request.POST.getlist('qty'), request.POST.getlist('price'))]
        links = [int(x) for x in request.POST.getlist('settle') if str(x).isdigit()]
        try:
            inv = rs.create_shortage_invoice(rep, source, rows, request.user, unloading_line_ids=links)
            messages.success(request, f'اتعملت فاتورة العجز {inv.invoice_number} على «عجز مبيعات» — '
                                      f'{inv.total_amount:.2f} في خزنة المندوب لحد ما يورّدها.')
            return redirect('invoicing:invoice_detail', invoice_id=inv.id)
        except ValidationError as e:
            _error(request, e)
    rows, shortages = [], []
    if rep is not None:
        try:
            rows = rs.stock_rows(rep, source)
        except ValidationError as e:
            _error(request, e)
        if source == rs.VAN:                     # a count shortage stays in the van
            shortages = list(rs.open_shortages(rep))
    return render(request, 'invoicing/rep_shortage_invoice.html', {
        'title': 'فاتورة عجز مندوب', 'reps': reps, 'rep': rep, 'source': source, 'sources': rs.SOURCES,
        'rows': rows, 'shortages': shortages,
    })


@login_required
@custom_permission_required('invoicing.approve_vanconditionchange', redirect_url='core:main_screen')
def condition_changes(request):
    """«رجّعه للسليم» requests waiting for a supervisor, and the recent «سجّله تالف» / restores."""
    from .models import VanConditionChange
    if request.method == 'POST':
        change = get_object_or_404(_scoped(VanConditionChange.objects.all(), request), pk=request.POST.get('id') or 0)
        try:
            c = van.decide_restore(change, request.POST.get('action') == 'approve', request.user)
            messages.success(request, f'{"اتوافق على" if c.status == c.DONE else "اترفض"} رجوع "{c.product.name}" '
                                      f'({c.quantity.normalize():f}) للسليم.')
        except ValidationError as e:
            _error(request, e)
        return redirect('invoicing:van_condition_changes')
    qs = _scoped(VanConditionChange.objects.select_related('rep__employee__user', 'product', 'requested_by',
                                                           'decided_by', 'transfer'), request)
    return render(request, 'invoicing/van_condition_changes.html', {
        'title': 'تالف / سليم في عربيات المناديب',
        'pending': qs.filter(status=VanConditionChange.PENDING),
        'recent': qs.exclude(status=VanConditionChange.PENDING)[:50],
    })


@login_required
@custom_permission_required('invoicing.view_repcashhandover', redirect_url='core:main_screen')
@idempotent_post
def handover_list(request):
    from apps.tenant.accounting.models import Treasury
    from apps.tenant.accounting.money_access import scoped_banks
    from apps.tenant.core.modules import module_enabled
    reps = list(filter_by_branch(SalesRep.objects.select_related('employee__user', 'treasury__account'), request,
                                 'employee__branch')
                .filter(is_active=True).exclude(treasury=None))
    if request.method == 'POST':
        if not request.user.has_perm('invoicing.add_repcashhandover'):
            messages.error(request, 'عفواً، لا تملك صلاحية استلام التوريد.')
            return redirect('invoicing:handover_list')
        rep = next((r for r in reps if str(r.pk) == request.POST.get('rep')), None)
        dest = request.POST.get('destination') or ''
        treasury = bank = None
        if dest.startswith('t:') and dest[2:].isdigit():
            treasury = filter_by_branch(Treasury.objects.all(), request).filter(pk=int(dest[2:])).first()
        elif dest.startswith('b:') and dest[2:].isdigit():
            bank = scoped_banks(request.user).filter(pk=int(dest[2:])).first()
        inter = None
        if dest.startswith('i:') and dest[2:].isdigit():
            from apps.tenant.accounting.models import IntermediaryCompany
            inter = IntermediaryCompany.objects.filter(pk=int(dest[2:]), is_active=True).first()
        try:
            if rep is None:
                raise ValidationError('اختار المندوب.')
            h = van.post_handover(rep, request.POST.get('amount'), request.user, treasury=treasury, bank_account=bank,
                                  charge_shortage=bool(request.POST.get('charge_shortage')),
                                  notes=request.POST.get('notes', ''), intermediary=inter,
                                  reference=request.POST.get('reference', ''))
            msg = f'اتسجل التوريد {h.number}: {h.amount:.2f}'
            if h.credit_used:
                msg += f' — واتخصم {h.credit_used:.2f} رصيده تحت الحساب (فضلوا معاه)'
            if h.shortage_charged:
                msg += f' — وعجز {h.shortage_charged:.2f} اتحمّل على المندوب (هيتخصم من مرتبه)'
            messages.success(request, msg + '.')
        except ValidationError as e:
            _error(request, e)
        return redirect('invoicing:handover_list')
    cash = van.cash_balances(reps)
    from . import rep_credit
    balances = []
    for r in reps:
        box, credit = cash.get(r.id, van.ZERO), rep_credit.balance(r)
        balances.append({'rep': r, 'balance': box, 'credit': credit, 'due': box - min(credit, max(box, van.ZERO))})
    qs = _scoped(RepCashHandover.objects.select_related('rep__employee__user', 'treasury', 'bank_account', 'intermediary',
                                                        'created_by', 'journal_entry'), request)
    rep_id = request.GET.get('rep') or ''
    if rep_id.isdigit():
        qs = qs.filter(rep_id=int(rep_id))
    page = Paginator(qs.order_by('-date', '-id'), 30).get_page(request.GET.get('page'))
    rep_treasuries = [r.treasury_id for r in reps]
    return render(request, 'invoicing/rep_handovers.html', {
        'title': 'توريدات المناديب', 'balances': balances, 'handovers': page, 'page_obj': page, 'rep_id': rep_id,
        'treasuries': filter_by_branch(Treasury.objects.all(), request).exclude(
            Q(pk__in=rep_treasuries) | Q(sales_reps__isnull=False)).distinct(),
        'banks': scoped_banks(request.user),
        'intermediaries': __import__('apps.tenant.accounting.models', fromlist=['IntermediaryCompany'])
        .IntermediaryCompany.objects.filter(is_active=True) if module_enabled('intermediaries') else [],
        'can_add': request.user.has_perm('invoicing.add_repcashhandover'),
    })
