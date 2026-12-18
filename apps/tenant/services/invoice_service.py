"""
Invoice Service
===============
Master coordinator for invoice confirmation.

confirm_invoice() is the single entry point that:
  1. Validates the invoice is in DRAFT status
  2. For SALE: runs FIFO consumption and calculates COGS per line
  3. For PURCHASE: creates FIFO inventory batches for each line
  4. Posts the corresponding accounting journal entry
  5. Updates the invoice to POSTED status

Everything runs inside a single @transaction.atomic block.
If any step fails, ALL changes are rolled back.
"""
from django.db import transaction
from django.core.exceptions import ValidationError
from decimal import Decimal
from typing import Optional, List, Dict, Any
import logging
from apps.tenant.core.money import unit
from apps.tenant.inventory.cost import cost_of


logger = logging.getLogger(__name__)


@transaction.atomic
def check_rep_cash_box(invoice, treasury_id):
    """A sales rep's cash box is used only by that rep's own sales / sales returns (never POS shifts,
    purchases or anyone else's invoice)."""
    from apps.tenant.accounting.models import is_rep_cash_box
    if not is_rep_cash_box(treasury_id):
        return
    rep = invoice.sales_rep if invoice.sales_rep_id else None
    if (rep is None or rep.treasury_id != int(treasury_id) or invoice.pos_session_id
            or invoice.invoice_type not in ('SALE', 'RETURN_SALE')):
        raise ValueError('دي خزنة مندوب — بتتحرك بس من مبيعات المندوب وتحصيلاته وتوريده. اختار خزنة تانية.')


def _confirm_invoice_core(invoice_id: int, user=None):
    """
    Confirms/posts a DRAFT invoice, triggering all financial and inventory effects.

    Processing logic by invoice type:

    SALE:
      - Validates all products have sufficient stock in the invoice's warehouse
      - Runs FIFO engine to consume stock (oldest batches first)
      - Calculates actual COGS per line from FIFO consumption data
      - Creates journal entry: Dr Cash/A/R  Cr Revenue + VAT + COGS entry
      - Updates invoice.status = POSTED

    PURCHASE:
      - For each line, creates a new InventoryBatch (FIFO in)
      - Creates journal entry: Dr Inventory  Cr Cash/A/P
      - Updates invoice.status = POSTED

    RETURN_SALE:
      - Re-adds consumed stock back to inventory
      - Reverses the original journal entry

    RETURN_PURCHASE:
      - Removes stock from inventory
      - Reverses the original purchase journal entry

    Args:
        invoice_id: Primary key of the Invoice to confirm
        user: who posts it, where the path lets him pass the customer's credit limit with the permission

    Returns:
        The confirmed Invoice instance (status=POSTED)

    Raises:
        ValueError: If the invoice is not in DRAFT status
        ValueError: If stock is insufficient (for SALE)
        ValidationError: If required accounts are missing
    """
    from apps.tenant.invoicing.models import Invoice, InvoiceLine
    from apps.tenant.services.fifo_engine import consume_fifo_batches, add_inventory_batch
    from apps.tenant.services.journal_service import post_sale_invoice, post_purchase_invoice

    # --- Fetch and lock the invoice ---
    try:
        invoice = Invoice.objects.select_for_update(of=('self',)).get(id=invoice_id)
    except Invoice.DoesNotExist:
        raise ValueError(f'الفاتورة رقم {invoice_id} غير موجودة.')

    # --- Validate status ---
    if invoice.status != Invoice.DRAFT:
        raise ValueError(
            f'لا يمكن ترحيل الفاتورة "{invoice.invoice_number}" '
            f'لأنها في حالة "{invoice.get_status_display()}" وليست مسودة.'
        )
    # «إيقاف» (partners.suspension): no sale to a suspended customer, no purchase from a suspended supplier
    from apps.tenant.partners.suspension import check_not_suspended
    check_not_suspended(invoice)
    check_rep_cash_box(invoice, invoice.treasury_id)
    if invoice.invoice_type == Invoice.PURCHASE:
        _check_expiry_dates(invoice)
    fill_due_date(invoice)

    # --- Validate lines exist ---
    from apps.tenant.services.fifo_engine import lock_order
    # product-id order = the same lock order for every document (no dead-lock between two postings)
    lines = lock_order(list(invoice.lines.select_related('product', 'uom', 'original_line', 'original_line__uom').all()))
    if not lines:
        raise ValueError(
            f'الفاتورة "{invoice.invoice_number}" لا تحتوي على بنود.'
        )

    # أسباب الحركات — the one gate: a sale return says why; a sale line discounted above the setting says why
    from apps.tenant.core import reasons
    if invoice.invoice_type == Invoice.RETURN_SALE:
        reasons.check(reasons.RETURN, invoice.return_reason, f'المرتجع {invoice.invoice_number}')
    elif invoice.invoice_type == Invoice.SALE:
        above = reasons.discount_threshold()
        for line in lines:
            if not line.is_bonus and reasons.discount_needs_reason(reasons.line_discount_pct(line), above):
                reasons.check(reasons.DISCOUNT, line.discount_reason,
                              f'خصم "{line.product.name}" {reasons.line_discount_pct(line):.2f}%')

    # البونص: a sale's bonus lines are checked against what it earns (rep app / office only); returns of a bonus, or
    # from an invoice carrying one, wait for the bonus returns
    from apps.tenant.invoicing.bonus import check_bonus_lines, check_bonus_returns
    if invoice.invoice_type == Invoice.SALE:
        check_bonus_lines(invoice, lines)
    elif invoice.invoice_type == Invoice.RETURN_SALE:
        check_bonus_returns(invoice, lines)

    # -------------------------------------------------------------------------
    # SALE and RETURN_PURCHASE invoice processing (Stock OUT)
    # -------------------------------------------------------------------------
    if invoice.invoice_type == Invoice.SALE and invoice.sales_rep_id:
        # حد الآجل للمندوب: any sale of a rep (his van, the shop, an ordinary invoice) with a credit part;
        # the rep's row is locked here, in this transaction
        from apps.tenant.invoicing.rep_services import check_rep_credit, credit_part
        check_rep_credit(invoice.sales_rep, credit_part(invoice))
    if invoice.invoice_type == Invoice.SALE:
        # حد ائتمان العميل: every sale with a credit part, whatever the screen — the customer's row is locked here,
        # after the rep's (one order everywhere); ``user`` may override it with the permission, logged
        from apps.tenant.invoicing.credit_control import check_credit_limit
        from apps.tenant.invoicing.rep_services import credit_part
        check_credit_limit(invoice.partner, credit_part(invoice), user=user, invoice=invoice)
    if invoice.invoice_type in (Invoice.SALE, Invoice.RETURN_PURCHASE):
        _process_sale_invoice(invoice, lines)

    # -------------------------------------------------------------------------
    # PURCHASE and RETURN_SALE invoice processing (Stock IN)
    # -------------------------------------------------------------------------
    elif invoice.invoice_type in (Invoice.PURCHASE, Invoice.RETURN_SALE):
        _process_purchase_invoice(invoice, lines)

    else:
        raise ValueError(f'نوع فاتورة غير معروف: {invoice.invoice_type}')

    if invoice.parent_invoice_id:
        # what this return closes on its own invoice; its excess goes on account
        from apps.tenant.accounting.allocation_services import close_on_parent
        close_on_parent(invoice)

    logger.info(
        f'Invoice confirmed: {invoice.invoice_number} '
        f'(type={invoice.invoice_type}, total={invoice.total_amount})'
    )
    return invoice


