"""قفل يوم المندوب — the supervisor's screens: the days, one day (its figures, the van's count, the close) and the
printed sheet. Reps of the user's branch only; everything is done by rep_day."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date

from apps.tenant.core.access import allowed_branches, filter_by_branch
from apps.tenant.core.decorators import custom_permission_required
from apps.tenant.core.idempotency import idempotent_post, new_form_key

from . import rep_day as svc
from .models import Invoice, RepDay, RepDayEvent, SalesRep

PERM = 'invoicing.close_rep_day'
LATE = 'LATE'


def _days(request):
    return filter_by_branch(RepDay.objects.select_related(
        'rep__employee__user', 'rep__employee__branch', 'rep__treasury', 'rep__van_warehouse__branch',
        'rep__van_damaged_warehouse__branch', 'closed_by'), request, 'rep__employee__branch')


def _int(raw):
    return int(raw) if str(raw or '').isdigit() else None


@login_required
@custom_permission_required(PERM, redirect_url='core:main_screen')
def rep_days(request):
    """«يوميات المناديب»: the days by branch, rep, period and status, with an Excel export."""
    today = timezone.localdate()
    status = request.GET.get('status') or ''
    date_from = parse_date(request.GET.get('from') or '')
    date_to = parse_date(request.GET.get('to') or '')
    if status != LATE:                                        # a late day shows however old it is
        date_from, date_to = date_from or today.replace(day=1), date_to or today
    qs = _days(request)
    if date_from:
        qs = qs.filter(date__gte=date_from)
    if date_to:
        qs = qs.filter(date__lte=date_to)
    if status == LATE:
        qs = qs.filter(pk__in=svc.unclosed_days(today).values('pk'))
    elif status in dict(RepDay.STATUS_CHOICES):
        qs = qs.filter(status=status)
    rep_id, branch_id = _int(request.GET.get('rep')), _int(request.GET.get('branch'))
    if rep_id:
        qs = qs.filter(rep=rep_id)
    if branch_id:
        qs = qs.filter(rep__employee__branch=branch_id)
    qs = qs.annotate(after_n=Count('events', filter=Q(events__kind=RepDayEvent.AFTER_CLOSE))).order_by('-date', '-id')
    if request.GET.get('export') == 'excel':
        from apps.tenant.core.excel import build_workbook, excel_response
        rows = svc.list_rows(list(qs))
        columns = [('المندوب', lambda r: str(r['day'].rep)), ('الفرع', lambda r: str(r['day'].rep.employee.branch or '')),
                   ('التاريخ', lambda r: r['day'].date, 'date'), ('الحالة', lambda r: r['day'].get_status_display()),
                   ('المبيعات', 'sales', 'money'), ('نقدي', 'sales_cash', 'money'), ('آجل', 'sales_credit', 'money'),
                   ('المرتجعات', 'ret', 'money'), ('التحصيل', 'collected', 'money'), ('العجز', 'shortage', 'money'),
                   ('الزيادة', 'surplus', 'money'), ('رصيد النقدية', 'closing', 'money'),
                   ('تعديلات بعد القفل', lambda r: r['day'].after_n, 'int')]
        wb = build_workbook('يوميات المناديب', columns, rows, request=request,
                            period=f'من {date_from or "الأول"} إلى {date_to or today}')
        return excel_response(wb, f'rep_days_{date_to or today}.xlsx')
    page = Paginator(qs, 50).get_page(request.GET.get('page'))
    params = request.GET.copy()
    params.pop('page', None)
    reps = filter_by_branch(SalesRep.objects.select_related('employee__user'), request, 'employee__branch')
    return render(request, 'invoicing/rep_days.html', {
        'title': 'يوميات المناديب', 'rows': svc.list_rows(list(page)), 'page_obj': page, 'query': params.urlencode(),
        'date_from': date_from, 'date_to': date_to, 'status': status, 'today': today, 'rep_id': rep_id,
        'branch_id': branch_id, 'reps': reps, 'branches': allowed_branches(request),
        'statuses': RepDay.STATUS_CHOICES + [(LATE, 'فات تاريخه وماتقفلش')]})


def _counts(post):
    """{(source, product_id): {'actual', 'reason'}} from the count sheet's fields «actual_VAN_12» / «reason_VAN_12»."""
    out = {}
    for key in post:
        parts = key.split('_')
        if len(parts) == 3 and parts[0] == 'actual' and parts[1] in (svc.VAN, svc.DAMAGED) and parts[2].isdigit():
            out[(parts[1], int(parts[2]))] = {'actual': post.get(key), 'reason': post.get(f'reason_{parts[1]}_{parts[2]}')}
    return out


