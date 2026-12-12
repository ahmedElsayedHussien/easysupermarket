"""«إيقاف» a customer / supplier — by hand only (nothing suspends a partner by itself, lateness neither).

A suspended customer: no sale invoice (cash or credit) from any path; a suspended supplier: no purchase invoice.
Receipts / payments, returns, settlements and statements go on. The check is in the posting gate
(services.invoice_service._confirm_invoice_core) — one place for the office, the POS, the rep app, the quotation
conversion and the API. Suspending needs partners.suspend_partner and a reason; both ways are in the audit log."""
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

PERM = 'partners.suspend_partner'


def _is_cash_partner(partner):
    from apps.tenant.partners.models import is_generic_cash_partner
    return bool(partner.is_cash_customer or is_generic_cash_partner(partner))


def suspend(partner, user, reason):
    from apps.tenant.core.audit import _write
    from apps.tenant.partners.models import Partner
    reason = (reason or '').strip()
    if user is None or not user.has_perm(PERM):
        raise PermissionDenied('إيقاف العميل / المورد محتاج صلاحية «إيقاف عميل / مورد».')
    if not reason:
        raise ValidationError('اكتب سبب الإيقاف.')
    if _is_cash_partner(partner):
        raise ValidationError('العميل النقدي مينفعش يتوقف.')
    with transaction.atomic():
        Partner.objects.filter(pk=partner.pk).update(is_suspended=True, suspended_reason=reason[:255],
                                                     suspended_by=user, suspended_at=timezone.now())
        _write('UPDATE', partner, changes={'إيقاف': ['', reason]}, user=user)
    partner.refresh_from_db()
    return partner


def unsuspend(partner, user):
    from apps.tenant.core.audit import _write
    from apps.tenant.partners.models import Partner
    if user is None or not user.has_perm(PERM):
        raise PermissionDenied('إلغاء الإيقاف محتاج صلاحية «إيقاف عميل / مورد».')
    if not partner.is_suspended:
        return partner
    with transaction.atomic():
        old = partner.suspended_reason
        Partner.objects.filter(pk=partner.pk).update(is_suspended=False, suspended_reason='', suspended_by=None,
                                                     suspended_at=None)
        _write('UPDATE', partner, changes={'إيقاف': [old, 'اتلغى الإيقاف']}, user=user)
    partner.refresh_from_db()
    return partner


def suspended_message(partner, kind='SALE'):
    who = 'المورد' if kind == 'PURCHASE' else 'العميل'
    card = 'كارت المورد' if kind == 'PURCHASE' else 'كارت العميل'
    return f'{who} موقوف: {partner.suspended_reason} — إلغاء الإيقاف من {card}'


def check_not_suspended(invoice):
    """The posting gate: a sale to a suspended customer / a purchase from a suspended supplier is refused (the
    partner's row read fresh, so a suspension a minute ago counts)."""
    from apps.tenant.partners.models import Partner
    if invoice.invoice_type not in ('SALE', 'PURCHASE') or not invoice.partner_id:
        return
    p = Partner.objects.filter(pk=invoice.partner_id).only('is_suspended', 'suspended_reason').first()
    if p is not None and p.is_suspended:
        raise ValidationError(suspended_message(p, invoice.invoice_type))