class ClosedShiftInvoiceError(ValidationError):
    """Cancelling / re-paying an invoice of a closed shift — with the way out: a return from the invoice."""

    def __init__(self, message, return_url):
        super().__init__(message)
        self.return_url = return_url


def invoice_return_url(invoice):
    from django.urls import reverse
    return reverse('invoicing:invoice_detail', kwargs={'invoice_id': invoice.pk}) + '?return=1'


def _ensure_shift_open(invoice, action_label):
    """A posted invoice of a CLOSED cashier shift is never cancelled / re-paid, not even by an admin: the
    drawer was counted against it. The way out is a RETURN from the invoice — booked on today's open shift,
    so the closed shift's report never changes. (A wrong payment method has its own correction screen.)"""
    if invoice.status == 'POSTED' and invoice.pos_session_id:
        from apps.tenant.invoicing.models import POSSession
        if invoice.pos_session.status == POSSession.CLOSED:
            raise ClosedShiftInvoiceError(
                f'مينفعش {action_label} الفاتورة {invoice.invoice_number}: وردية الكاشير بتاعتها (#{invoice.pos_session_id}) '
                'اتقفلت واتجرد درجها. لو العميل رجّع البضاعة اعمل «مرتجع من الفاتورة» — بيتسجّل على الوردية '
                'المفتوحة دلوقتي ومش بيغيّر تقرير الوردية القديمة.',
                invoice_return_url(invoice))


def _serial_movement(serial, warehouse, movement_type, reference, notes=''):
    """One unit of a serial-tracked product moving: the stock card sees it like any other item."""
    from apps.tenant.inventory.models import StockMovement
    if warehouse is None:
        return
    StockMovement.objects.create(product_id=serial.product_id, warehouse=warehouse, batch=None,
                                 movement_type=movement_type, quantity=Decimal('1'),
                                 unit_cost=serial.actual_cost or Decimal('0'), reference=(reference or '')[:100],
                                 notes=notes or f'سيريال {serial.serial_number}')


def _process_sale_invoice(invoice, lines):
    """
    Internal handler for SALE invoice confirmation.
    """
    from apps.tenant.services.fifo_engine import _negative_stock_allowed, consume_fifo_batches
    from apps.tenant.services.journal_service import post_sale_invoice
    from apps.tenant.invoicing.models import Invoice

    from apps.tenant.inventory.models import SerialItem

    total_cogs = Decimal('0')
    used_serials = set()
    if invoice.is_scrap_sale and not getattr(invoice.warehouse, 'is_damaged', False):
        raise ValidationError('«بيع تالف / خردة» من مخزن تالف بس.')
    if getattr(invoice.warehouse, 'is_damaged', False) and invoice.invoice_type == Invoice.SALE:
        # the exceptions: a scrap sale («بيع تالف / خردة»), a rep's shortage invoice («عجز مبيعات») on HIS
        # «توالف العربية»; a purchase return may take damaged goods back to the supplier
        from apps.tenant.invoicing.models import SalesRep
        shortage = (invoice.partner_id and invoice.partner.is_rep_shortage
                    and SalesRep.objects.filter(van_damaged_warehouse_id=invoice.warehouse_id).exists())
        if not shortage and not invoice.is_scrap_sale:
            raise ValidationError(f'مينفعش البيع من مخزن التوالف "{invoice.warehouse.name}" — '
                                  'إلا «بيع تالف / خردة».')

    from apps.tenant.inventory.availability import available_map as stock_available, global_negative_stock_allowed
    from apps.tenant.inventory.availability import negative_allowed
    allow_negative_global = global_negative_stock_allowed()

    # --- Pre-validate all stock before consuming anything ---
    # (inventory.availability: every line's product in a few queries; quantities of the same product on several
    #  lines are added together before comparing; expired batches count only where they may be sold)
    sell_expired = invoice.invoice_type == Invoice.RETURN_PURCHASE or _may_sell_expired(invoice)
    available_map = stock_available([line.product for line in lines], invoice.warehouse,
                                    exclude_expired=not sell_expired)
    needed = {}
    for line in lines:
        if line.product.product_type == 'SERVICE':
            continue  # Services have no stock limits
        base_quantity = line.base_quantity
        needed[line.product_id] = needed.get(line.product_id, Decimal('0')) + base_quantity
        base_quantity = needed[line.product_id]
        available = available_map.get(line.product_id, Decimal('0'))
        if available < base_quantity and not negative_allowed(line.product, allow_negative_global):
            from apps.tenant.inventory.availability import available_qty
            expired = (Decimal('0') if sell_expired else
                       available_qty(line.product, invoice.warehouse, exclude_expired=False) - available)
            extra = (f' — ومنه {expired.normalize():f} منتهي الصلاحية مينفعش يتباع '
                     '(اعمله تسوية هالك، أو محتاج صلاحية «بيع دفعات منتهية»)') if expired > 0 else ''
            raise ValueError(
                f'المخزون غير كافٍ للمنتج "{line.product.name}". '
                f'المتاح: {available}, المطلوب: {base_quantity}{extra}'
            )

    # --- Consume stock FIFO and calculate COGS ---
    for line in lines:
        if line.product.product_type == 'SERVICE':
            line.cogs_amount = Decimal('0')
            line.save(update_fields=['cogs_amount'])
            continue

        if line.product.product_type == 'SERIALIZED':
            if not line.serial_item_id:
                raise ValueError(f'يجب تحديد السيريال للمنتج "{line.product.name}"')
            # Lock and validate: same product, still in stock, in this invoice's warehouse
            serial = SerialItem.objects.select_for_update(of=('self',)).filter(id=line.serial_item_id).first()
            if (
                serial is None
                or serial.product_id != line.product_id
                or serial.is_sold
                or serial.warehouse_id != invoice.warehouse_id
            ):
                raise ValueError(
                    f'السيريال المحدد للمنتج "{line.product.name}" غير متاح في المستودع '
                    f'"{invoice.warehouse.name}" (مباع مسبقاً أو يخص منتجاً/مستودعاً آخر).'
                )
            if line.quantity != 1:
                raise ValueError(f'المنتج "{line.product.name}" مسلسل؛ كمية السطر يجب أن تكون 1.')
            if serial.id in used_serials:
                raise ValueError(f'السيريال نفسه مكرر في الفاتورة للمنتج "{line.product.name}".')
            used_serials.add(serial.id)

            if invoice.invoice_type == Invoice.RETURN_PURCHASE:
                serial.is_returned = True
                serial.warehouse = None
            else:
                serial.is_sold = True
                serial.warehouse = None

            serial.save()
            _serial_movement(serial, invoice.warehouse,
                             'RETURN_OUT' if invoice.invoice_type == Invoice.RETURN_PURCHASE else 'OUT',
                             invoice.invoice_number)
            line.serial_item = serial
            line.cogs_amount = serial.actual_cost
            line.stock_warehouse = invoice.warehouse
            line.save(update_fields=['cogs_amount', 'stock_warehouse'])
            total_cogs += line.cogs_amount
            continue

        base_quantity = line.base_quantity
        is_return_purchase = (invoice.invoice_type == Invoice.RETURN_PURCHASE)
        notes_text = f'مرتجع مشتريات - فاتورة {invoice.invoice_number}' if is_return_purchase else f'بيع - فاتورة {invoice.invoice_number}'
        m_type = 'RETURN_OUT' if is_return_purchase else ('SCRAP_OUT' if invoice.is_scrap_sale else 'OUT')
        consumptions = []
        if is_return_purchase and getattr(line, 'original_line_id', None):
            # Return the goods from the batch(es) received by the original purchase line first
            consumptions, base_quantity = _consume_from_source_batches(
                line.product, invoice.warehouse, line.original_line, base_quantity,
                reference=invoice.invoice_number, notes=notes_text, movement_type=m_type,
            )
        if base_quantity > Decimal('0'):
            consumptions += consume_fifo_batches(
                product=line.product,
                warehouse=invoice.warehouse,
                quantity_needed=base_quantity,
                reference=invoice.invoice_number,
                notes=notes_text,
                movement_type=m_type,
                allow_negative=_negative_stock_allowed(line.product, allow_negative_global),
                # a SALE never takes expired batches unless the seller is allowed to
                skip_expired=(not is_return_purchase and not _may_sell_expired(invoice)),
            )

        # Sum COGS from all consumed batches for this line
        line_cogs = sum(c['total_cost'] for c in consumptions)
        line.cogs_amount = unit(Decimal(str(line_cogs)))
        line.stock_warehouse = invoice.warehouse
        line.save(update_fields=['cogs_amount', 'stock_warehouse'])
        total_cogs += line.cogs_amount

    # --- Recalculate invoice totals (in case they drifted) ---
    invoice.recalculate_totals()

    # --- Create and post journal entry ---
    if invoice.invoice_type == Invoice.RETURN_PURCHASE:
        from apps.tenant.services.journal_service import post_purchase_invoice
        journal_entry = post_purchase_invoice(invoice)
    else:
        journal_entry = post_sale_invoice(invoice)

    # --- Update invoice status ---
    invoice.journal_entry = journal_entry
    invoice.status = Invoice.POSTED
    invoice.save(update_fields=['journal_entry', 'status', 'updated_at'])