def _sheet(rep, typed=None, seen=None):
    """The count sheet for the page, by store; after a refused confirm: with what was typed, and the version it was
    typed against (so a movement since is still noticed)."""
    from apps.tenant.inventory.models import Product
    from .rep_shortage import SOURCES
    sheet, typed = svc.count_sheet(rep), typed or {}
    rows = sheet['rows']
    known = {(r['source'], r['product'].pk) for r in rows}
    extra = [k for k in typed if k not in known]
    products = Product.objects.in_bulk([pid for _, pid in extra])
    rows += [{'source': s, 'product': products[pid], 'system': svc.ZERO, 'extra': True} for s, pid in extra
             if pid in products]
    for r in rows:
        given = typed.get((r['source'], r['product'].pk)) or {}
        r['system_text'] = f'{r["system"].normalize():f}' if r['system'] else '0'
        r['actual'] = given.get('actual') if given else r['system_text']
        r['reason'] = given.get('reason') or ''
    return {'version': seen or sheet['version'], 'stores': [
        {'key': k, 'label': SOURCES[k], 'rows': [r for r in rows if r['source'] == k]} for k, _ in svc._stores(rep)]}


def _search(request):
    from apps.tenant.inventory.models import Product
    q = request.GET.get('product_q', '').strip()
    found = Product.objects.filter(Q(name__icontains=q) | Q(barcode=q), is_active=True).exclude(
        product_type__in=['SERVICE', 'SERIALIZED']).order_by('name')[:20] if len(q) > 1 else []
    return JsonResponse({'items': [{'id': p.pk, 'name': p.name, 'barcode': p.barcode or ''} for p in found]})


@login_required
@custom_permission_required(PERM, redirect_url='core:main_screen')
@idempotent_post
def rep_day_detail(request, pk):
    """«قفل يوم المندوب»: the day's figures, the count of the van against the books, and «تأكيد القفل»."""
    day = get_object_or_404(_days(request), pk=pk)
    if request.method == 'GET' and 'product_q' in request.GET:
        return _search(request)
    typed = seen = None
    if request.method == 'POST':
        action, reason = request.POST.get('action'), request.POST.get('reason', '')
        try:
            if action == 'end':
                svc.end_day(day.rep, day.date, request.user)
                messages.success(request, 'اليوم دخل في القفل — اجرد العربية وأكّد.')
            elif action == 'return_open':
                svc.return_to_open(day, request.user)
                messages.success(request, 'اليوم رجع مفتوح — المندوب يقدر يكمّل شغله.')
            elif action == 'close':
                typed, seen = _counts(request.POST), request.POST.get('version')
                svc.close_rep_day(day, typed, seen, request.user)
                messages.success(request, 'اليوم اتقفل.')
            elif action == 'cancel_surplus':
                svc.cancel_surplus(day, _int(request.POST.get('adjustment')), reason, request.user)
                messages.success(request, 'تسوية الزيادة اتلغت.')
            elif action == 'reopen':
                svc.reopen_day(day, reason, request.user)
                messages.success(request, 'اليوم اتفتح تاني.')
            return redirect('invoicing:rep_day_detail', pk=day.pk)
        except svc.StaleCount as e:
            messages.error(request, ' '.join(e.messages))
            return redirect('invoicing:rep_day_detail', pk=day.pk)             # a fresh count sheet
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
            if action != 'close':
                return redirect('invoicing:rep_day_detail', pk=day.pk)
            day = get_object_or_404(_days(request), pk=pk)                     # shown again with what was typed
    closed, closing = day.status == RepDay.CLOSED, day.status == RepDay.CLOSING
    events = list(day.events.select_related('invoice', 'adjustment', 'created_by').prefetch_related('adjustment__lines'))
    return render(request, 'invoicing/rep_day_detail.html', {
        'title': f'يوم المندوب {day}', 'day': day, 's': day.summary if closed else svc.day_summary(day.rep, day.date),
        'closed': closed, 'closing': closing, 'sheet': _sheet(day.rep, typed, seen) if closing else None,
        'reasons': svc.surplus_reasons() if closing else [], 'form_key': new_form_key(request),
        'diffs': [r for r in day.summary.get('count', []) if r['diff'] != '0'] if closed else [],
        'events': events, 'documents': [e for e in events if e.kind in (RepDayEvent.SHORTAGE_INVOICE,
                                                                        RepDayEvent.SURPLUS_ADJUSTMENT)],
        'live_documents': svc.live_documents(day) if closed else [],
        'after': [e for e in events if e.kind == RepDayEvent.AFTER_CLOSE], 'today': timezone.localdate()})


