"""«التسويات» screens: settle / undo / change the amount of a link between a settling document (a receipt / payment
voucher, or a return without an invoice) and a credit invoice — only through allocation_services (allocate /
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
from .models import Voucher


def get_source(request, source_type, source_id):
    """The settling document, within the user's branches (404 otherwise)."""
    from .views import scope_vouchers
    if source_type == 'voucher':
        return get_object_or_404(scope_vouchers(Voucher.objects.all(), request.user), pk=source_id)
    if source_type == 'return':
        from apps.tenant.invoicing.models import Invoice
        from apps.tenant.invoicing.views import _scope_by_allowed_branches
        return get_object_or_404(_scope_by_allowed_branches(
            Invoice.objects.filter(invoice_type__in=list(svc.KIND_OF_RETURN), parent_invoice__isnull=True), request),
            pk=source_id)
    raise ValidationError('مستند مش معروف للتسوية.')


def source_url(source):
    if isinstance(source, Voucher):
        return reverse('accounting:voucher_detail', args=[source.pk])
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
    posted = getattr(source, 'status', '') == 'POSTED'
    return {'type': 'voucher' if isinstance(source, Voucher) else 'return', 'id': source.pk, 'kind': kind,
            'partner': partner, 'total': total, 'allocated': allocated, 'left': total - allocated, 'rows': rows,
            'locked': bool(is_date_locked(date)), 'posted': posted,
            'voucher_type': svc.VOUCHER_OF_KIND[kind], 'number': number}