def _consume_from_source_batches(product, warehouse, original_line, quantity, reference='', notes='', movement_type='RETURN_OUT'):
    """
    Consumes up to `quantity` from the batches created by `original_line` (the purchase
    line being returned). Returns (consumptions, quantity_still_needed).
    """
    from apps.tenant.inventory.models import InventoryBatch, StockMovement

    batches = list(
        InventoryBatch.objects.select_for_update(of=('self',)).filter(
            source_invoice_line=original_line,
            product=product,
            warehouse=warehouse,
            quantity_remaining__gt=Decimal('0'),
        ).order_by('created_at', 'id')
    )
    consumptions = []
    remaining = quantity
    for b in batches:
        if remaining <= Decimal('0'):
            break
        take = min(b.quantity_remaining, remaining)
        b.quantity_remaining -= take
        b.save(update_fields=['quantity_remaining', 'updated_at'])
        StockMovement.objects.create(
            product=product,
            warehouse=warehouse,
            batch=b,
            movement_type=movement_type,
            quantity=take,
            unit_cost=b.unit_cost,
            reference=reference,
            notes=notes or f'مرتجع من الدفعة الأصلية #{b.id}',
        )
        consumptions.append({
            'batch': b,
            'quantity_consumed': take,
            'unit_cost': b.unit_cost,
            'total_cost': unit(take * b.unit_cost),
        })
        remaining -= take
    return consumptions, remaining


def _damaged_return_warehouse(invoice, line):
    """Where a damaged customer-return line goes: a rep's return on his van -> his «توالف العربية»; any other
    return -> the branch's damaged-goods warehouse. Never silently back into the sellable warehouse."""
    rep = getattr(invoice, 'sales_rep', None)
    if rep is not None and rep.van_warehouse_id and rep.van_warehouse_id == invoice.warehouse_id:
        if not rep.van_damaged_warehouse_id:
            raise ValidationError(f'سطر "{line.product.name}" مرتجع تالف ومفيش «توالف عربية» يدخل فيها.')
        return rep.van_damaged_warehouse
    from apps.tenant.inventory.models import branch_damaged_warehouse
    warehouse = branch_damaged_warehouse(invoice.branch_id)
    if warehouse is None:
        raise ValidationError(f'سطر "{line.product.name}" مرتجع تالف والفرع مالوش مخزن توالف — '
                              'اعمل مخزن للفرع وعلّمه «مخزن توالف» الأول.')
    return warehouse


def _serial_return_warehouse_id(invoice, line):
    """The warehouse a returned serial was put in: the one its RETURN_IN movement of this return names (the
    damaged-goods warehouse for a damaged line — even if the branch's default changed since). The line keeps it
    (stock_warehouse); lines confirmed before that field existed are looked up from the movement."""
    if line.stock_warehouse_id:
        return line.stock_warehouse_id
    from apps.tenant.inventory.models import StockMovement
    wid = (StockMovement.objects.filter(product_id=line.product_id, reference=invoice.invoice_number[:100],
                                        movement_type='RETURN_IN',
                                        notes=f'سيريال {line.serial_item.serial_number}')
           .order_by('-id').values_list('warehouse_id', flat=True).first())
    return wid or invoice.warehouse_id


