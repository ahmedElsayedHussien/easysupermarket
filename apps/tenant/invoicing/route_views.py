"""تخصيص العملاء للمناديب وخط السير — the management screens (invoicing.manage_rep_routes)."""
from collections import defaultdict

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render

from apps.tenant.core.decorators import custom_permission_required
from apps.tenant.core.idempotency import idempotent_post

from . import route_services as svc
from .models import RouteStop
from .rep_views import _reps

PAGE = 300


def _err(request, e):
    messages.error(request, ' '.join(e.messages) if isinstance(e, ValidationError) else str(e))


@login_required
@custom_permission_required('invoicing.manage_rep_routes', redirect_url='core:main_screen')
@idempotent_post
def customer_assignment(request):
    """«تخصيص العملاء»: filter the customers, tick several and give them to a rep at once (transfer_customers);
    «اقتراح التخصيص» shows the rep who sold each unassigned customer the most in 90 days — applied only when ticked;
    «نقل كل عملاء مندوب» when a rep leaves."""
    reps = list(_reps(request).filter(is_active=True).order_by('employee__user__first_name', 'pk'))
    all_reps = {str(r.pk): r for r in _reps(request)}
    if request.method == 'POST':
        action = request.POST.get('action')
        try:
            if action == 'assign':
                target = request.POST.get('rep') or ''
                new_rep = None if target == 'none' else all_reps.get(target)
                if target != 'none' and new_rep is None:
                    raise ValidationError('اختار المندوب.')
                partners = list(svc.assignable_customers().filter(pk__in=request.POST.getlist('partner')))
                if not partners:
                    raise ValidationError('اختار عميل واحد على الأقل.')
                n = svc.transfer_customers(partners, new_rep, user=request.user)
                messages.success(request, f'اتخصص {n} عميل لـ {new_rep or "«من غير مندوب»"}.')
            elif action == 'apply_suggestions':
                by_rep = defaultdict(list)
                for pair in request.POST.getlist('apply'):
                    pid, _, rid = pair.partition(':')
                    if rid in all_reps:
                        by_rep[rid].append(pid)
                if not by_rep:
                    raise ValidationError('اختار اقتراح واحد على الأقل.')
                n = 0
                for rid, pids in by_rep.items():
                    partners = list(svc.assignable_customers().filter(pk__in=pids, sales_rep__isnull=True))
                    n += svc.transfer_customers(partners, all_reps[rid], user=request.user)
                messages.success(request, f'اتطبّق الاقتراح على {n} عميل.')
            elif action == 'move_all':
                old = all_reps.get(request.POST.get('from_rep') or '')
                new = all_reps.get(request.POST.get('to_rep') or '')
                if old is None or new is None:
                    raise ValidationError('اختار المندوب اللي ماشي والمندوب اللي هياخد عملاءه.')
                n = svc.transfer_all(old, new, user=request.user)
                messages.success(request, f'اتنقل {n} عميل من {old} لـ {new}.')
            else:
                raise ValidationError('عملية غير معروفة.')
        except ValidationError as e:
            _err(request, e)
        return redirect(request.get_full_path())

    rep_filter = request.GET.get('rep') or ''
    city = (request.GET.get('city') or '').strip()
    q = (request.GET.get('q') or '').strip()
    qs = svc.filter_customers(svc.assignable_customers(), rep=rep_filter, city=city, q=q)
    total = qs.count()
    rows = list(svc.assignment_rows(qs)[:PAGE])
    suggestions = {}
    if request.GET.get('suggest'):
        suggestions = svc.suggest_assignments([p for p in rows if p.sales_rep_id is None])
    for p in rows:
        p.suggestion = suggestions.get(p.pk)
    cities = (svc.assignable_customers().exclude(eta_region_city='').order_by('eta_region_city')
              .values_list('eta_region_city', flat=True).distinct())
    return render(request, 'invoicing/rep_customer_assignment.html', {
        'title': 'تخصيص العملاء للمناديب', 'rows': rows, 'total': total, 'reps': reps, 'cities': list(cities),
        'rep_filter': rep_filter, 'city': city, 'q': q, 'suggesting': bool(request.GET.get('suggest')),
        'has_suggestions': bool(suggestions), 'page': PAGE})


