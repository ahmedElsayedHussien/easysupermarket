"""«التسويات» screens: settle / undo / change the amount of a link between a settling document (a receipt / payment
voucher, a cheque, or a return with an amount on account) and a credit invoice — only through allocation_services (allocate /
unallocate / set_allocation). Permission: «تعديل سند» (accounting.change_voucher); the documents are scoped to the
user's branches."""
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from apps.tenant.core.decorators import custom_permission_required

from . import allocation_services as svc
from .models import Cheque, Voucher


def get_source(request, source_type, source_id):
    """The settling document, within the user's branches (404 otherwise)."""
    from .views import scope_vouchers
    if source_type == 'voucher':
        return get_object_or_404(scope_vouchers(Voucher.objects.all(), request.user), pk=source_id)
    if source_type == 'cheque':
        cheques = Cheque.objects.all()
        allowed = _branch_ids(request)
        if allowed is not None:
            cheques = cheques.filter(treasury__branch_id__in=list(allowed))
        return get_object_or_404(cheques, pk=source_id)
    if source_type == 'return':
        from apps.tenant.invoicing.models import Invoice
        from apps.tenant.invoicing.views import _scope_by_allowed_branches
        return get_object_or_404(_scope_by_allowed_branches(
            Invoice.objects.filter(invoice_type__in=list(svc.KIND_OF_RETURN)), request), pk=source_id)
    raise ValidationError('مستند مش معروف للتسوية.')


def source_url(source):
    if isinstance(source, Voucher):
        return reverse('accounting:voucher_detail', args=[source.pk])
    if isinstance(source, Cheque):
        return reverse('accounting:cheque_detail', args=[source.pk])
    return reverse('invoicing:invoice_detail', args=[source.pk])


def _back(request, source):
    nxt = request.POST.get('next') or ''
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}):
        return redirect(nxt)
    return redirect(source_url(source))


def _amounts(post):
    out = {}
    for key, value in post.items():
        if key.startswith('alloc_') and key[6:].isdigit() and (value or '').strip():
            try:
                out[int(key[6:])] = Decimal(value)
            except (InvalidOperation, ValueError):
                raise ValidationError('مبلغ مش صحيح.')
    return out


def _run(request, fn, ok):
    try:
        fn()
        messages.success(request, ok)
    except PermissionDenied as e:
        messages.error(request, str(e) or 'مش مسموحلك.')
    except ValidationError as e:
        messages.error(request, ' '.join(e.messages))


@login_required
@custom_permission_required('accounting.change_voucher', redirect_url='core:main_screen')
@require_POST
def settle(request, source_type, source_id):
    """«سوّي»: alloc_<invoice id> = amount from the source's unallocated part."""
    source = get_source(request, source_type, source_id)
    confirm = bool(request.POST.get('confirm_closed'))

    def go():
        amounts = _amounts(request.POST)
        if not amounts:
            raise ValidationError('اكتب مبلغ على فاتورة واحدة على الأقل.')
        svc.allocate(source, amounts, request.user, confirm_closed=confirm)
    _run(request, go, 'اتسجّلت التسوية.')
    return _back(request, source)


@login_required
@custom_permission_required('accounting.change_voucher', redirect_url='core:main_screen')
@require_POST
def unsettle(request, source_type, source_id, invoice_id):
    """«فك»: all of the link (or ``amount`` of it), with the reason."""
    source = get_source(request, source_type, source_id)
    confirm = bool(request.POST.get('confirm_closed'))
    _run(request, lambda: svc.unallocate(source, invoice_id, request.POST.get('amount') or None, request.user,
                                         request.POST.get('reason', ''), confirm_closed=confirm),
         'اتفكّت التسوية.')
    return _back(request, source)