def _process_purchase_invoice(invoice, lines):
    """
    Internal handler for PURCHASE invoice confirmation.
    """
    from apps.tenant.services.fifo_engine import add_inventory_batch
    from apps.tenant.services.journal_service import post_purchase_invoice
    from apps.tenant.invoicing.models import Invoice

    # --- Create inventory batches ---
    for line in lines:
        if line.product.product_type == 'SERVICE':
            continue  # No stock tracking for services

        if line.product.product_type == 'SERIALIZED':
            # For SERIALIZED, the SerialItem is created from the frontend with the serial number.
            # Here we just ensure the serial is assigned to the correct warehouse.
            if line.serial_item:
                # a damaged customer return: the unit goes to the damaged-goods warehouse, like any damaged line
                target = (_damaged_return_warehouse(invoice, line)
                          if invoice.invoice_type == Invoice.RETURN_SALE
                          and getattr(line, 'return_condition', 'SOUND') == 'DAMAGED' else invoice.warehouse)
                line.serial_item.warehouse = target
                line.serial_item.is_sold = False
                line.serial_item.save()
                line.stock_warehouse = target
                fields = ['stock_warehouse']
                if invoice.invoice_type == Invoice.RETURN_SALE:
                    # the unit comes back at its cost (like any returned line): the return's entry takes it off
                    # cost of sales and back on the inventory account (1140), as the movement does
                    line.cogs_amount = unit((line.serial_item.actual_cost or Decimal('0')) * line.quantity)
                    fields.append('cogs_amount')
                line.save(update_fields=fields)
                _serial_movement(line.serial_item, target,
                                 'RETURN_IN' if invoice.invoice_type == Invoice.RETURN_SALE else 'IN',
                                 invoice.invoice_number)
            continue

        conversion_factor = line.factor
        base_quantity = line.quantity * conversion_factor
        is_return_sale = (invoice.invoice_type == Invoice.RETURN_SALE)
        m_type = 'RETURN_IN' if is_return_sale else 'IN'

        # For RETURN_SALE, use the exact original line's unit COGS if available from parent invoice, else fallback to average_cost / last_purchase_price
        if is_return_sale:
            from apps.tenant.inventory.cost import cost_of
            unit_cost = cost_of(line.product, invoice.warehouse)
            if getattr(invoice, 'parent_invoice', None):
                orig_line = line.original_line if getattr(line, 'original_line_id', None) else None
                if orig_line is None:
                    orig_line = invoice.parent_invoice.lines.filter(product=line.product).first()
                if orig_line and orig_line.quantity > 0 and orig_line.cogs_amount > 0:
                    orig_conv = orig_line.factor
                    orig_base_qty = orig_line.quantity * orig_conv
                    unit_cost = unit(orig_line.cogs_amount / orig_base_qty)
        else:
            unit_cost = unit(line.subtotal / base_quantity) if base_quantity > 0 else (line.unit_price / conversion_factor)

        stock_warehouse = invoice.warehouse
        damaged_return = is_return_sale and getattr(line, 'return_condition', 'SOUND') == 'DAMAGED'
        if damaged_return:
            stock_warehouse = _damaged_return_warehouse(invoice, line)
        add_inventory_batch(
            product=line.product,
            warehouse=stock_warehouse,
            quantity=base_quantity,
            unit_cost=unit_cost,
            expiry_date=(_returned_goods_expiry(invoice, line.product) if is_return_sale
                         else getattr(line, 'expiry_date', None)),
            # a customer return is its own batch, so it is never mistaken for a cancelled sale
            batch_number=(f'مرتجع {"تالف" if damaged_return else "سليم"} {invoice.invoice_number}' if is_return_sale
                          else (getattr(line, 'batch_number', '') or '')),
            invoice_line=line,
            reference=invoice.invoice_number,
            movement_type=m_type,
            user=getattr(invoice, 'cashier', None),
            # Only a real purchase updates last_purchase_price (not a customer return)
            update_last_purchase_price=not is_return_sale,
        )

        line.stock_warehouse = stock_warehouse
        if invoice.invoice_type == Invoice.RETURN_SALE:
            line.cogs_amount = unit(unit_cost * base_quantity)
            line.save(update_fields=['cogs_amount', 'stock_warehouse'])
        else:
            line.save(update_fields=['stock_warehouse'])

    # --- Recalculate invoice totals ---
    invoice.recalculate_totals()

    # --- Create and post journal entry ---
    if invoice.invoice_type == Invoice.RETURN_SALE:
        from apps.tenant.services.journal_service import post_sale_invoice
        journal_entry = post_sale_invoice(invoice)
    else:
        journal_entry = post_purchase_invoice(invoice)

    # --- Update invoice status ---
    invoice.journal_entry = journal_entry
    invoice.status = Invoice.POSTED
    invoice.save(update_fields=['journal_entry', 'status', 'updated_at'])


def fill_due_date(invoice):
    """A sale, a service invoice or a purchase with a credit part and no due date: the partner's payment terms and basis through
    partners.terms.compute_due_date (none -> the invoice date). A due date typed by the user is kept. One place for
    the office, the POS, the rep app, the purchases and the tickets / rentals. Always called inside the caller's transaction (confirm /
    payment change), so it has none of its own."""
    from apps.tenant.invoicing.models import Invoice
    from apps.tenant.invoicing.rep_services import credit_part
    from apps.tenant.partners.terms import compute_due_date, BASIS_INVOICE_DATE
    if invoice.invoice_type not in (Invoice.SALE, Invoice.SERVICE, Invoice.PURCHASE) or invoice.due_date \
            or credit_part(invoice) <= 0:
        return
    partner = invoice.partner if invoice.partner_id else None
    invoice.due_date = compute_due_date(invoice.date, getattr(partner, 'payment_terms_days', 0),
                                        getattr(partner, 'payment_terms_basis', BASIS_INVOICE_DATE))
    invoice.save(update_fields=['due_date'])