@login_required
@custom_permission_required(PERM, redirect_url='core:main_screen')
@idempotent_post
def rep_shortage_correct(request, pk):
    """«تصحيح فاتورة عجز»: part (or all) of a shortage invoice taken back, with a reason — the goods to the van, the
    rep's debt down. The day stays closed."""
    from apps.tenant.core import reasons
    from . import rep_shortage
    invoice = get_object_or_404(filter_by_branch(Invoice.objects.select_related(
        'sales_rep__employee__user', 'partner', 'warehouse'), request, 'sales_rep__employee__branch').filter(
        partner__is_rep_shortage=True, invoice_type=Invoice.SALE, status=Invoice.POSTED), pk=pk)
    day, typed = rep_shortage.shortage_day(invoice), {}
    if request.method == 'POST':
        typed = {int(k[4:]): v for k, v in request.POST.items() if k.startswith('qty_') and k[4:].isdigit() and v}
        try:
            reason = reasons.required(reasons.RETURN, request.POST.get('reason'), 'سبب التصحيح')
            back, lowered = rep_shortage.correct_shortage_invoice(invoice, typed, reason, request.user)
            said = f'اتعمل المرتجع {back.invoice_number} بمبلغ {back.total_amount:.2f}: البضاعة رجعت {invoice.warehouse.name}'
            if lowered['loan']:
                said += f'، ونزل {lowered["loan"]:.2f} من العجز المحمّل عليه'
            if lowered['credit']:
                said += (f'، و{lowered["credit"]:.2f} بقت رصيد للمندوب تحت الحساب (كان دافعها كاش): هتتخصم من أول '
                         'توريد بعده، أو اصرفها له من شاشة المندوب')
            messages.success(request, said + '.')
            if day is not None:
                return redirect('invoicing:rep_day_detail', pk=day.pk)
            return redirect('invoicing:rep_shortage_report')
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
    lines = list(invoice.lines.select_related('product', 'uom__uom').order_by('id'))
    for ln in lines:
        ln.left, ln.typed = ln.quantity - ln.returned_quantity, typed.get(ln.pk, '')
    return render(request, 'invoicing/rep_shortage_correct.html', {
        'title': f'تصحيح فاتورة العجز {invoice.invoice_number}', 'invoice': invoice, 'day': day,
        'lines': lines, 'reasons': rep_shortage.correction_reasons(), 'reason': request.POST.get('reason', ''),
        'done': invoice.return_invoices.filter(status=Invoice.POSTED).select_related('return_reason').order_by('id'),
        'form_key': new_form_key(request)})


@login_required
@custom_permission_required(PERM, redirect_url='core:main_screen')
@idempotent_post
def rep_credit_pay(request, pk):
    """«صرف رصيد المندوب تحت الحساب»: a payment voucher from a treasury of the user's branch, at most his balance."""
    from apps.tenant.accounting.forms import scoped_treasuries
    from . import rep_credit
    rep = get_object_or_404(filter_by_branch(SalesRep.objects.select_related('employee__user', 'treasury'), request,
                                             'employee__branch'), pk=pk)
    treasuries = scoped_treasuries(request.user)
    if request.method == 'POST':
        treasury_id = request.POST.get('treasury') or ''
        try:
            treasury = treasuries.filter(pk=int(treasury_id)).first() if treasury_id.isdigit() else None
            v = rep_credit.pay_out(rep, request.POST.get('amount'), treasury, request.user)
            messages.success(request, f'اتصرف {v.amount:.2f} للمندوب بسند الصرف {v.voucher_number}.')
            return redirect('invoicing:rep_detail', pk=rep.pk)
        except ValidationError as e:
            messages.error(request, ' '.join(e.messages))
    return render(request, 'invoicing/rep_credit_pay.html', {
        'title': f'صرف رصيد {rep} تحت الحساب', 'rep': rep, 'balance': rep_credit.balance(rep),
        'treasuries': treasuries, 'form_key': new_form_key(request)})


@login_required
@custom_permission_required(PERM, redirect_url='core:main_screen')
def rep_day_print(request, pk):
    """«ورقة اليوم»: a closed day on paper, signed by the rep and the supervisor."""
    from apps.tenant.core.company import company_profile
    from .rep_shortage import SOURCES
    day = get_object_or_404(_days(request), pk=pk)
    if day.status != RepDay.CLOSED:
        messages.error(request, 'ورقة اليوم بتطلع بعد القفل.')
        return redirect('invoicing:rep_day_detail', pk=day.pk)
    events = list(day.events.select_related('invoice', 'adjustment', 'created_by').prefetch_related('adjustment__lines'))
    last_close = max((e.pk for e in events if e.kind == RepDayEvent.CLOSED), default=0)
    count = day.summary.get('count', [])
    return render(request, 'invoicing/rep_day_print.html', {
        'day': day, 's': day.summary, 'company': company_profile(request),
        'stores': [{'label': label, 'rows': [r for r in count if r['source'] == k]} for k, label in SOURCES.items()],
        'documents': [e for e in events if e.kind in (RepDayEvent.SHORTAGE_INVOICE, RepDayEvent.SURPLUS_ADJUSTMENT)],
        'after': [e for e in events if e.kind == RepDayEvent.AFTER_CLOSE or e.kind == RepDayEvent.REOPENED
                  and e.pk < last_close]})
