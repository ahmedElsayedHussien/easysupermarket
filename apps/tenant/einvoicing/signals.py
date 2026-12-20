from apps.tenant.invoicing.models import Invoice

from .models import EInvoiceLog

# Logs that never reached the Tax Authority: a cancelled invoice simply leaves the queue.
NOT_SENT = ('WAITING_APPROVAL', 'PENDING', 'SIGNED', 'ERROR', 'INVALID')


def create_einvoice_log(sender, instance, created=False, **kwargs):
    """
    Called explicitly by invoice_service.confirm_invoice / cancel_invoice (no signal).
    Queue documents for the Tax Authority and keep the queue in step with the invoice:
      - POSTED sales invoice with tax            -> invoice (I)
      - POSTED sales return of a queued invoice   -> credit note (C) referencing it
      - CANCELLED invoice                         -> dropped if not sent yet; one the ETA holds is never
                                                     cancelled in the program (refused before — a guard here)
    """
    from .models import TaxIntegrationSettings

    if instance.status == Invoice.CANCELLED:
        log = EInvoiceLog.objects.filter(invoice=instance).first()
        if log is None:
            return
        if log.status in EInvoiceLog.HELD_BY_ETA:
            raise RuntimeError(f'{instance.invoice_number}: اتلغت والضرائب لسه شايلاها ({log.status}) — '
                               + EInvoiceLog.HELD_MESSAGE)
        if log.status in NOT_SENT:
            log.delete()
        return

    if instance.status != Invoice.POSTED:
        return
    settings_obj = TaxIntegrationSettings.objects.first()
    from apps.tenant.core.modules import module_enabled
    if not (settings_obj and settings_obj.enable_einvoicing and module_enabled('einvoicing')):
        return

    from .models import excluded_from_eta
    if excluded_from_eta(instance):
        return                                    # a shortage invoice kept out of the e-invoice (setting)
    if instance.invoice_type in Invoice.ETA_INVOICE_TYPES:
        # Only invoices with taxes applied are sent (user rule).
        if getattr(instance, 'tax_amount', 0) > 0:
            EInvoiceLog.objects.get_or_create(invoice=instance)
    elif instance.invoice_type in Invoice.CREDIT_NOTE_TYPES and instance.parent_invoice_id:
        # A return of an invoice that went (or is going) to the ETA becomes a credit note.
        if EInvoiceLog.objects.filter(invoice_id=instance.parent_invoice_id).exists():
            EInvoiceLog.objects.get_or_create(invoice=instance)