@transaction.atomic
def update_invoice_payment_method(
    invoice_id: int,
    payment_type: str,
    partner_id: Optional[int] = None,
    treasury_id: Optional[int] = None,
    bank_account_id: Optional[int] = None,
    ewallet_id: Optional[int] = None,
    paid_cash: Decimal = Decimal('0'),
    paid_card: Decimal = Decimal('0'),
    paid_ewallet: Decimal = Decimal('0'),
    paid_bank: Decimal = Decimal('0'),
    insta_bank_account_id: Optional[int] = None,
    user=None,
    paid_credit: Optional[Decimal] = None,
    due_date=None,
):
    """
    Updates payment_type and payment destination fields of an existing invoice.
    A new customer gets a due date from HIS payment terms (unless ``due_date`` is given in the same request).
    If the invoice is POSTED, its active journal entries (main accrual entry + any legacy
    settlement entries) are reversed - never deleted - and a fresh entry matching the
    updated payment method / partner is posted. invoice.journal_entry points to the new one.
    """
    from apps.tenant.invoicing.models import Invoice
    from apps.tenant.partners.models import Partner
    from apps.tenant.services.journal_service import reverse_document_entries

    invoice = Invoice.objects.select_for_update(of=('self',)).select_related('pos_session').get(id=invoice_id)
    if invoice.invoice_type in Invoice.SERVICE_TYPES:
        raise ValueError('الفاتورة دي مستند ضريبي لتذكرة صيانة أو عقد إيجار — بتتلغي من التذكرة («إلغاء التسليم») أو من العقد، مش من هنا.')
    _ensure_shift_open(invoice, 'تعديل طريقة سداد')

    # Protection Guard: Cannot modify payment method of an invoice that has returns
    if invoice.return_invoices.exclude(status=Invoice.CANCELLED).exists() or any(line.returned_quantity > 0 for line in invoice.lines.all()):
        raise ValueError(
            f'لا يمكن تعديل طريقة سداد الفاتورة رقم "{invoice.invoice_number}" لوجود مرتجعات محررة عليها.'
        )

    # Update partner if provided
    old_partner_id = invoice.partner_id
    if partner_id:
        new_partner = Partner.objects.get(id=partner_id)
        old_partner = invoice.partner
        # the taxes were the old partner's (the tax engine): another taxability, or another default «الخصم والإضافة»
        # on an invoice that carries one, would need them computed again — cancel and make it anew instead
        if new_partner.pk != old_partner_id and old_partner is not None:
            has_deduct = invoice.lines.filter(taxes__kind='DEDUCT').exists()
            if bool(new_partner.is_taxable) != bool(old_partner.is_taxable) or (
                    has_deduct and new_partner.default_deduct_tax_id != old_partner.default_deduct_tax_id):
                raise ValueError('العميل الجديد ضرايبه مختلفة عن القديم — الغي الفاتورة واعملها من جديد.')
        invoice.partner = new_partner
    partner_changed = invoice.partner_id != old_partner_id

    total = invoice.total_amount or Decimal('0')
    from apps.tenant.core.money import money
    paid_cash, paid_card = money(paid_cash or 0), money(paid_card or 0)
    paid_ewallet, paid_bank = money(paid_ewallet or 0), money(paid_bank or 0)
    if min(paid_cash, paid_card, paid_ewallet, paid_bank) < 0:
        raise ValueError('مبالغ السداد مينفعش تكون بالسالب.')
    if payment_type == 'SPLIT':
        # an on-account part only when it is given explicitly: the legs must still add up to the total
        # (a shortfall is never turned into credit silently)
        paid_credit = money(paid_credit or 0)
        if paid_credit < 0:
            raise ValueError('الجزء الآجل مينفعش يكون بالسالب.')
    else:
        # one method carries the whole invoice
        paid_cash = total if payment_type == 'CASH' else Decimal('0')
        paid_card = total if payment_type == 'CARD' else Decimal('0')
        paid_ewallet = total if payment_type == 'EWALLET' else Decimal('0')
        paid_bank = total if payment_type == 'BANK_TRANSFER' else Decimal('0')
        paid_credit = total if payment_type == 'CREDIT' else Decimal('0')

    # Protection Guard: Credit Payment requires an explicit, non-cash partner
    if payment_type == 'CREDIT' or (payment_type == 'SPLIT' and paid_credit > 0):
        curr_partner = invoice.partner
        from apps.tenant.partners.models import is_generic_cash_partner
        if is_generic_cash_partner(curr_partner):
            raise ValueError('لا يمكن تغيير طريقة السداد إلى (آجل) لـ "عميل نقدي". يرجى اختيار عميل/مورد آخر مخصص للآجل.')

    # Split payment: the legs add up to the invoice total EXACTLY (the screen checks this in the browser,
    # but the server never trusts it). Amounts are money (2 places), so there is no rounding to cover.
    if payment_type == 'SPLIT':
        legs = paid_cash + paid_card + paid_ewallet + paid_bank + paid_credit
        if legs != invoice.total_amount:
            raise ValueError(f'مجموع مبالغ الدفع المقسّم ({legs:.2f}) لا يساوي إجمالي الفاتورة '
                             f'({invoice.total_amount:.2f}).')

    # «التسويات»: the credit part can't drop below what is settled on the invoice, nor the partner change
    if invoice.status == Invoice.POSTED:
        from django.core.exceptions import ValidationError as _AVE
        from apps.tenant.accounting.allocation_services import assert_credit_floor
        floor_credit = (total if payment_type == 'CREDIT' else paid_credit if payment_type == 'SPLIT'
                        else Decimal('0'))
        try:
            assert_credit_floor(invoice, floor_credit, partner_changed=partner_changed)
        except _AVE as e:
            raise ValueError(' '.join(e.messages))

    # حد الآجل للمندوب: a posted sale of a rep is already counted with its OLD credit part, so only an increase is
    # checked (locks the rep's row in this transaction). Less credit (e.g. credit -> cash) needs no check.
    if invoice.invoice_type == Invoice.SALE and invoice.sales_rep_id and invoice.status == Invoice.POSTED:
        from apps.tenant.invoicing.rep_services import check_rep_credit, credit_part
        new_credit = (total if payment_type == 'CREDIT' else paid_credit if payment_type == 'SPLIT'
                      else Decimal('0'))
        increase = money(new_credit) - credit_part(invoice)
        if increase > 0:
            check_rep_credit(invoice.sales_rep, increase)
    # حد ائتمان العميل: the same — the increase only (all of it on a new customer, who does not owe it yet)
    if invoice.invoice_type == Invoice.SALE and invoice.status == Invoice.POSTED:
        from apps.tenant.invoicing.credit_control import check_credit_limit
        from apps.tenant.invoicing.rep_services import credit_part
        new_credit = (total if payment_type == 'CREDIT' else paid_credit if payment_type == 'SPLIT'
                      else Decimal('0'))
        check_credit_limit(invoice.partner, money(new_credit) - (Decimal('0') if partner_changed else credit_part(invoice)),
                           user=user, invoice=invoice)

    # 1. If invoice is POSTED, reverse its active entries (audit trail: posted lines are never
    #    edited or deleted). The new entry posted in step 3 uses the (possibly new) partner's
    #    receivable/payable account and the new payment destination.
    if invoice.status == Invoice.POSTED:
        reverse_document_entries(
            invoice,
            reason=f'تعديل طريقة سداد الفاتورة {invoice.invoice_number}',
            user=user,
            extra_entry_ids=[invoice.journal_entry_id],
        )
        invoice.journal_entry = None

    # 2. Update payment fields on invoice
    check_rep_cash_box(invoice, treasury_id)
    invoice.payment_type = payment_type
    invoice.treasury_id = treasury_id
    invoice.bank_account_id = bank_account_id
    invoice.insta_bank_account_id = insta_bank_account_id
    invoice.ewallet_id = ewallet_id
    invoice.paid_cash = paid_cash
    invoice.paid_card = paid_card
    invoice.paid_ewallet = paid_ewallet
    invoice.paid_bank = paid_bank
    invoice.paid_credit = paid_credit
    # The amounts are re-entered manually here: the POS cash rounding no longer applies.
    invoice.rounding_amount = Decimal('0')

    invoice.save(update_fields=[
        'partner', 'payment_type', 'treasury_id', 'bank_account_id', 'insta_bank_account_id', 'ewallet_id',
        'paid_cash', 'paid_card', 'paid_ewallet', 'paid_bank', 'paid_credit', 'rounding_amount', 'updated_at'
    ])
    if due_date:
        invoice.due_date = due_date                       # typed by the user in this request: kept
        invoice.save(update_fields=['due_date'])
    elif partner_changed and invoice.invoice_type in (Invoice.SALE, Invoice.PURCHASE):
        invoice.due_date = None                           # recomputed from the new customer's terms below;
        invoice.save(update_fields=['due_date'])          # saved now, so cash never keeps the old customer's date
    fill_due_date(invoice)          # a cash sale turned into credit (or a new customer) gets the customer's terms

    # 3. If POSTED, post a fresh unified journal entry matching the updated payment method
    if invoice.status == Invoice.POSTED:
        from apps.tenant.services.journal_service import post_sale_invoice, post_purchase_invoice
        if invoice.invoice_type in (Invoice.SALE, Invoice.RETURN_SALE):
            je = post_sale_invoice(invoice)
        else:
            je = post_purchase_invoice(invoice)
        invoice.journal_entry = je
        invoice.save(update_fields=['journal_entry'])
        if invoice.parent_invoice_id:
            from apps.tenant.accounting.allocation_services import close_on_parent
            close_on_parent(invoice)                      # a linked return: another credit part, another split
        from apps.tenant.invoicing.rep_day import invoice_changed
        invoice_changed(invoice, 'تغيير طريقة سداد', user)         # a rep's, of a day already closed

    return invoice