@login_required
@custom_permission_required('accounting.change_voucher', redirect_url='core:main_screen')
@require_POST
def change_settlement(request, source_type, source_id, invoice_id):
    """«تعديل المبلغ»: the link becomes ``amount`` (less = an undo with the reason)."""
    source = get_source(request, source_type, source_id)
    confirm = bool(request.POST.get('confirm_closed'))

    def go():
        try:
            new_amount = Decimal(request.POST.get('amount') or '')
        except (InvalidOperation, ValueError):
            raise ValidationError('مبلغ مش صحيح.')
        if new_amount < 0:
            raise ValidationError('المبلغ مينفعش يكون بالسالب.')
        svc.set_allocation(source, invoice_id, new_amount, request.user, request.POST.get('reason', ''),
                           confirm_closed=confirm)
    _run(request, go, 'اتعدّل مبلغ التسوية.')
    return _back(request, source)


def settle_context(source):
    """What the shared link component needs for a source page: its links (with «فك» / «تعديل المبلغ»), what is
    left to settle, the partner and kind for the open invoices, and whether its date is in a closed period."""
    from apps.tenant.core.settings_helpers import is_date_locked
    from apps.tenant.invoicing.models import Invoice
    try:
        kind, partner, total, date, number = svc._source_info(source)
    except ValidationError:
        return None
    live = svc.links(source)
    invoices = Invoice.objects.in_bulk(list(live))
    rows = [{'invoice': invoices[i], 'amount': a} for i, a in live.items()]
    rows.sort(key=lambda r: (r['invoice'].date, r['invoice'].pk))
    allocated = sum(live.values(), Decimal('0'))
    posted = isinstance(source, Cheque) or source.status == 'POSTED'      # _source_info takes live cheques only
    return {'type': svc.source_type(source), 'id': source.pk, 'kind': kind,
            'partner': partner, 'total': total, 'allocated': allocated, 'left': total - allocated, 'rows': rows,
            'locked': bool(is_date_locked(date)), 'posted': posted,
            'voucher_type': svc.VOUCHER_OF_KIND[kind], 'number': number}


def pending_summary(user=None, branch_ids=None):
    """(count, total) of the posted documents with an unallocated part — the dashboard card."""
    rows = svc.unallocated_sources(branch_ids=branch_ids)
    return len(rows), sum((d['unallocated'] for d in rows), Decimal('0'))


def _branch_ids(request):
    from apps.tenant.core.access import get_allowed_branch_ids, is_branch_restricted
    return get_allowed_branch_ids(request) if is_branch_restricted(request) else None


@login_required
@custom_permission_required('accounting.change_voucher', redirect_url='core:main_screen')
def pending_settlements(request):
    """«تسويات معلّقة»: every posted receipt / payment voucher, live cheque and return with an unallocated part — partner, document, date, what is left; oldest first; «سوّي» opens the document's link component.
    Filters: side, partner, rep, branch (within the user's branches)."""
    from django.shortcuts import render
    from apps.tenant.core.models import Branch
    from apps.tenant.invoicing.models import SalesRep
    from apps.tenant.partners.models import Partner
    allowed = _branch_ids(request)
    kind = request.GET.get('kind') if request.GET.get('kind') in svc.RETURN_OF else None
    branch = request.GET.get('branch') or ''
    branch_ids = allowed
    if branch.isdigit() and (allowed is None or int(branch) in allowed):
        branch_ids = [int(branch)]
    partner = request.GET.get('partner') or ''
    rep = request.GET.get('rep') or ''
    partner_ids = None
    if partner.isdigit():
        partner_ids = [int(partner)]
    elif rep.isdigit():
        partner_ids = list(Partner.objects.filter(sales_rep_id=int(rep)).values_list('pk', flat=True))
    rows = svc.unallocated_sources(kind, partner_ids=partner_ids, branch_ids=branch_ids)
    for d in rows:
        d['url'] = source_url(d['source']) + '#settleBox'
    branches = Branch.objects.filter(is_active=True)
    if allowed is not None:
        branches = branches.filter(pk__in=allowed)
    return render(request, 'accounting/pending_settlements.html', {
        'title': 'تسويات معلّقة', 'rows': rows, 'total': sum((d['unallocated'] for d in rows), Decimal('0')),
        'kind': kind or '', 'branch': branch, 'partner': partner, 'rep': rep, 'branches': branches,
        'reps': SalesRep.objects.all(),
        'partners': Partner.objects.filter(is_active=True).exclude(is_cash_customer=True).order_by('name'),
    })
