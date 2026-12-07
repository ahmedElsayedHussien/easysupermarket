"""
Maintenance models:
  - MaintenanceTicket: Flexible repair ticket for any device type.
  - TicketPart: Spare part used in a ticket — stock leaves on add, comes back when the part is removed
    or the ticket is cancelled; frozen once the ticket is delivered.
  - CommissionRule: Milestone-based commission per Category.
  - CommissionRecord: Tracks calculated commissions per user per period.

Design decisions:
  - device_model / device_serial are free-text → works for any device (mobile, laptop, appliance).
  - serial_item (FK to SerialItem) is optional → link to our inventory if the device was sold by us.
  - TicketPart.actual_cost is auto-calculated from FIFO batches on save.
  - Journal entry is created atomically when status changes to 'DELIVERED'.
"""
from decimal import Decimal
from django.db import models, transaction
from django.conf import settings
from django.utils.translation import gettext_lazy as _
from django.utils import timezone
from apps.tenant.core.money import unit


User = settings.AUTH_USER_MODEL


# ---------------------------------------------------------------------------
# MaintenanceTicket
# ---------------------------------------------------------------------------
def ticket_lines(ticket, rate=None):
    """[(product, quantity, unit_price, rate)] of the ticket's tax document: the labor, then each part (the rate is
    the engine's — line_taxes)."""
    from apps.tenant.einvoicing.service_documents import service_product
    lines = []
    if ticket.labor_cost > 0:
        lines.append((service_product('MAINT_LABOR'), Decimal('1'), ticket.labor_cost, None))
    for p in ticket.parts.select_related('product').order_by('id'):
        lines.append((p.product, p.quantity, p.selling_price, None))
    return lines


def ticket_vat(ticket, rate=None):
    """(the added taxes' rate, the ticket's VAT): the tax engine's on each line (the labor and each part, money once
    each) for its customer — nothing unless he is «خاضع» — the same figures as its tax document."""
    from apps.tenant.core.money import line_amounts
    from apps.tenant.invoicing.line_taxes import engine_amounts
    total, rates = Decimal('0'), Decimal('0')
    for product, qty, price, _r in ticket_lines(ticket):
        net = line_amounts(qty, price)['subtotal']
        r, tax, _dr, _d = engine_amounts(product, ticket.customer, 'SALE', net, deduct_tax=None)
        total += tax
        rates = max(rates, r)
    return rates, total


def ticket_tax_postings(ticket):
    """[(account code, amount, names)] of the ticket's added taxes — the engine's rows on its lines grouped by account
    (the journal of the delivery, the same figures as its tax document)."""
    from collections import OrderedDict
    from apps.tenant.accounting.taxes import compute_line_taxes
    from apps.tenant.core.money import line_amounts
    groups = OrderedDict()
    for product, qty, price, _r in ticket_lines(ticket):
        net = line_amounts(qty, price)['subtotal']
        for t in compute_line_taxes(product, ticket.customer, 'SALE', net, deduct_tax=None):
            g = groups.setdefault(t.account_code, [Decimal('0'), []])
            g[0] += t.amount
            if t.tax_type.name not in g[1]:
                g[1].append(t.tax_type.name)
    return [(code, amount, names) for code, (amount, names) in groups.items() if amount]


def issue_ticket_document(ticket):
    from django.utils import timezone as tz
    from apps.tenant.einvoicing.service_documents import issue, payment_type_of
    from apps.tenant.invoicing.models import Invoice
    if not ticket.vat_amount:
        return None
    first_part = ticket.parts.select_related('warehouse').order_by('id').first()
    return issue(invoice_type=Invoice.SERVICE, partner=ticket.customer, branch=ticket.branch, date=tz.localdate(),
                 lines=ticket_lines(ticket, ticket.vat_rate), notes=f'تذكرة صيانة #{ticket.id}',
                 payment_type=payment_type_of(ticket.paid_amount, ticket.remaining_amount),
                 warehouse=first_part.warehouse if first_part else None)


def services_vat_rate(partner=None):
    """The added taxes' rate on a service for ``partner`` (the tax engine: 0 unless he is «خاضع»)."""
    from apps.tenant.accounting.taxes import active_types
    if partner is None or not getattr(partner, 'is_taxable', False):
        return Decimal('0')
    return sum((t.rate for t in active_types('ADD')), Decimal('0'))