@transaction.atomic
def _cancel_invoice_core(invoice_id: int, user=None):
    """
    Cancels an invoice (DRAFT or POSTED).

    If DRAFT:
      - Sets status to CANCELLED.

    If POSTED:
      - Reverses linked journal entries (main accrual entry + payment settlement entries):
        each active POSTED entry gets a reversal entry (debit <-> credit); nothing is deleted,
        so the audit trail is kept and the pair nets to zero. invoice.journal_entry is cleared.
      - Reverses inventory effects:
        - For SALE: Restores consumed stock by adding FIFO batches (or resetting serial items).
        - For PURCHASE: Removes inventory batches created by the purchase invoice lines.
        - For RETURN_SALE: Deducts stock via FIFO.
        - For RETURN_PURCHASE: Restores stock by adding FIFO batches.
      - Sets status to CANCELLED.
    """
    from apps.tenant.invoicing.models import Invoice
    from apps.tenant.inventory.models import InventoryBatch
    from apps.tenant.services.fifo_engine import add_inventory_batch, consume_fifo_batches
    from apps.tenant.services.journal_service import reverse_document_entries

    invoice = Invoice.objects.select_for_update(of=('self',)).select_related('pos_session').get(id=invoice_id)

    if invoice.status == Invoice.CANCELLED:
        raise ValueError(f'الفاتورة رقم "{invoice.invoice_number}" ملغاة بالفعل.')
    from apps.tenant.einvoicing.models import EInvoiceLog
    if EInvoiceLog.held_by_eta(invoice):
        raise ValueError(EInvoiceLog.HELD_MESSAGE)
    if invoice.invoice_type in Invoice.SERVICE_TYPES:
        raise ValueError('الفاتورة دي مستند ضريبي لتذكرة صيانة أو عقد إيجار — بتتلغي من التذكرة («إلغاء التسليم») أو من العقد، مش من هنا.')
    _ensure_shift_open(invoice, 'إلغاء')

    # Protection Guard: Cannot cancel an invoice that has returns
    if invoice.return_invoices.exclude(status=Invoice.CANCELLED).exists() or any(line.returned_quantity > 0 for line in invoice.lines.all()):
        raise ValueError(
            f'لا يمكن إلغاء الفاتورة رقم "{invoice.invoice_number}" لوجود مرتجعات محررة عليها. '
            'يجب إلغاء فواتير المرتجع المرتبطة أولاً قبل إلغاء الفاتورة الأصلية.'
        )
    # «التسويات»: a document with a live settlement (an invoice settled by a voucher / return, or a return without an
    # invoice that settles one) is not cancelled — undo the settlements first (the message names each one)
    from apps.tenant.accounting.allocation_services import live_allocation_message
    live = live_allocation_message(invoice)
    if live:
        raise ValueError(live)

    if invoice.status == Invoice.POSTED:
        # 1. Reverse Financial Effects (reversal entries - the posted entries are kept)
        reverse_document_entries(
            invoice,
            reason=f'إلغاء الفاتورة {invoice.invoice_number}',
            user=user,
            extra_entry_ids=[invoice.journal_entry_id],
        )
        invoice.journal_entry = None

        # 2. Reverse Inventory Effects
        from apps.tenant.services.fifo_engine import lock_order
        lines = lock_order(list(invoice.lines.select_related('product', 'serial_item', 'uom').all()))

        if invoice.invoice_type == Invoice.SALE:
            consumed = _consumed_batches(invoice)
            for line in lines:
                if line.product.product_type == 'SERVICE':
                    continue

                if line.product.product_type == 'SERIALIZED' and line.serial_item:
                    line.serial_item.is_sold = False
                    line.serial_item.warehouse = invoice.warehouse
                    line.serial_item.save(update_fields=['is_sold', 'warehouse', 'updated_at'])
                    _serial_movement(line.serial_item, invoice.warehouse, 'CANCEL_IN',
                                     f'إلغاء {invoice.invoice_number}')
                    continue

                net_unreturned_qty = line.quantity - line.returned_quantity
                if net_unreturned_qty <= Decimal('0'):
                    continue

                conv = line.factor
                base_qty = net_unreturned_qty * conv
                # back into the very batches the sale consumed (same cost & expiry): a cancellation
                # undoes the sale; only a customer RETURN makes a new ("مرتجع") batch
                base_qty -= _restore_consumed(invoice, line.product, base_qty, consumed)
                if base_qty <= Decimal('0'):
                    continue
                unit_cost = unit(line.cogs_amount / (line.quantity * conv)) if (line.cogs_amount > 0 and line.quantity > 0) else cost_of(line.product, invoice.warehouse)

                add_inventory_batch(
                    product=line.product,
                    warehouse=invoice.warehouse,
                    quantity=base_qty,
                    unit_cost=unit_cost,
                    invoice_line=line,
                    reference=f'إلغاء فاتورة مبيعات {invoice.invoice_number}',
                    movement_type='CANCEL_IN',
                    update_last_purchase_price=False,
                )

        elif invoice.invoice_type == Invoice.PURCHASE:
            from apps.tenant.inventory.models import InventoryBatch, StockMovement

            # Pre-validate that all purchase batches are intact before making any changes
            for line in lines:
                if line.product.product_type == 'SERVICE':
                    continue
                conv = line.factor
                net_unreturned_qty = line.quantity - line.returned_quantity
                if net_unreturned_qty <= Decimal('0'):
                    continue
                base_qty = net_unreturned_qty * conv

                if line.product.product_type == 'SERIALIZED' and line.serial_item:
                    continue

                line_batches = InventoryBatch.objects.select_for_update(of=('self',)).filter(source_invoice_line=line)
                batch_remaining = sum((b.quantity_remaining for b in line_batches), Decimal('0'))
                if batch_remaining < base_qty:
                    raise ValueError(
                        f'لا يمكن إلغاء فاتورة الشراء رقم "{invoice.invoice_number}". '
                        f'تم بيع أو استهلاك جزء من بضاعة المنتج "{line.product.name}" بالفعل (المتبقي {batch_remaining} من أصل {base_qty}). '
                        f'يرجى عمل فاتورة مرتجع مشتريات للكمية المتبقية بدلاً من الإلغاء.'
                    )

            for line in lines:
                if line.product.product_type == 'SERVICE':
                    continue

                if line.product.product_type == 'SERIALIZED' and line.serial_item_id:
                    from apps.tenant.inventory.models import SerialItem
                    from apps.tenant.invoicing.models import InvoiceLine as _Line
                    serial = SerialItem.objects.select_for_update(of=('self',)).get(pk=line.serial_item_id)
                    if serial.is_sold or serial.warehouse_id != invoice.warehouse_id:
                        raise ValueError(f'مينفعش إلغاء الشراء: السيريال ({serial.serial_number}) اتباع أو اتنقل '
                                         'من المخزن.')
                    _serial_movement(serial, invoice.warehouse, 'OUT', f'إلغاء فاتورة شراء {invoice.invoice_number}')
                    _Line.objects.filter(pk=line.pk).update(serial_item=None)
                    serial.delete()
                    continue

                conv = line.factor
                net_unreturned_qty = line.quantity - line.returned_quantity
                if net_unreturned_qty <= Decimal('0'):
                    continue

                qty_to_remove = net_unreturned_qty * conv
                batches = InventoryBatch.objects.select_for_update(of=('self',)).filter(source_invoice_line=line).order_by('created_at')
                for b in batches:
                    if qty_to_remove <= Decimal('0'):
                        break
                    to_deduct = min(b.quantity_remaining, qty_to_remove)
                    if to_deduct > Decimal('0'):
                        b.quantity_remaining -= to_deduct
                        b.save(update_fields=['quantity_remaining', 'updated_at'])
                        StockMovement.objects.create(
                            product=line.product,
                            warehouse=invoice.warehouse,
                            batch=b,
                            movement_type='OUT',
                            quantity=to_deduct,
                            unit_cost=b.unit_cost,
                            reference=f'إلغاء فاتورة شراء {invoice.invoice_number}',
                            notes=f'إلغاء فاتورة شراء {invoice.invoice_number}'
                        )
                        qty_to_remove -= to_deduct

                if qty_to_remove > Decimal('0'):
                    consume_fifo_batches(
                        product=line.product,
                        warehouse=invoice.warehouse,
                        quantity_needed=qty_to_remove,
                        reference=f'إلغاء فاتورة شراء {invoice.invoice_number}',
                        notes=f'إلغاء فاتورة شراء {invoice.invoice_number} (خصم من مخزون متاح)',
                        movement_type='OUT'
                    )

        elif invoice.invoice_type == Invoice.RETURN_SALE:
            # Pre-validate that all return batches are intact
            for line in lines:
                if line.product.product_type == 'SERVICE':
                    continue
                if line.product.product_type == 'SERIALIZED' and line.serial_item:
                    from apps.tenant.inventory.models import SerialItem
                    serial = SerialItem.objects.select_for_update(of=('self',)).get(pk=line.serial_item_id)
                    if serial.is_sold or serial.warehouse_id != _serial_return_warehouse_id(invoice, line):
                        raise ValueError(
                            f'لا يمكن إلغاء المرتجع: السيريال الخاص بالمنتج "{line.product.name}" لم يعد في المستودع.'
                        )
                    continue

                conv = line.factor
                base_qty = line.quantity * conv
                ret_batches = InventoryBatch.objects.select_for_update(of=('self',)).filter(source_invoice_line=line)
                batch_remaining = sum((b.quantity_remaining for b in ret_batches), Decimal('0'))
                if batch_remaining < base_qty:
                    raise ValueError(
                        f'لا يمكن إلغاء مرتجع المبيعات رقم "{invoice.invoice_number}". '
                        f'تم إعادة بيع أو صرف جزء من البضاعة المرتجعة للمنتج "{line.product.name}" بالفعل (المتبقي {batch_remaining} من أصل {base_qty}). '
                        f'يرجى عمل فاتورة بيع جديدة بدلاً من الإلغاء.'
                    )

            for line in lines:
                if line.product.product_type == 'SERVICE':
                    continue

                if line.product.product_type == 'SERIALIZED' and line.serial_item:
                    from apps.tenant.inventory.models import SerialItem
                    serial = SerialItem.objects.select_for_update(of=('self',)).get(pk=line.serial_item_id)
                    left_from = serial.warehouse          # the damaged-goods warehouse for a damaged return
                    serial.is_sold = True
                    serial.warehouse = None
                    serial.save(update_fields=['is_sold', 'warehouse', 'updated_at'])
                    _serial_movement(serial, left_from, 'CANCEL_OUT', f'إلغاء مرتجع {invoice.invoice_number}')
                    continue

                conv = line.factor
                base_qty = line.quantity * conv
                from apps.tenant.inventory.models import StockMovement
                for b in InventoryBatch.objects.select_for_update(of=('self',)).filter(
                        source_invoice_line=line, quantity_remaining__gt=0).order_by('id'):
                    take = min(b.quantity_remaining, base_qty)
                    if take <= Decimal('0'):
                        break
                    b.quantity_remaining -= take
                    b.save(update_fields=['quantity_remaining', 'updated_at'])
                    StockMovement.objects.create(
                        product=line.product, warehouse_id=b.warehouse_id, batch=b, movement_type='CANCEL_OUT',
                        quantity=take, unit_cost=b.unit_cost, reference=f'إلغاء مرتجع {invoice.invoice_number}'[:100],
                        notes=f'إلغاء مرتجع مبيعات {invoice.invoice_number} — من دفعة المرتجع نفسها')
                    base_qty -= take
                if base_qty > Decimal('0'):          # part of the return batch was already sold again
                    consume_fifo_batches(
                        product=line.product,
                        warehouse=invoice.warehouse,
                        quantity_needed=base_qty,
                        reference=f'إلغاء مرتجع مبيعات {invoice.invoice_number}'
                    )

        elif invoice.invoice_type == Invoice.RETURN_PURCHASE:
            # the goods go back to the very batches the return took them from, at the cost they left at
            # (the reversal entry puts them back on 1140 at that cost)
            consumed = _consumed_batches(invoice, 'RETURN_OUT')
            for line in lines:
                if line.product.product_type == 'SERVICE':
                    continue

                if line.product.product_type == 'SERIALIZED' and line.serial_item:
                    line.serial_item.is_returned = False
                    line.serial_item.is_sold = False
                    line.serial_item.warehouse = invoice.warehouse
                    line.serial_item.save(update_fields=['is_returned', 'is_sold', 'warehouse', 'updated_at'])
                    _serial_movement(line.serial_item, invoice.warehouse, 'CANCEL_IN',
                                     f'إلغاء مرتجع مشتريات {invoice.invoice_number}')
                    continue

                conv = line.factor
                base_qty = line.quantity * conv
                base_qty -= _restore_consumed(invoice, line.product, base_qty, consumed,
                                              reference=f'إلغاء مرتجع مشتريات {invoice.invoice_number}')
                if base_qty <= Decimal('0'):
                    continue
                # no movement found (old data): at the cost booked on the line, else the price net of discount
                full_qty = line.quantity * conv
                unit_cost = unit((line.cogs_amount / full_qty) if (line.cogs_amount and full_qty) else
                             (line.subtotal / full_qty if full_qty else Decimal('0')))
                add_inventory_batch(
                    product=line.product,
                    warehouse=invoice.warehouse,
                    quantity=base_qty,
                    unit_cost=unit_cost,
                    invoice_line=line,
                    reference=f'إلغاء مرتجع مشتريات {invoice.invoice_number}',
                    movement_type='CANCEL_IN',
                    update_last_purchase_price=False,
                )

    # Restore returned_quantity on parent invoice lines if this was a return invoice
    if invoice.parent_invoice and invoice.invoice_type in (Invoice.RETURN_SALE, Invoice.RETURN_PURCHASE):
        from apps.tenant.invoicing.models import InvoiceLine
        for rline in invoice.lines.all():
            pline = None
            if rline.original_line_id:
                pline = InvoiceLine.objects.select_for_update(of=('self',)).filter(
                    id=rline.original_line_id, invoice=invoice.parent_invoice
                ).first()
            if pline is None:
                # Legacy return lines (created before original_line existed): old behaviour
                pline = invoice.parent_invoice.lines.filter(product=rline.product).first()
            if pline:
                pline.returned_quantity = max(Decimal('0'), pline.returned_quantity - rline.quantity)
                pline.save(update_fields=['returned_quantity'])

    # Update invoice status
    invoice.status = Invoice.CANCELLED
    invoice.save(update_fields=['status', 'journal_entry', 'updated_at'])

    return invoice