@login_required
@custom_permission_required('invoicing.manage_rep_routes', redirect_url='core:main_screen')
@idempotent_post
def rep_route(request, pk):
    """«خط السير» of one rep: the 7 days (السبت … الجمعة) with their customers in order; add, remove, move, set a
    position, copy a day; and his customers on no day."""
    rep = get_object_or_404(_reps(request), pk=pk)
    if request.method == 'POST':
        action = request.POST.get('action')
        try:
            stop = None
            if request.POST.get('stop'):
                stop = get_object_or_404(RouteStop, pk=request.POST.get('stop'), rep=rep)
            if action == 'add':
                from apps.tenant.partners.models import Partner
                partner = Partner.objects.filter(pk=request.POST.get('partner') or 0).first()
                if partner is None:
                    raise ValidationError('اختار العميل.')
                svc.add_stop(rep, partner, request.POST.get('weekday'))
            elif action == 'remove' and stop:
                svc.remove_stop(stop)
            elif action in ('up', 'down') and stop:
                svc.move_stop(stop, -1 if action == 'up' else 1)
            elif action == 'position' and stop:
                svc.set_position(stop, request.POST.get('position'))
            elif action == 'copy':
                n = svc.copy_day(rep, request.POST.get('from_weekday'), request.POST.get('to_weekday'))
                messages.success(request, f'اتنسخ {n} عميل.')
            else:
                raise ValidationError('عملية غير معروفة.')
        except ValidationError as e:
            _err(request, e)
        return redirect(request.get_full_path())
    from apps.tenant.partners.models import Partner
    return render(request, 'invoicing/rep_route.html', {
        'title': f'خط سير {rep}', 'rep': rep, 'days': svc.route_days(rep),
        'customers': Partner.objects.filter(sales_rep=rep, is_active=True).order_by('name'),
        'off_route': svc.customers_off_route(rep), 'weekdays': RouteStop.WEEKDAY_CHOICES})


def _visits_excel(data, date_from, date_to):
    import openpyxl
    from django.http import HttpResponse
    from openpyxl.styles import Font
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'الالتزام'
    ws.sheet_view.rightToLeft = True
    ws.append(['المندوب', 'المخطط', 'اتزار', 'اتباع', 'اتحصّل', 'بسبب', 'ما اتزارش', 'خارج الخط', 'الالتزام %'])
    for r in data:
        ws.append([str(r['rep']), r['planned'], r['visited'], r['sold'], r['collected'], r['reason'],
                   r['not_visited'], r['outside'], r['compliance']])
    missed = wb.create_sheet('ما اتزارش')
    missed.sheet_view.rightToLeft = True
    missed.append(['المندوب', 'اليوم', 'العميل'])
    reasons = wb.create_sheet('أسباب مفيش بيع')
    reasons.sheet_view.rightToLeft = True
    reasons.append(['المندوب', 'السبب', 'العدد'])
    for r in data:
        for m in r['missed']:
            missed.append([str(r['rep']), m['date'].isoformat(), m['partner'].name])
        for label, n in r['reasons']:
            reasons.append([str(r['rep']), label, n])
    for sheet in (ws, missed, reasons):
        for cell in sheet[1]:
            cell.font = Font(bold=True)
    resp = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp['Content-Disposition'] = f'attachment; filename="rep_visits_{date_from}_{date_to}.xlsx"'
    wb.save(resp)
    return resp


@login_required
@custom_permission_required('invoicing.view_rep_visits', redirect_url='core:main_screen')
def rep_visits_report(request):
    """تقرير التزام الزيارات: per rep between two dates (the user's branches), planned visits vs what happened, by
    route_services.rep_visits_report (status_of — the same rule as the rep's «زيارات النهارده»)."""
    import datetime
    from django.utils import timezone
    from django.utils.dateparse import parse_date
    today = timezone.localdate()
    date_to = min(parse_date(request.GET.get('to') or '') or today, today)      # the future is never planned
    date_from = parse_date(request.GET.get('from') or '') or (date_to - datetime.timedelta(days=6))
    date_from = min(date_from, date_to)
    reps_qs = _reps(request).filter(is_active=True).order_by('employee__user__first_name', 'pk')
    rep_filter = request.GET.get('rep') or ''
    if not rep_filter.isdigit():
        rep_filter = ''                                                          # junk is ignored, never a 500
    if rep_filter:
        reps_qs = reps_qs.filter(pk=rep_filter)
    try:
        data = svc.rep_visits_report(reps_qs, date_from, date_to)
    except ValidationError as e:
        _err(request, e)
        data = []
    if request.GET.get('export') == 'xlsx':
        return _visits_excel(data, date_from, date_to)
    return render(request, 'invoicing/rep_visits_report.html', {
        'title': 'التزام زيارات المناديب', 'rows': data, 'date_from': date_from, 'date_to': date_to,
        'rep_filter': rep_filter, 'reps': _reps(request).filter(is_active=True),
        'includes_today': date_from <= today <= date_to})