class MaintenanceTicket(models.Model):
    STATUS_PENDING        = 'PENDING'
    STATUS_IN_PROGRESS    = 'IN_PROGRESS'
    STATUS_WAITING_PARTS  = 'WAITING_PARTS'
    STATUS_DONE           = 'DONE'
    STATUS_DELIVERED      = 'DELIVERED'
    STATUS_CANCELLED      = 'CANCELLED'
    CLOSED_STATUSES = (STATUS_DELIVERED, STATUS_CANCELLED)

    STATUS_CHOICES = [
        (STATUS_PENDING,       _('قيد الانتظار')),
        (STATUS_IN_PROGRESS,   _('جاري العمل')),
        (STATUS_WAITING_PARTS, _('في انتظار قطع الغيار')),
        (STATUS_DONE,          _('جاهز للتسليم')),
        (STATUS_DELIVERED,     _('تم التسليم')),
        (STATUS_CANCELLED,     _('ملغاة (اترجع للعميل من غير إصلاح)')),
    ]

    branch = models.ForeignKey(
        'core.Branch', on_delete=models.PROTECT,
        related_name='maintenance_tickets', verbose_name=_('الفرع')
    )
    customer = models.ForeignKey(
        'partners.Partner', on_delete=models.PROTECT,
        related_name='maintenance_tickets', verbose_name=_('العميل')
    )
    technician = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='assigned_tickets', verbose_name=_('الفني المختص')
    )

    # ---- Device info (free-text for flexibility) ----
    device_model  = models.CharField(max_length=200, verbose_name=_('موديل الجهاز'))
    device_serial = models.CharField(max_length=100, blank=True, null=True, verbose_name=_('السيريال/IMEI (اختياري)'))
    device_condition_on_receipt = models.TextField(blank=True, verbose_name=_('حالة الجهاز عند الاستلام'))

    # Optional link to our SerialItem if the device was sold by us
    serial_item = models.ForeignKey(
        'inventory.SerialItem', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='maintenance_tickets',
        verbose_name=_('جهاز من مخزوننا (اختياري)')
    )

    # ---- Ticket details ----
    issue_description = models.TextField(verbose_name=_('وصف العطل'))
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING,
        verbose_name=_('حالة التذكرة')
    )
    estimated_cost = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True,
        verbose_name=_('التكلفة التقديرية')
    )
    labor_cost = models.DecimalField(
        max_digits=18, decimal_places=2, default=Decimal('0'),
        verbose_name=_('المصنعية (أجر العمل)')
    )
    warranty_days = models.IntegerField(default=0, verbose_name=_('أيام الضمان بعد الصيانة'))

    # ---- Warranty chain ----
    parent_ticket = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='followup_tickets', verbose_name=_('تذكرة الضمان الأصلية')
    )

    # ---- Accounting link (created on delivery) ----
    PAYMENT_CASH          = 'CASH'
    PAYMENT_BANK_TRANSFER = 'BANK_TRANSFER'
    PAYMENT_EWALLET       = 'EWALLET'
    PAYMENT_CREDIT        = 'CREDIT'
    PAYMENT_SPLIT         = 'SPLIT'

    PAYMENT_METHOD_CHOICES = [
        (PAYMENT_CASH,          _('نقدي (كاش)')),
        (PAYMENT_BANK_TRANSFER, _('تحويل بنكي / انستا باي')),
        (PAYMENT_EWALLET,       _('محفظة إلكترونية')),
        (PAYMENT_CREDIT,        _('آجل (على حساب العميل)')),
        (PAYMENT_SPLIT,         _('سداد جزئي (مباشر + آجل)')),
    ]

    journal_entry = models.ForeignKey(
        'accounting.JournalEntry', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='maintenance_tickets',
        verbose_name=_('القيد المحاسبي')
    )

    # ---- Delivery info ----
    delivered_at = models.DateTimeField(null=True, blank=True, verbose_name=_('تاريخ ووقت التسليم'))
    delivered_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='delivered_tickets', verbose_name=_('سلّمه')
    )
    payment_method = models.CharField(
        max_length=20, choices=PAYMENT_METHOD_CHOICES, default=PAYMENT_CASH,
        verbose_name=_('طريقة الدفع عند التسليم')
    )
    treasury = models.ForeignKey(
        'accounting.Treasury', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='maintenance_receipts',
        verbose_name=_('الخزينة (لتحصيل المبلغ)')
    )
    bank_account = models.ForeignKey(
        'accounting.BankAccount', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='maintenance_receipts',
        verbose_name=_('الحساب البنكي (لتحصيل المبلغ)')
    )
    ewallet = models.ForeignKey(
        'accounting.EWallet', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='maintenance_receipts',
        verbose_name=_('المحفظة الإلكترونية (لتحصيل المبلغ)')
    )
    paid_amount = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True,
        verbose_name=_('المبلغ المدفوع فوراً')
    )
    remaining_amount = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True,
        verbose_name=_('المبلغ الآجل المتبقي')
    )

    # cash collected at delivery counts in the cashier's drawer count (invoicing.shift_services)
    pos_session = models.ForeignKey(
        'invoicing.POSSession', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='maintenance_tickets', verbose_name=_('وردية الكاشير')
    )
    # VAT on the service (labor + parts at selling price — prices are net), fixed at delivery
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0'), verbose_name=_('نسبة الضريبة %'))
    vat_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'),
                                     verbose_name=_('ضريبة القيمة المضافة'))
    # its tax document for the e-invoice system (einvoicing.service_documents), issued at delivery
    service_invoice = models.ForeignKey('invoicing.Invoice', on_delete=models.SET_NULL, null=True, blank=True,
                                        related_name='+', verbose_name=_('فاتورة الخدمة'))
    cancelled_at = models.DateTimeField(null=True, blank=True, verbose_name=_('وقت الإلغاء'))
    cancelled_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                     verbose_name=_('ألغاها'))
    cancel_reason = models.CharField(max_length=255, blank=True, default='', verbose_name=_('سبب الإلغاء'))

    notes = models.TextField(blank=True, verbose_name=_('ملاحظات'))
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        permissions = [('revert_ticket', 'إلغاء تسليم تذكرة صيانة')]
        verbose_name = _('تذكرة صيانة')
        verbose_name_plural = _('تذاكر الصيانة')
        ordering = ['-created_at']

    def __str__(self):
        return f"صيانة #{self.id} — {self.device_model} ({self.get_status_display()})"

    # ---- Computed properties ----
    @property
    def parts_selling_total(self):
        """إجمالي سعر بيع قطع الغيار."""
        return sum((p.selling_price * p.quantity for p in self.parts.all()), Decimal('0'))

    @property
    def parts_cost_total(self):
        """إجمالي التكلفة الفعلية لقطع الغيار (من FIFO)."""
        return sum((p.actual_cost for p in self.parts.all()), Decimal('0'))

    @property
    def total_revenue(self):
        """إجمالي الإيراد = المصنعية + مبيعات قطع الغيار."""
        return self.labor_cost + self.parts_selling_total

    @property
    def ticket_profit(self):
        """صافي الربح = المصنعية + (سعر بيع القطع - تكلفة القطع)."""
        return self.labor_cost + (self.parts_selling_total - self.parts_cost_total)

    def current_vat_rate(self):
        """The rate of this ticket: its own once delivered, else the tax engine's for its customer."""
        if self.status == self.STATUS_DELIVERED:
            return self.vat_rate or Decimal('0')
        return ticket_vat(self)[0]

    @property
    def vat_due(self):
        from apps.tenant.core.money import money
        if self.status == self.STATUS_DELIVERED:
            return self.vat_amount or Decimal('0')
        return ticket_vat(self)[1]

    @property
    def grand_total(self):
        """What the customer pays: the service (net) + its VAT."""
        return self.total_revenue + self.vat_due

    @property
    def is_closed(self):
        return self.status in self.CLOSED_STATUSES

    def cancel(self, user, reason=''):
        """The customer takes the device back unrepaired: every part goes back to stock (same batch cost /
        the same serial), no entry is booked. Not after delivery."""
        reason = (reason or '').strip()
        if not reason:
            raise ValueError('اكتب سبب الإلغاء.')
        with transaction.atomic():
            locked = type(self).objects.select_for_update(of=('self',)).get(pk=self.pk)
            if locked.status == self.STATUS_DELIVERED:
                raise ValueError('التذكرة اتسلّمت واترحّل قيدها — مينفعش تتلغي.')
            if locked.status == self.STATUS_CANCELLED:
                raise ValueError('التذكرة ملغاة بالفعل.')
            for part in TicketPart.objects.select_for_update(of=('self',)).filter(ticket=locked).order_by('product_id', 'id'):
                part.delete()                                   # returns its stock
            type(self).objects.filter(pk=self.pk).update(
                status=self.STATUS_CANCELLED, cancelled_at=timezone.now(), cancel_reason=reason[:255],
                cancelled_by=user if getattr(user, 'pk', None) else None, updated_at=timezone.now())
            self.refresh_from_db()

    # ---- Delivery & accounting ----
    def deliver(self, user, payment_method=PAYMENT_CASH, treasury=None, bank_account=None, ewallet=None,
                paid_amount=None, pos_session=None):
        """
        Mark ticket as DELIVERED, set payment details, deduct inventory for parts,
        and post the accounting journal entry — all in one atomic block.
        """
        from apps.tenant.accounting.models import is_rep_cash_box
        from apps.tenant.maintenance.services import post_maintenance_journal
        if treasury is not None:
            if is_rep_cash_box(treasury.pk):
                raise ValueError('خزنة مندوب المبيعات مخصصة لمبيعات المندوب وتحصيلاته فقط.')
            if self.branch_id and treasury.branch_id != self.branch_id:
                raise ValueError('الخزينة المختارة لا تتبع فرع تذكرة الصيانة.')
        with transaction.atomic():
            # Lock the row and re-check: a double submit must not post twice.
            locked = type(self).objects.select_for_update(of=('self',)).get(pk=self.pk)
            if locked.status == self.STATUS_DELIVERED or locked.journal_entry_id:
                raise ValueError('هذه التذكرة مسلّمة بالفعل.')
            if pos_session is not None:             # the shift still open: a close waits for this delivery
                from apps.tenant.invoicing.shift_services import lock_open_session
                lock_open_session(pos_session)
            if locked.status == self.STATUS_CANCELLED:
                raise ValueError('التذكرة ملغاة — مينفعش تتسلّم.')
            # Work on fresh values (labor_cost / parts may have changed since the instance was loaded)
            self.refresh_from_db()
            self.status = self.STATUS_DELIVERED
            self.delivered_at = timezone.now()
            self.delivered_by = user
            self.payment_method = payment_method
            self.treasury = treasury
            self.bank_account = bank_account
            self.ewallet = ewallet
            self.pos_session = pos_session

            from apps.tenant.core.money import money
            # the tax engine's, fixed on the ticket (per line, as on its tax document; none unless the customer is
            # «خاضع»)
            self.vat_rate, self.vat_amount = ticket_vat(self)
            total = self.total_revenue + self.vat_amount             # the customer pays the VAT on top
            if payment_method == self.PAYMENT_SPLIT:
                p_amt = Decimal(str(paid_amount or '0'))
                self.paid_amount = max(Decimal('0'), min(p_amt, total))
                self.remaining_amount = max(Decimal('0'), total - self.paid_amount)
            elif payment_method == self.PAYMENT_CREDIT:
                self.paid_amount = Decimal('0')
                self.remaining_amount = total
            else:
                self.paid_amount = total
                self.remaining_amount = Decimal('0')

            from apps.tenant.maintenance.services import check_ticket_credit
            check_ticket_credit(self, user)
            je = post_maintenance_journal(self, user)
            self.journal_entry = je
            self.service_invoice = issue_ticket_document(self)
            self.save()

    def revert_delivery(self, user, reason):
        """«إلغاء التسليم» (maintenance.revert_ticket, the manager): the delivery entry is reversed and the ticket is
        «جاهز للتسليم» again with its parts — they stay fitted (no stock back: their cost returns to «تحت التنفيذ»);
        the commission computed on its period is dropped. A reason is required; logged."""
        from django.core.exceptions import ValidationError
        from apps.tenant.services.journal_service import reverse_journal_entry
        if user is None or not user.has_perm('maintenance.revert_ticket'):
            raise ValidationError('إلغاء التسليم محتاج صلاحية «إلغاء تسليم تذكرة صيانة».')
        reason = (reason or '').strip()
        if len(reason) < 3:
            raise ValidationError('اكتب سبب إلغاء التسليم.')
        with transaction.atomic():
            locked = type(self).objects.select_for_update(of=('self',)).get(pk=self.pk)
            if locked.status != self.STATUS_DELIVERED:
                raise ValidationError('التذكرة مش متسلّمة.')
            rev = None
            if locked.journal_entry_id:
                rev = reverse_journal_entry(locked.journal_entry, reason=f'إلغاء تسليم صيانة #{self.pk}: {reason}',
                                            user=user)
            delivered_day = locked.delivered_at.date() if locked.delivered_at else None
            from apps.tenant.einvoicing.service_documents import cancel as cancel_document
            cancel_document(locked.service_invoice)
            type(self).objects.filter(pk=self.pk).update(
                status=self.STATUS_DONE, delivered_at=None, delivered_by=None, journal_entry=None,
                paid_amount=Decimal('0'), remaining_amount=Decimal('0'), pos_session=None,
                vat_rate=Decimal('0'), vat_amount=Decimal('0'), service_invoice=None, updated_at=timezone.now())
            if locked.technician_id and delivered_day:
                from apps.tenant.maintenance.commission_models import CommissionRecord
                CommissionRecord.objects.filter(user_id=locked.technician_id, period_start__lte=delivered_day,
                                                period_end__gte=delivered_day).delete()
            from apps.tenant.core.audit import _write
            _write('UPDATE', locked, changes={'إلغاء التسليم': [
                f'اتسلّمت {delivered_day or "—"}', f'رجعت جاهزة للتسليم (قيد عكسي {rev.reference if rev else "—"}) — '
                                                   f'السبب: {reason}']}, user=user)
            self.refresh_from_db()