def _consumed_batches(invoice, movement_type='OUT'):
    """{product_id: [[batch, qty still to give back, cost it left at], ...]} — the batches the document
    took its goods from (its OUT / RETURN_OUT stock movements, newest first; a scrap sale's are SCRAP_OUT)."""
    from apps.tenant.inventory.models import StockMovement
    out = {}
    types = (movement_type, 'SCRAP_OUT') if movement_type == 'OUT' else (movement_type,)
    for m in (StockMovement.objects.filter(reference=invoice.invoice_number, movement_type__in=types,
                                           warehouse=invoice.warehouse, batch__isnull=False)
              .select_related('batch').order_by('-id')):
        out.setdefault(m.product_id, []).append([m.batch, m.quantity, m.unit_cost])
    return out


def _restore_consumed(invoice, product, qty, consumed, reference=None):
    """Give ``qty`` back to the batches the sale consumed; returns what was given back.
    The goods come back at the cost they left at (the reversal entry credits COGS at that cost): if the
    batch's cost was changed since (e.g. an opening-balance cost edit), they go to a new batch at the
    original cost instead, so stock value and the inventory account stay equal."""
    from apps.tenant.inventory.models import InventoryBatch, StockMovement
    from apps.tenant.services.fifo_engine import add_inventory_batch
    given = Decimal('0')
    for slot in consumed.get(product.id, []):
        if qty - given <= Decimal('0'):
            break
        batch, left, out_cost = slot
        take = min(left, qty - given)
        if take <= Decimal('0'):
            continue
        b = InventoryBatch.objects.select_for_update(of=('self',)).get(pk=batch.pk)
        if out_cost is not None and b.unit_cost != out_cost:
            add_inventory_batch(product=product, warehouse=invoice.warehouse, quantity=take, unit_cost=out_cost,
                                expiry_date=b.expiry_date, batch_number=(b.batch_number or '')[:90],
                                reference=(reference or f'إلغاء {invoice.invoice_number}')[:100], movement_type='CANCEL_IN',
                                update_last_purchase_price=False,
                                notes=f'إلغاء {invoice.invoice_number} — بتكلفة خروجها الأصلية')
            slot[1] = left - take
            given += take
            continue
        b.quantity_remaining += take
        b.save(update_fields=['quantity_remaining', 'updated_at'])
        StockMovement.objects.create(
            product=product, warehouse=invoice.warehouse, batch=b, movement_type='CANCEL_IN', quantity=take,
            unit_cost=b.unit_cost, reference=(reference or f'إلغاء {invoice.invoice_number}')[:100],
            notes=f'إلغاء {invoice.invoice_number} — رجوع لنفس الدفعة')
        slot[1] = left - take
        given += take
    return given


def _queue_einvoice(invoice):
    """Keep the Tax-Authority queue in step with the invoice (explicit call, no signal)."""
    from apps.tenant.einvoicing.signals import create_einvoice_log
    create_einvoice_log(type(invoice), invoice)


def confirm_invoice(invoice_id: int, user=None):
    """Post a DRAFT invoice (see _confirm_invoice_core), then queue it for the e-invoice system. ``user``: passed by
    the paths where the customer's credit limit may be overridden with the permission (office, POS, quotation) —
    never by the rep app."""
    from django.db import transaction
    from apps.tenant.inventory.movement_date import stock_document_date
    from apps.tenant.invoicing.models import Invoice
    date = Invoice.objects.filter(pk=invoice_id).values_list('date', flat=True).first()
    from apps.tenant.inventory.stock_value import stock_operation
    with transaction.atomic(), stock_document_date(date), stock_operation(reference=f'invoice #{invoice_id}'):
        # its stock movements carry the invoice's date; what its entry puts on 1140 beyond them is a cost adjustment
        invoice = _guarded_money_out(invoice_id, lambda: _confirm_invoice_core(invoice_id, user=user))
        if invoice.invoice_type == Invoice.RETURN_SALE and invoice.return_reason_id:
            # the stock it brought back says why (core.reasons) — the movements this return just made
            from apps.tenant.inventory.models import StockMovement
            StockMovement.objects.filter(reference=invoice.invoice_number[:100], movement_type='RETURN_IN',
                                         reason__isnull=True).update(reason_id=invoice.return_reason_id)
        _queue_einvoice(invoice)
    return invoice


# money LEAVES the box when these are posted / cancelled
MONEY_OUT_ON_CONFIRM = ('RETURN_SALE', 'PURCHASE')       # a refund; a purchase paid
MONEY_OUT_ON_CANCEL = ('SALE', 'RETURN_PURCHASE')        # what was received goes back out


def _guarded_money_out(invoice_id, operation, cancelling=False):
    """An invoice that pays money out (cash / card / bank / wallet): the box it comes from never goes below zero
    (guard_money_out — locked, so two at once are counted in turn). Any other invoice: just run it."""
    from apps.tenant.accounting.models import guard_money_out
    from apps.tenant.invoicing.models import Invoice
    qs = Invoice.objects.filter(pk=invoice_id,
                                invoice_type__in=MONEY_OUT_ON_CANCEL if cancelling else MONEY_OUT_ON_CONFIRM)
    if cancelling:
        qs = qs.filter(status=Invoice.POSTED)              # a draft cancelled moves nothing
    row = qs.values('treasury__account_id', 'bank_account__account_id', 'insta_bank_account__account_id',
                    'ewallet__account_id').first()
    if row is None:
        return operation()
    return guard_money_out(list(row.values()), operation)


def cancel_invoice(invoice_id: int, user=None, reason=None):
    """Cancel an invoice (see _cancel_invoice_core), then update its e-invoice queue entry. ``reason``: why —
    core.ReasonCode of kind CANCEL (a user's choice, or reasons.system('SYS_CANCEL') when the program cancels);
    ValidationError without one."""
    from django.db import transaction
    from apps.tenant.core import reasons
    reasons.check(reasons.CANCEL, reason, f'إلغاء الفاتورة رقم {invoice_id}')    # the one gate (أسباب الحركات)
    from apps.tenant.inventory.stock_value import stock_operation
    with transaction.atomic(), stock_operation(reference=f'cancel invoice #{invoice_id}'):
        from apps.tenant.invoicing import rep_day, rep_shortage
        from apps.tenant.invoicing.models import Invoice
        before = Invoice.objects.select_related('partner', 'sales_rep__treasury').filter(pk=invoice_id).first()
        if before is not None:
            rep_day.lock_invoice_rep(before)         # a rep's: waits for his day's close
            rep_shortage.before_cancel(before)       # a shortage invoice: only while its money is in the rep's box
        invoice = _guarded_money_out(invoice_id, lambda: _cancel_invoice_core(invoice_id, user=user), cancelling=True)
        if invoice.invoice_type == Invoice.PURCHASE and invoice.purchase_order_id:
            from apps.tenant.invoicing.purchase_orders import unreceive_invoice
            unreceive_invoice(invoice)                     # the order is owed those quantities again
        rep_shortage.after_cancel(invoice)
        Invoice.objects.filter(pk=invoice.pk).update(cancel_reason=reason)
        invoice.cancel_reason = reason
        if before.status == Invoice.POSTED:
            rep_day.invoice_changed(invoice, f'إلغاء ({reason.name})', user)       # «تعديل بعد القفل» on a closed day
        _queue_einvoice(invoice)
    return invoice


def _may_sell_expired(invoice):
    user = invoice.cashier if getattr(invoice, 'cashier_id', None) else None
    return bool(user and user.has_perm('inventory.sell_expired_batch'))


def _check_expiry_dates(invoice):
    """A purchase of a product that has an expiry date must say it (the batch keeps it for FEFO)."""
    missing = [l.product.name for l in invoice.lines.select_related('product')
               if getattr(l.product, 'has_expiry', False) and not getattr(l, 'expiry_date', None)]
    if missing:
        raise ValueError('اكتب تاريخ الصلاحية للأصناف: ' + '، '.join(missing)
                         + ' (لو العمود مش ظاهر فعّل تتبع الصلاحية من الإعدادات).')


def _returned_goods_expiry(return_invoice, product):
    """Expiry date for goods a customer gives back: the NEAREST expiry of the batches the original sale
    took them from (FEFO then never treats them as fresh). None when the sale is unknown or had none."""
    from apps.tenant.inventory.models import StockMovement
    parent = return_invoice.parent_invoice if getattr(return_invoice, 'parent_invoice_id', None) else None
    if parent is None:
        return None
    return (StockMovement.objects.filter(reference=parent.invoice_number, movement_type__in=('OUT', 'SCRAP_OUT'),
                                         product=product,
                                         batch__expiry_date__isnull=False)
            .order_by('batch__expiry_date').values_list('batch__expiry_date', flat=True).first())