# ---------------------------------------------------------------------------
# TicketPart
# ---------------------------------------------------------------------------
class TicketPart(models.Model):
    """
    A spare part used in a MaintenanceTicket.
    Stock is deducted immediately on save() using the FIFO engine.
    """
    ticket = models.ForeignKey(
        MaintenanceTicket, on_delete=models.CASCADE,
        related_name='parts', verbose_name=_('التذكرة')
    )
    product = models.ForeignKey(
        'inventory.Product', on_delete=models.PROTECT,
        related_name='ticket_parts', verbose_name=_('قطعة الغيار')
    )
    warehouse = models.ForeignKey(
        'inventory.Warehouse', on_delete=models.PROTECT,
        related_name='ticket_parts', verbose_name=_('مخزن السحب')
    )
    # For SERIALIZED products (e.g. a specific screen with IMEI-like serial)
    serial_item = models.ForeignKey(
        'inventory.SerialItem', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='ticket_parts',
        verbose_name=_('السيريال (للقطع المسروِلة)')
    )

    quantity = models.DecimalField(
        max_digits=18, decimal_places=4, default=Decimal('1'),
        verbose_name=_('الكمية')
    )
    selling_price = models.DecimalField(
        max_digits=18, decimal_places=2, verbose_name=_('سعر البيع للعميل')
    )
    # Filled automatically from FIFO on save
    actual_cost = models.DecimalField(
        max_digits=18, decimal_places=4, default=Decimal('0'),
        verbose_name=_('التكلفة الفعلية (من المخزون)')
    )
    # Flag to ensure stock is only deducted once
    stock_deducted = models.BooleanField(default=False, verbose_name=_('تم خصم المخزون'))
    # the part's cost out of stock into «صيانة تحت التنفيذ» while its ticket is open (Dr WIP / Cr inventory)
    wip_entry = models.ForeignKey('accounting.JournalEntry', on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='+', verbose_name=_('قيد تحت التنفيذ'))

    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _('قطعة غيار مستهلكة')
        verbose_name_plural = _('قطع الغيار المستهلكة في الصيانة')

    def __str__(self):
        return f"{self.product.name} × {self.quantity} ← تذكرة #{self.ticket_id}"

    CLOSED_MSG = 'التذكرة مقفولة (اتسلّمت أو اتلغت) — قطعها متتعدّلش.'

    def _ticket_status(self):
        return MaintenanceTicket.objects.filter(pk=self.ticket_id).values_list('status', flat=True).first()

    def save(self, *args, **kwargs):
        """Deduct inventory and calculate actual COGS on first save (atomic: no stock out without the part)."""
        with transaction.atomic():
            if self._ticket_status() in MaintenanceTicket.CLOSED_STATUSES:
                raise ValueError(self.CLOSED_MSG)
            first = not self.pk and not self.stock_deducted
            if first:
                self._deduct_stock()
            super().save(*args, **kwargs)
            if first:
                self.book_wip()

    def book_wip(self, user=None):
        """Dr «صيانة تحت التنفيذ» / Cr inventory at the part's FIFO cost, the day it is added: the stock and its
        ledger leave together, so an open ticket never makes the inventory differ from 1140. Once."""
        from apps.tenant.accounting.posting import post_entry
        from apps.tenant.services.journal_service import _get_system_account
        cost = Decimal(str(self.actual_cost or 0))
        if self.wip_entry_id or cost <= 0 or not self.pk:
            return None
        desc = f'قطعة {self.product.name} على تذكرة صيانة #{self.ticket_id} (تحت التنفيذ)'
        entry = post_entry(date=timezone.localdate(), reference=f'MNT-WIP-{self.ticket_id}-{self.pk}',
                           description=desc, lines=[(_get_system_account('1146'), cost, Decimal('0'), desc),
                                                    (_get_system_account('1140'), Decimal('0'), cost, desc)],
                           user=user, source=self.ticket)
        TicketPart.objects.filter(pk=self.pk).update(wip_entry=entry)
        self.wip_entry = entry
        return entry

    def delete(self, *args, **kwargs):
        """Removing a part of an open ticket puts its stock back (same cost / the same serial)."""
        with transaction.atomic():
            if self._ticket_status() in MaintenanceTicket.CLOSED_STATUSES:
                raise ValueError(self.CLOSED_MSG)
            if self.stock_deducted:
                self._return_stock()
            if self.wip_entry_id:                     # its cost goes back to stock in the ledger too
                from apps.tenant.services.journal_service import reverse_entry_if_active
                reverse_entry_if_active(self.wip_entry, reason=f'رجوع قطعة من تذكرة صيانة #{self.ticket_id}')
            return super().delete(*args, **kwargs)

    def _return_stock(self):
        from apps.tenant.inventory.models import SerialItem
        from apps.tenant.services.fifo_engine import add_inventory_batch
        product = self.product
        if product.product_type == 'SERVICE':
            return
        if product.product_type == 'SERIALIZED':
            if self.serial_item_id:
                serial = SerialItem.objects.select_for_update(of=('self',)).get(pk=self.serial_item_id)
                serial.is_sold = False
                serial.warehouse = self.warehouse
                serial.save()
            return
        if self.quantity and self.quantity > 0:
            unit_cost = unit(Decimal(self.actual_cost or 0) / self.quantity)
            add_inventory_batch(product=product, warehouse=self.warehouse, quantity=self.quantity,
                                unit_cost=unit_cost, reference=f'صيانة-#{self.ticket_id}', movement_type='RETURN_IN',
                                update_last_purchase_price=False,
                                notes=f'رجوع قطعة غيار من تذكرة صيانة #{self.ticket_id}')

    def _deduct_stock(self):
        """
        Deduct from inventory atomically.
        - SERIALIZED: marks the specific SerialItem as sold.
        - PRODUCT: consumes FIFO batches.
        - SERVICE: no stock action.
        """
        from apps.tenant.services.fifo_engine import consume_fifo_batches

        product = self.product
        if product.product_type == 'SERVICE':
            self.actual_cost = Decimal('0')
            self.stock_deducted = True
            return

        if product.product_type == 'SERIALIZED':
            from apps.tenant.inventory.models import SerialItem
            if not self.serial_item_id:
                raise ValueError(f'يجب تحديد السيريال للقطعة "{product.name}"')
            serial = SerialItem.objects.select_for_update(of=('self',)).get(pk=self.serial_item_id)
            if serial.is_sold:
                raise ValueError(f'هذا السيريال "{serial.serial_number}" تم بيعه بالفعل.')
            serial.is_sold = True            # its warehouse is kept: is_sold already takes it out of stock
            serial.save()
            self.serial_item = serial
            self.actual_cost = serial.actual_cost
            self.stock_deducted = True
            return

        # PRODUCT (TANGIBLE) — FIFO deduction
        consumptions = consume_fifo_batches(
            product=product,
            warehouse=self.warehouse,
            quantity_needed=self.quantity,
            reference=f'صيانة-#{self.ticket_id}',
            notes=f'استهلاك قطعة غيار في تذكرة صيانة #{self.ticket_id}'
        )
        self.actual_cost = unit(Decimal(str(sum(c['total_cost'] for c in consumptions))))
        self.stock_deducted = True


# ---------------------------------------------------------------------------
# Commission models — imported here so Django migrations discover them
# ---------------------------------------------------------------------------
from apps.tenant.maintenance.commission_models import CommissionRule, CommissionRecord  # noqa: E402, F401
