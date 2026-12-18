"""
Invoicing models: Invoice and InvoiceLine.

Invoice is the master document for both sales (POS/credit) and purchases.
InvoiceLine auto-calculates subtotal and tax on save().

Lifecycle:
  DRAFT → confirm_invoice() → POSTED (triggers FIFO + accounting)
  DRAFT → CANCELLED (no financial effects)
"""
from django.utils import timezone
from django.db import models
from apps.tenant.core.money import MoneyField, QtyField, line_amounts
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from decimal import Decimal
import datetime
from apps.tenant.core.usernames import display_username


# ---------------------------------------------------------------------------
# Auto-generate invoice numbers
# ---------------------------------------------------------------------------

def _generate_invoice_number(invoice_type: str, year: int = None) -> str:
    """
    Generates a sequential invoice number per type and year.
    Format: SALE-2024-00001, PUR-2024-00001, etc.

    Race-safe: uses the locked DocumentSequence counter (Invoice.save() calls this
    inside the same transaction as the INSERT). Seeded from the highest numeric
    suffix already used, so numbering keeps working past 99999 (no text sort).
    """
    from apps.tenant.core.sequences import next_sequence, max_numeric_suffix

    prefix_map = {
        'SALE': 'SALE',
        'PURCHASE': 'PUR',
        'RETURN_SALE': 'RSAL',
        'RETURN_PURCHASE': 'RPUR',
        'SERVICE': 'SRV',
        'RETURN_SERVICE': 'RSRV',
    }
    prefix = prefix_map.get(invoice_type, 'INV')
    year = year or timezone.localdate().year
    full_prefix = f'{prefix}-{year}-'
    num = next_sequence(
        f'INVOICE:{full_prefix}',
        seed=lambda: max_numeric_suffix(Invoice.objects.all(), 'invoice_number', full_prefix),
    )
    return f'{full_prefix}{num:05d}'


# ---------------------------------------------------------------------------
# POS Session (Cashier Shift)
# ---------------------------------------------------------------------------

class POSSession(models.Model):
    """
    Represents a Cashier Shift.
    A cashier opens a session with an initial cash amount in a specific treasury,
    does sales, and then closes the session with a final cash count.
    """
    OPEN = 'OPEN'
    CLOSED = 'CLOSED'
    STATUS_CHOICES = [
        (OPEN, 'مفتوحة'),
        (CLOSED, 'مغلقة'),
    ]

    branch = models.ForeignKey(
        'core.Branch', on_delete=models.PROTECT, related_name='pos_sessions', verbose_name='الفرع'
    )
    treasury = models.ForeignKey(
        'accounting.Treasury', on_delete=models.PROTECT, related_name='pos_sessions', verbose_name='الخزينة/الدرج'
    )
    user = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name='pos_sessions', verbose_name='الكاشير'
    )
    start_time = models.DateTimeField(auto_now_add=True, verbose_name='وقت الفتح')
    end_time = models.DateTimeField(null=True, blank=True, verbose_name='وقت الإغلاق')
    
    opening_balance = models.DecimalField(
        max_digits=18, decimal_places=4, default=Decimal('0'), verbose_name='رصيد الافتتاح (العهدة)'
    )
    closing_balance_expected = models.DecimalField(
        max_digits=18, decimal_places=4, default=Decimal('0'), verbose_name='الرصيد المتوقع'
    )
    closing_balance_actual = models.DecimalField(
        max_digits=18, decimal_places=4, default=Decimal('0'), verbose_name='الرصيد الفعلي'
    )
    difference = models.DecimalField(
        max_digits=18, decimal_places=4, default=Decimal('0'), verbose_name='العجز / الزيادة'
    )
    status = models.CharField(
        max_length=10, choices=STATUS_CHOICES, default=OPEN, verbose_name='الحالة'
    )
    notes = models.TextField(blank=True, verbose_name='ملاحظات')
    # Ledger entry of the closing difference (shift_services.post_shift_variance)
    variance_entry = models.ForeignKey(
        'accounting.JournalEntry', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+', verbose_name='قيد فرق الدرج'
    )
    variance_charged_to = models.CharField(
        max_length=10, blank=True, default='',
        choices=[('EXPENSE', 'مصروف على المحل'), ('CASHIER', 'محمّل على الكاشير')],
        verbose_name='تحميل الفرق'
    )

    class Meta:
        verbose_name = 'وردية نقاط البيع'
        verbose_name_plural = 'ورديات نقاط البيع'
        ordering = ['-start_time']

    def __str__(self):
        return f"وردية {display_username(self.user)} - {self.get_status_display()} ({self.start_time.strftime('%Y-%m-%d %H:%M')})"


# ---------------------------------------------------------------------------
# Invoice
# ---------------------------------------------------------------------------

class _TaxDisplay:
    """Display of a document's / a line's taxes — read from its tax lines (InvoiceLineTax / QuotationLineTax), the
    only place a tax lives (a print shows one row per tax)."""

    @property
    def add_rate(self):
        """A line: Σ its «تُضاف» rates (display); 0 for a line not saved yet."""
        if self.pk is None:
            return Decimal('0')
        return sum((t.rate for t in self.taxes.all() if t.kind == 'ADD'), Decimal('0'))

    @property
    def deduct_rate(self):
        """A line: its «تُخصم» rate (display); 0 for a line not saved yet."""
        if self.pk is None:
            return Decimal('0')
        return sum((t.rate for t in self.taxes.all() if t.kind == 'DEDUCT'), Decimal('0'))

    @property
    def tax_rows(self):
        """A document: [{'name', 'kind', 'rate', 'amount'}] one per tax type, in the types' order."""
        rows = {}
        for line in self.lines.prefetch_related('taxes__tax_type'):
            for t in line.taxes.all():
                r = rows.setdefault(t.tax_type_id, {'name': t.tax_type.name, 'kind': t.kind, 'rate': t.rate,
                                                    'amount': Decimal('0'), 'seq': (t.tax_type.sequence, t.tax_type_id)})
                r['amount'] += t.amount
        return sorted((r for r in rows.values() if r['amount']), key=lambda r: r['seq'])


class Invoice(_TaxDisplay, models.Model):
    """
    Master document for a sale or purchase transaction.

    For SALE invoices: Confirms → FIFO consumption + COGS entry + revenue entry
    For PURCHASE invoices: Confirms → FIFO batch creation + payable entry
    """
    SALE = 'SALE'
    PURCHASE = 'PURCHASE'
    RETURN_SALE = 'RETURN_SALE'
    RETURN_PURCHASE = 'RETURN_PURCHASE'
    # the tax document of a maintenance ticket / a rental (einvoicing.service_documents): no entry, no stock
    SERVICE = 'SERVICE'
    RETURN_SERVICE = 'RETURN_SERVICE'
    SERVICE_TYPES = (SERVICE, RETURN_SERVICE)
    # the documents the ETA receives: invoices (I) and credit notes (C) — a credit note counts negative
    ETA_INVOICE_TYPES = (SALE, SERVICE)
    CREDIT_NOTE_TYPES = (RETURN_SALE, RETURN_SERVICE)

    INVOICE_TYPE_CHOICES = [
        (SALE, 'فاتورة مبيعات'),
        (PURCHASE, 'فاتورة مشتريات'),
        (RETURN_SALE, 'مرتجع مبيعات'),
        (RETURN_PURCHASE, 'مرتجع مشتريات'),
        (SERVICE, 'فاتورة خدمة (صيانة / إيجار)'),
        (RETURN_SERVICE, 'إشعار دائن خدمة (إيجار)'),
    ]

    CASH = 'CASH'
    CREDIT = 'CREDIT'
    CARD = 'CARD'
    EWALLET = 'EWALLET'
    BANK_TRANSFER = 'BANK_TRANSFER'
    SPLIT = 'SPLIT'

    PAYMENT_TYPE_CHOICES = [
        (CASH, 'نقدي'),
        (CREDIT, 'آجل'),
        (CARD, 'بطاقة'),
        (EWALLET, 'محفظة إلكترونية'),
        (BANK_TRANSFER, 'تحويل بنكي'),
        (SPLIT, 'دفع متعدد/مركب'),
    ]

    DRAFT = 'DRAFT'
    POSTED = 'POSTED'
    CANCELLED = 'CANCELLED'

    STATUS_CHOICES = [
        (DRAFT, 'مسودة'),
        (POSTED, 'مرحّلة'),
        (CANCELLED, 'ملغاة'),
    ]

    invoice_number = models.CharField(
        max_length=30, unique=True, blank=True, verbose_name='رقم الفاتورة'
    )
    e_invoice_number = models.CharField(
        max_length=100, blank=True, null=True, verbose_name='رقم الفاتورة الإلكترونية'
    )
    invoice_type = models.CharField(
        max_length=20, choices=INVOICE_TYPE_CHOICES, verbose_name='نوع الفاتورة'
    )
    partner = models.ForeignKey(
        'partners.Partner',
        on_delete=models.PROTECT,
        related_name='invoices',
        verbose_name='الشريك (عميل/مورد)'
    )
    treasury = models.ForeignKey(
        'accounting.Treasury',
        on_delete=models.PROTECT,
        null=True, blank=True,
        related_name='invoices',
        verbose_name='الخزينة',
        help_text='تستخدم فقط في الفواتير النقدية'
    )
    ewallet = models.ForeignKey(
        'accounting.EWallet',
        on_delete=models.PROTECT,
        null=True, blank=True,
        related_name='invoices',
        verbose_name='المحفظة'
    )
    bank_account = models.ForeignKey(
        'accounting.BankAccount',
        on_delete=models.PROTECT,
        null=True, blank=True,
        related_name='invoices',
        verbose_name='الحساب البنكي'
    )
    insta_bank_account = models.ForeignKey(
        'accounting.BankAccount',
        on_delete=models.PROTECT,
        null=True, blank=True,
        related_name='insta_invoices',
        verbose_name='حساب إنستاباي / التحويل البنكي'
    )
    pos_machine = models.ForeignKey(
        'accounting.POSMachine',
        on_delete=models.PROTECT,
        null=True, blank=True,
        related_name='invoices',
        verbose_name='ماكينة الدفع الإلكتروني',
        help_text='تستخدم فقط في فواتير الدفع بالبطاقة'
    )
    branch = models.ForeignKey(
        'core.Branch',
        on_delete=models.PROTECT,
        related_name='invoices',
        verbose_name='الفرع'
    )
    warehouse = models.ForeignKey(
        'inventory.Warehouse',
        on_delete=models.PROTECT,
        related_name='invoices',
        verbose_name='المستودع'
    )
    date = models.DateField(verbose_name='تاريخ الفاتورة')
    due_date = models.DateField(null=True, blank=True, verbose_name='تاريخ الاستحقاق')
    payment_type = models.CharField(
        max_length=20, choices=PAYMENT_TYPE_CHOICES, default=CASH,
        verbose_name='طريقة الدفع'
    )
    paid_cash = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'), verbose_name='المبلغ النقدي')
    paid_card = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'), verbose_name='مبلغ البطاقة')
    paid_ewallet = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'), verbose_name='مبلغ المحفظة/إنستا باي')
    paid_bank = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'), verbose_name='مبلغ التحويل البنكي')
    paid_credit = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'), verbose_name='المبلغ الآجل')
    # POS cash rounding (SystemSetting.pos_cash_rounding): rounded cash due - exact cash due
    # (+ = collected more than due, - = less). total_amount stays exact; paid_cash is what
    # was actually collected; the difference is posted to account 5115.
    rounding_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'),
                                          verbose_name='فرق تقريب النقدية')

    status = models.CharField(
        max_length=15, choices=STATUS_CHOICES, default=DRAFT, verbose_name='الحالة'
    )
    cashier = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='cashier_invoices',
        verbose_name='الكاشير'
    )
    # where the invoice was made — set by every creation path (UNKNOWN = not said: no bonus); promotions read it
    SOURCE_POS, SOURCE_OFFICE, SOURCE_REP_APP, SOURCE_REP_SHORTAGE, SOURCE_UNKNOWN = (
        'POS', 'OFFICE', 'REP_APP', 'REP_SHORTAGE', 'UNKNOWN')
    # «بيع تالف / خردة» (invoicing.scrap_sale): the one sale a damaged-goods warehouse may make — its revenue on
    # «إيرادات بيع تالف وخردة», its cost on «تالف وهالك» (5250)
    SOURCE_SCRAP = 'SCRAP'
    SOURCE_CHOICES = [(SOURCE_POS, 'نقطة البيع'), (SOURCE_OFFICE, 'المكتب'), (SOURCE_REP_APP, 'تطبيق المندوب'),
                      (SOURCE_REP_SHORTAGE, 'فاتورة عجز مندوب'), (SOURCE_SCRAP, 'بيع تالف / خردة'),
                      (SOURCE_UNKNOWN, 'غير محدد')]
    source = models.CharField(max_length=12, choices=SOURCE_CHOICES, default=SOURCE_UNKNOWN, db_index=True,
                              verbose_name='مصدر الفاتورة')
    pos_session = models.ForeignKey(
        POSSession,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='invoices',
        verbose_name='وردية نقطة البيع'
    )
    eta_uuid = models.CharField(max_length=100, blank=True, null=True)
    eta_status = models.CharField(max_length=50, blank=True, null=True)

    sales_rep = models.ForeignKey(
        'invoicing.SalesRep', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='invoices', verbose_name='المندوب'
    )
    purchase_order = models.ForeignKey(
        'invoicing.PurchaseOrder', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='invoices', verbose_name='أمر الشراء'
    )
    parent_invoice = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='return_invoices',
        verbose_name='الفاتورة الأصلية (للمرتجعات)'
    )

    # a linked return: what its credit part closed on its own invoice when it was posted — the rest is «تحت الحساب»
    # (written by accounting.allocation_services.close_on_parent only)
    closed_on_parent = MoneyField(default=Decimal('0'), editable=False, verbose_name='اتقفل على فاتورته')

    # Financial totals (auto-calculated from lines)
    subtotal = MoneyField(
        default=Decimal('0'),
        verbose_name='إجمالي قبل الضريبة'
    )
    discount_percentage = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal('0'),
        verbose_name='نسبة الخصم الإجمالي (%)'
    )
    discount_amount = MoneyField(
        default=Decimal('0'),
        verbose_name='قيمة الخصم'
    )
    tax_amount = MoneyField(
        default=Decimal('0'),
        verbose_name='ضريبة القيمة المضافة'
    )
    wht_amount = MoneyField(
        default=Decimal('0'),
        verbose_name='قيمة الخصم والإضافة'
    )
    total_amount = MoneyField(
        default=Decimal('0'),
        verbose_name='الإجمالي النهائي'
    )

    # «الخصم والإضافة» of the document: ONE deducted tax (the partner's default, changeable) — line_taxes
    deduct_tax = models.ForeignKey('accounting.TaxType', on_delete=models.PROTECT, null=True, blank=True,
                                   related_name='+', verbose_name='الخصم والإضافة')

    # Accounting link
    journal_entry = models.ForeignKey(
        'accounting.JournalEntry',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='invoices',
        verbose_name='القيد المحاسبي'
    )
    notes = models.TextField(blank=True, verbose_name='ملاحظات')
    # أسباب الحركات (core.reasons): a sale return's, an invoice cancellation's — empty on older ones («غير محدد»)
    return_reason = models.ForeignKey('core.ReasonCode', on_delete=models.PROTECT, null=True, blank=True,
                                      related_name='+', verbose_name='سبب المرتجع')
    cancel_reason = models.ForeignKey('core.ReasonCode', on_delete=models.PROTECT, null=True, blank=True,
                                      related_name='+', verbose_name='سبب الإلغاء')
    idempotency_key = models.UUIDField(null=True, blank=True, editable=False, verbose_name='مفتاح منع التكرار')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'فاتورة'
        verbose_name_plural = 'الفواتير'
        ordering = ['-date', '-created_at']
        permissions = [
            ('add_purchase_invoice', 'إنشاء فواتير ومرتجعات الشراء'),
            ('add_sales_return', 'عمل مرتجع مبيعات'),
            ('add_sales_return_no_invoice', 'مرتجع مبيعات بدون فاتورة (رصيد أول المدة)'),
            ('cancel_invoice', 'إلغاء فاتورة مرحلة'),
            ('add_rep_shortage_invoice', 'فاتورة عجز مندوب (بيع عجز العربية / توالفها على «عجز مبيعات»)'),
            ('view_rep_shortage_report', 'تقرير فواتير عجز المناديب (مبالغ على موظفين بأسمائهم)'),
            ('override_overdue_block', 'تجاوز حد ائتمان العميل في البيع الآجل'),
            ('add_office_sale', 'فاتورة بيع من المكتب'),
            ('change_office_sale_price', 'تعديل السعر في فاتورة بيع المكتب'),
        ]
        indexes = [
            models.Index(fields=['-date', '-created_at'], name='inv_date_created_idx'),
            models.Index(fields=['invoice_type', '-date'], name='inv_type_date_idx'),
            models.Index(fields=['status', '-date'], name='inv_status_date_idx'),
            models.Index(fields=['payment_type', '-date'], name='inv_pay_date_idx'),
            models.Index(fields=['branch', '-date'], name='inv_branch_date_idx'),
            models.Index(fields=['pos_session', 'status'], name='inv_pos_session_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['idempotency_key'],
                condition=models.Q(idempotency_key__isnull=False),
                name='uniq_invoice_idempotency_key',
            ),
        ]

    def __str__(self):
        return f'{self.invoice_number} | {self.get_invoice_type_display()} | {self.total_amount}'

    # figures and parties of a posted invoice: changed only by cancelling it (reversal) or a return
    LOCKED_WHEN_POSTED = ('invoice_type', 'partner_id', 'branch_id', 'warehouse_id', 'date', 'subtotal',
                          'discount_amount', 'tax_amount', 'wht_amount', 'total_amount')
    POSTED_LOCKED_MSG = 'الفاتورة مرحّلة ومينفعش تتعدّل — الغيها أو اعمل مرتجع.'

    def _check_posted_unchanged(self, update_fields=None):
        fields = [f for f in self.LOCKED_WHEN_POSTED
                  if update_fields is None or f in update_fields or f.removesuffix('_id') in update_fields]
        if not fields:
            return
        orig = Invoice.objects.filter(pk=self.pk).values('status', *fields).first()
        if orig and orig['status'] == self.POSTED and any(orig[f] != getattr(self, f) for f in fields):
            raise ValidationError(self.POSTED_LOCKED_MSG)

    def save(self, *args, **kwargs):
        """Auto-generate invoice number if not set."""
        if self.pk and not self._state.adding:
            self._check_posted_unchanged(kwargs.get('update_fields'))

        if not self.invoice_number:
            from django.db import transaction
            # Allocate the number and INSERT in one transaction so the sequence
            # row lock is held until the invoice is committed.
            with transaction.atomic():
                self.invoice_number = _generate_invoice_number(
                    self.invoice_type, (self.date or timezone.localdate()).year)
                super().save(*args, **kwargs)
            return
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.status == self.POSTED:
            raise ValidationError('لا يمكن حذف فاتورة مرحّلة.')
        return super().delete(*args, **kwargs)

    @property
    def total_due(self):
        """What the partner owes / is owed: the net + the added taxes − the deducted taxes (= total_amount, the sum
        of the lines' figures written by line_taxes) — every payment check, credit_part, the credit limit and
        open_invoices read this figure."""
        return self.total_amount

    @property
    def is_credit_note(self):
        return self.invoice_type in self.CREDIT_NOTE_TYPES

    @property
    def is_scrap_sale(self):
        """«بيع تالف / خردة»: a sale from a damaged-goods warehouse (invoicing.scrap_sale)."""
        return self.invoice_type == self.SALE and self.source == self.SOURCE_SCRAP

    @property
    def gross_subtotal(self):
        """Returns gross total before discounts."""
        return (self.subtotal or Decimal('0')) + (self.discount_amount or Decimal('0'))

    @property
    def is_fully_returned(self):
        if self.invoice_type in [self.RETURN_SALE, self.RETURN_PURCHASE]:
            return False
        lines = list(self.lines.all())
        if not lines:
            return False
        return all(line.quantity <= line.returned_quantity for line in lines)

    @property
    def is_partially_returned(self):
        if self.invoice_type in [self.RETURN_SALE, self.RETURN_PURCHASE]:
            return False
        lines = list(self.lines.all())
        if not lines:
            return False
        has_any = any(line.returned_quantity > 0 for line in lines)
        return has_any and not self.is_fully_returned

    def recalculate_totals(self):
        """The summary (lines' and header's taxes and totals) from the lines and their tax lines — written by
        line_taxes.write_summary only."""
        from .line_taxes import write_summary
        write_summary(self)

    def clean(self):
        if self.pk:
            try:
                orig = Invoice.objects.get(pk=self.pk)
                if orig.status == self.POSTED:
                    raise ValidationError('لا يمكن تعديل فاتورة مرحّلة.')
            except Invoice.DoesNotExist:
                pass

        if self.status == self.POSTED:
            if not self.pk or not self.lines.exists():
                raise ValidationError('لا يمكن ترحيل فاتورة بدون بنود.')
        # (حد ائتمان العميل: the posting gate — credit_control.check_credit_limit)


# ---------------------------------------------------------------------------
# InvoiceLine
# ---------------------------------------------------------------------------

class InvoiceLine(_TaxDisplay, models.Model):
    """
    One line item on an Invoice.

    Auto-calculates on save():
      subtotal = quantity * unit_price * (1 - discount_pct/100)
      (its taxes: InvoiceLineTax rows, from the engine — line_taxes)

    cogs_amount is filled by the FIFO engine when confirming SALE invoices.
    """
    invoice = models.ForeignKey(
        Invoice,
        on_delete=models.CASCADE,
        related_name='lines',
        verbose_name='الفاتورة'
    )
    product = models.ForeignKey(
        'inventory.Product',
        on_delete=models.PROTECT,
        related_name='invoice_lines',
        verbose_name='المنتج'
    )
    serial_item = models.ForeignKey(
        'inventory.SerialItem',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='invoice_lines',
        verbose_name='السيريال (للمنتجات المسروِلة)'
    )
    quantity = models.DecimalField(
        max_digits=18, decimal_places=4, verbose_name='الكمية'
    )
    returned_quantity = models.DecimalField(
        max_digits=18, decimal_places=4, default=Decimal('0'),
        verbose_name='الكمية المرتجعة مسبقاً'
    )
    original_line = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='return_lines',
        verbose_name='سطر الفاتورة الأصلية (للمرتجعات)'
    )
    unit_price = models.DecimalField(
        max_digits=18, decimal_places=4, verbose_name='سعر الوحدة'
    )
    # a sale line: the price of the customer's / branch's price list for this unit when it was sold (the price
    # before any change by hand) — empty on older lines
    list_price = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True,
                                     verbose_name='سعر القايمة وقت البيع')
    discount_fixed = models.DecimalField(
        max_digits=18, decimal_places=4, null=True, blank=True,
        verbose_name='خصم بمبلغ ثابت (لو متحدد بيتاخد بدل النسبة)'
    )
    discount_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal('0'),
        verbose_name='نسبة الخصم %'
    )
    uom = models.ForeignKey(
        'inventory.ProductUoM',
        null=True,
        on_delete=models.SET_NULL,
        verbose_name='وحدة القياس'
    )
    # the unit's factor when the line was written: returns / cancellations / reports use THIS one even if
    # the product's unit is changed or deleted later (null = old line, falls back to the unit)
    conversion_factor = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True,
                                            verbose_name='معامل التحويل وقت البيع')
    # Optional expiry date entered on the purchase screen (SystemSetting.enable_expiry_tracking);
    # copied onto the InventoryBatch created when the purchase is confirmed.
    expiry_date = models.DateField(null=True, blank=True, verbose_name='تاريخ الصلاحية')
    discount_amount = MoneyField(
        default=Decimal('0'),
        verbose_name='قيمة الخصم'
    )

    subtotal = MoneyField(
        default=Decimal('0'),
        verbose_name='الإجمالي (بعد خصم، قبل ضريبة)'
    )
    tax_amount = MoneyField(
        default=Decimal('0'),
        verbose_name='قيمة الضريبة'
    )
    wht_amount = MoneyField(
        default=Decimal('0'),
        verbose_name='قيمة الخصم والإضافة'
    )
    total_amount = MoneyField(
        default=Decimal('0'),
        verbose_name='الإجمالي النهائي'
    )

    # a customer return line: SOUND goes back into the van and is sold again; DAMAGED goes to the rep's
    # «توالف العربية» (never sold) until it is unloaded to the damaged-goods warehouse and written off
    SOUND, DAMAGED = 'SOUND', 'DAMAGED'
    CONDITION_CHOICES = [(SOUND, 'سليم — يتباع تاني'), (DAMAGED, 'تالف')]
    return_condition = models.CharField(max_length=10, choices=CONDITION_CHOICES, default=SOUND,
                                        verbose_name='حالة المرتجع')
    # «🎁 بونص»: a free line of a promotion (unit_price = the customer's price, discount 100% → net 0, tax 0); its
    # FIFO cost goes to «مصروف عروض وبونص». The rule is snapshotted at posting (returns read it, not the promotion).
    is_bonus = models.BooleanField(default=False, db_index=True, verbose_name='بونص')
    # a discount above SystemSetting.discount_reason_above_pct: why (core.reasons)
    discount_reason = models.ForeignKey('core.ReasonCode', on_delete=models.PROTECT, null=True, blank=True,
                                        related_name='+', verbose_name='سبب الخصم')
    promotion = models.ForeignKey('pricing.Promotion', on_delete=models.PROTECT, null=True, blank=True,
                                  related_name='invoice_lines', verbose_name='العرض')
    bonus_buy_qty = QtyField(max_digits=18, decimal_places=4, null=True, blank=True,
                             verbose_name='كمية الشرط وقت الترحيل')
    bonus_free_qty = QtyField(max_digits=18, decimal_places=4, null=True, blank=True,
                              verbose_name='كمية البونص وقت الترحيل')
    bonus_max = QtyField(max_digits=18, decimal_places=4, null=True, blank=True,
                         verbose_name='أقصى بونص في الفاتورة وقت الترحيل (فاضي = مفيش حد)')
    # the warehouse the goods of this line really entered (a return) or left (a sale) — for a damaged return
    # the damaged-goods warehouse, not the invoice's; a cancel undoes the move there. Null on old lines.
    stock_warehouse = models.ForeignKey('inventory.Warehouse', on_delete=models.PROTECT, null=True, blank=True,
                                        related_name='+', verbose_name='المخزن الفعلي للحركة')

    # Filled by FIFO engine during invoice confirmation
    cogs_amount = models.DecimalField(
        max_digits=18, decimal_places=4, default=Decimal('0'),
        verbose_name='تكلفة البضاعة المباعة'
    )

    class Meta:
        verbose_name = 'بند فاتورة'
        verbose_name_plural = 'بنود الفاتورة'
        indexes = [
            models.Index(fields=['invoice', 'returned_quantity'], name='invline_inv_ret_idx'),
        ]

    def __str__(self):
        return f'{self.product.name} × {self.quantity} @ {self.unit_price}'

    @property
    def factor(self):
        """Base units per one unit of this line (the factor saved on the line, else its unit's)."""
        if self.conversion_factor:
            return self.conversion_factor
        return (self.uom.conversion_factor or Decimal('1')) if self.uom_id and self.uom else Decimal('1')

    @property
    def base_quantity(self):
        return (self.quantity or Decimal('0')) * self.factor

    # after posting only these are written (COGS by the FIFO engine, returned qty by returns)
    POSTED_WRITABLE = frozenset({'cogs_amount', 'returned_quantity'})

    def _invoice_status(self):
        if not self.invoice_id:
            return None
        return Invoice.objects.filter(pk=self.invoice_id).values_list('status', flat=True).first()

    def _check_invoice_open(self, update_fields=None):
        if getattr(self, '_allow_posted_edit', False):
            return
        if self._invoice_status() != Invoice.POSTED:
            return
        if not self._state.adding and update_fields is not None and set(update_fields) <= self.POSTED_WRITABLE:
            return
        raise ValidationError(Invoice.POSTED_LOCKED_MSG)

    def delete(self, *args, **kwargs):
        if not getattr(self, '_allow_posted_edit', False) and self._invoice_status() == Invoice.POSTED:
            raise ValidationError(Invoice.POSTED_LOCKED_MSG)
        return super().delete(*args, **kwargs)

    @property
    def display_unit_name(self):
        if getattr(self, '_custom_display_unit_name', None):
            return self._custom_display_unit_name
        if self.uom and getattr(self.uom, 'uom', None):
            return self.uom.uom.name
        if self.product:
            return getattr(self.product, 'pos_unit_name', None) or self.product.get_unit_display() or ''
        return ''

    @display_unit_name.setter
    def display_unit_name(self, value):
        self._custom_display_unit_name = value

    def save(self, *args, **kwargs):
        """
        Auto-calculate financial figures before saving.

        subtotal = quantity × unit_price × (1 - discount_pct/100)
        discount_amount = quantity × unit_price × (discount_pct/100)
        (tax_amount / wht_amount / total_amount: the summary of its tax lines — line_taxes.write_summary)
        """
        update_fields = kwargs.get('update_fields')
        self._check_invoice_open(update_fields)
        if update_fields is not None:            # a partial write (cogs / returned qty): figures stay as stored
            return super().save(*args, **kwargs)
        self.conversion_factor = (self.uom.conversion_factor or Decimal('1')) if self.uom_id and self.uom \
            else Decimal('1')
        # money to 2 places, once, from exact inputs (core.money.line_amounts - the van cart uses the same);
        # a fixed discount (e.g. 50 EGP) wins over the %, which is then display only
        a = line_amounts(self.quantity, self.unit_price, discount_pct=self.discount_pct,
                         discount_fixed=self.discount_fixed)
        self.discount_amount, self.subtotal = a['discount'], a['subtotal']
        super().save(*args, **kwargs)

    def clean(self):
        if self.quantity is not None and self.quantity <= 0:
            raise ValidationError('الكمية يجب أن تكون أكبر من صفر.')
        if self.unit_price is not None and self.unit_price < 0:
            raise ValidationError('سعر الوحدة لا يمكن أن يكون سالباً.')
        if self.discount_pct is not None and (self.discount_pct < 0 or self.discount_pct > 100):
            raise ValidationError('نسبة الخصم يجب أن تكون بين 0 و 100.')

        try:
            if self.invoice_id and self.product_id and self.quantity:
                if self.invoice.invoice_type in [Invoice.SALE, Invoice.RETURN_PURCHASE]:
                    from apps.tenant.inventory.availability import available_qty, negative_allowed
                    if not negative_allowed(self.product):       # the one rule (inventory.availability)
                        # the whole stock: whether expired batches may be sold is judged when posting
                        available = available_qty(self.product, self.invoice.warehouse, exclude_expired=False)
                        if self.base_quantity > available:       # stock is kept in base units
                            from apps.tenant.core.decorators import is_admin_user
                            is_manager = bool(self.invoice.cashier) and is_admin_user(self.invoice.cashier)
                            if not is_manager:
                                raise ValidationError(f'الكمية المطلوبة ({self.base_quantity}) تتجاوز المخزون المتاح ({available}) للمنتج {self.product.name} وغير مسموح بالسحب بالسالب.')
        except ValidationError:
            raise
        except (Invoice.DoesNotExist, AttributeError, TypeError) as exc:
            # Related invoice/warehouse not resolvable yet; the FIFO engine re-validates
            # stock on confirmation, so skipping here is safe.
            import logging
            logging.getLogger(__name__).debug('InvoiceLine.clean stock check skipped: %s', exc)


# ---------------------------------------------------------------------------
# Quotation & QuotationLine (عروض الأسعار)
# ---------------------------------------------------------------------------

def _generate_quotation_number(date=None) -> str:
    """
    Generates a sequential quotation number (race-safe, see core.sequences).
    Format: QUOTE-2026-00001
    """
    from apps.tenant.core.sequences import next_sequence, max_numeric_suffix

    year = (date or timezone.localdate()).year           # the quotation's own year
    full_prefix = f'QUOTE-{year}-'
    num = next_sequence(
        f'QUOTATION:{full_prefix}',
        seed=lambda: max_numeric_suffix(Quotation.objects.all(), 'quotation_number', full_prefix),
    )
    return f'{full_prefix}{num:05d}'




class Quotation(_TaxDisplay, models.Model):
    """
    Price Offer / Quotation Model.
    Supports tax dimension (VAT, WHT), optional expiry date, stock deduction on posting for non-services,
    editing, deletion, and conversion into a Sales Invoice.
    """
    DRAFT = 'DRAFT'
    POSTED = 'POSTED'
    CONVERTED = 'CONVERTED'
    CANCELLED = 'CANCELLED'

    STATUS_CHOICES = [
        (DRAFT, 'مسودة'),
        (POSTED, 'مرحّل (مؤكد)'),
        (CONVERTED, 'محوّل إلى فاتورة'),
        (CANCELLED, 'ملغى'),
    ]

    quotation_number = models.CharField(
        max_length=30, unique=True, blank=True, verbose_name='رقم عرض السعر'
    )
    partner = models.ForeignKey(
        'partners.Partner',
        on_delete=models.PROTECT,
        related_name='quotations',
        verbose_name='العميل'
    )
    branch = models.ForeignKey(
        'core.Branch',
        on_delete=models.PROTECT,
        related_name='quotations',
        verbose_name='الفرع'
    )
    warehouse = models.ForeignKey(
        'inventory.Warehouse',
        on_delete=models.PROTECT,
        related_name='quotations',
        verbose_name='المستودع'
    )
    date = models.DateField(default=timezone.localdate, verbose_name='تاريخ العرض')
    valid_until = models.DateField(null=True, blank=True, verbose_name='تاريخ انقضاء الصلاحية (اختياري)')
    status = models.CharField(
        max_length=15, choices=STATUS_CHOICES, default=DRAFT, verbose_name='الحالة'
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='quotations',
        verbose_name='أنشئ بواسطة'
    )
    converted_invoice = models.ForeignKey(
        Invoice,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='source_quotations',
        verbose_name='الفاتورة المحول إليها'
    )
    deduct_tax = models.ForeignKey('accounting.TaxType', on_delete=models.PROTECT, null=True, blank=True,
                                   related_name='+', verbose_name='الخصم والإضافة')

    # Financial and Tax Totals
    subtotal = MoneyField(
        default=Decimal('0'),
        verbose_name='إجمالي قبل الضريبة'
    )
    discount_percentage = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal('0'),
        verbose_name='نسبة الخصم الإجمالي (%)'
    )
    discount_amount = MoneyField(
        default=Decimal('0'),
        verbose_name='قيمة الخصم'
    )
    tax_amount = MoneyField(
        default=Decimal('0'),
        verbose_name='ضريبة القيمة المضافة'
    )
    wht_amount = MoneyField(
        default=Decimal('0'),
        verbose_name='قيمة الخصم والإضافة'
    )
    total_amount = MoneyField(
        default=Decimal('0'),
        verbose_name='الإجمالي النهائي'
    )

    notes = models.TextField(blank=True, verbose_name='ملاحظات وشروط العرض')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'عرض سعر'
        verbose_name_plural = 'عروض الأسعار'
        ordering = ['-date', '-created_at']

    def __str__(self):
        return f'{self.quotation_number} | {self.partner.name} | {self.total_amount}'

    def save(self, *args, **kwargs):
        if not self.quotation_number:
            from django.db import transaction
            with transaction.atomic():
                self.quotation_number = _generate_quotation_number(self.date)
                super().save(*args, **kwargs)
            return
        super().save(*args, **kwargs)

    def recalculate_totals(self):
        """The summary (lines' and header's taxes and totals) from the lines and their tax lines — written by
        line_taxes.write_summary only."""
        from .line_taxes import write_summary
        write_summary(self)

    def confirm_quotation(self):
        """
        Confirms the quotation (DRAFT -> POSTED).

        A quotation is a price offer only: confirming it does NOT move stock and
        does NOT create any accounting entry. Stock is deducted (with COGS) only
        when the quotation is converted into a SALE invoice and that invoice is posted.
        """
        if self.status == self.POSTED:
            return
        if self.status != self.DRAFT:
            raise ValidationError(
                f'لا يمكن تأكيد عرض السعر لأنه في حالة "{self.get_status_display()}".'
            )
        if not self.lines.exists():
            raise ValidationError('لا يمكن تأكيد عرض سعر بدون بنود.')
        self.status = self.POSTED
        self.save(update_fields=['status', 'updated_at'])

    def convert_to_invoice(self, user=None):
        """«تحويل»: the office invoice's path (invoicing.office_sale.convert_quotation) — returns the POSTED invoice;
        an already converted quotation returns its invoice."""
        from .office_sale import convert_quotation
        if self.status == self.CONVERTED and self.converted_invoice_id:
            return self.converted_invoice
        return convert_quotation(self, user or self.created_by)


class QuotationLine(_TaxDisplay, models.Model):
    """
    Line item for a Quotation with full tax layer support.
    """
    quotation = models.ForeignKey(
        Quotation,
        on_delete=models.CASCADE,
        related_name='lines',
        verbose_name='عرض السعر'
    )
    product = models.ForeignKey(
        'inventory.Product',
        on_delete=models.PROTECT,
        related_name='quotation_lines',
        verbose_name='المنتج/الخدمة'
    )
    quantity = models.DecimalField(
        max_digits=18, decimal_places=4, verbose_name='الكمية'
    )
    unit_price = models.DecimalField(
        max_digits=18, decimal_places=4, verbose_name='سعر الوحدة'
    )
    discount_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal('0'),
        verbose_name='نسبة الخصم %'
    )
    uom = models.ForeignKey(
        'inventory.ProductUoM',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        verbose_name='وحدة القياس'
    )
    conversion_factor = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True,
                                            verbose_name='معامل التحويل وقت العرض')
    discount_amount = MoneyField(
        default=Decimal('0'),
        verbose_name='قيمة الخصم'
    )
    subtotal = MoneyField(
        default=Decimal('0'),
        verbose_name='الإجمالي (بعد الخصم، قبل الضريبة)'
    )
    tax_amount = MoneyField(
        default=Decimal('0'),
        verbose_name='قيمة ضريبة القيمة المضافة'
    )
    wht_amount = MoneyField(
        default=Decimal('0'),
        verbose_name='قيمة ضريبة الخصم والإضافة'
    )
    total_amount = MoneyField(
        default=Decimal('0'),
        verbose_name='الإجمالي النهائي'
    )

    class Meta:
        verbose_name = 'بند عرض سعر'
        verbose_name_plural = 'بنود عرض السعر'

    def __str__(self):
        return f'{self.product.name} × {self.quantity} @ {self.unit_price}'

    @property
    def unit_name(self):
        if self.uom and getattr(self.uom, 'uom', None):
            return self.uom.uom.name
        if self.product:
            return self.product.get_unit_display()
        return 'قطعة'

    @property
    def base_quantity(self):
        return (self.quantity or Decimal('0')) * (self.conversion_factor or Decimal('1'))

    def save(self, *args, **kwargs):
        # the unit's factor when the line was written (like InvoiceLine): the quotation keeps its quantities
        # right even if the product's unit changes or is removed later
        if self.uom_id and self.uom and self.uom.conversion_factor:
            self.conversion_factor = self.uom.conversion_factor
        elif not self.conversion_factor:
            self.conversion_factor = Decimal('1')
        a = line_amounts(self.quantity, self.unit_price, discount_pct=self.discount_pct)   # same rule as InvoiceLine
        self.discount_amount, self.subtotal = a['discount'], a['subtotal']
        super().save(*args, **kwargs)



class PurchaseOrder(models.Model):
    """أمر شراء لمورد. بيتحول لفاتورة شراء (كلها أو جزء)؛ الفاتورة المرتبطة بتحدّث الكميات المستلمة."""
    DRAFT = 'DRAFT'
    SENT = 'SENT'
    PARTIAL = 'PARTIAL'
    RECEIVED = 'RECEIVED'
    CANCELLED = 'CANCELLED'
    STATUS_CHOICES = ((DRAFT, 'مسودة'), (SENT, 'اتبعت للمورد'), (PARTIAL, 'مستلم جزئياً'), (RECEIVED, 'مستلم بالكامل'),
                      (CANCELLED, 'ملغي'))
    OPEN_STATUSES = (DRAFT, SENT, PARTIAL)

    number = models.CharField(max_length=30, unique=True, editable=False, verbose_name='رقم أمر الشراء')
    date = models.DateField(default=timezone.localdate, verbose_name='التاريخ')
    supplier = models.ForeignKey('partners.Partner', on_delete=models.PROTECT, related_name='purchase_orders',
                                 verbose_name='المورد')
    branch = models.ForeignKey('core.Branch', on_delete=models.PROTECT, related_name='purchase_orders', verbose_name='الفرع')
    warehouse = models.ForeignKey('inventory.Warehouse', on_delete=models.PROTECT, related_name='purchase_orders',
                                  verbose_name='المخزن')
    expected_date = models.DateField(null=True, blank=True, verbose_name='ميعاد الاستلام المتوقع')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=DRAFT, db_index=True, verbose_name='الحالة')
    notes = models.TextField(blank=True, default='', verbose_name='ملاحظات')
    created_by = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                   verbose_name='بواسطة')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'أمر شراء'
        verbose_name_plural = 'أوامر الشراء'
        ordering = ['-date', '-id']

    def __str__(self):
        return f'{self.number} — {self.supplier}'

    def save(self, *args, **kwargs):
        if not self.number:
            from django.db import transaction
            from apps.tenant.core.sequences import max_numeric_suffix, next_sequence
            prefix = f'PO-{(self.date or timezone.localdate()).year}-'
            with transaction.atomic():
                n = next_sequence(f'purchase_order:{prefix}',
                                  seed=lambda: max_numeric_suffix(PurchaseOrder.objects.all(), 'number', prefix))
                self.number = f'{prefix}{n:05d}'
                return super().save(*args, **kwargs)
        return super().save(*args, **kwargs)


class PurchaseOrderLine(models.Model):
    order = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name='lines', verbose_name='أمر الشراء')
    product = models.ForeignKey('inventory.Product', on_delete=models.PROTECT, related_name='purchase_order_lines',
                                verbose_name='الصنف')
    uom = models.ForeignKey('inventory.ProductUoM', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                            verbose_name='الوحدة')
    quantity = models.DecimalField(max_digits=14, decimal_places=3, verbose_name='الكمية المطلوبة')
    unit_price = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal('0'), verbose_name='السعر المتوقع')
    received_quantity = models.DecimalField(max_digits=14, decimal_places=3, default=Decimal('0'), verbose_name='المستلم')

    class Meta:
        verbose_name = 'بند أمر شراء'
        verbose_name_plural = 'بنود أوامر الشراء'

    @property
    def remaining(self):
        return max(self.quantity - self.received_quantity, Decimal('0'))


class SalesRep(models.Model):
    """مندوب مبيعات: موظف ليه مخزن عربية، ونسبة عمولة على صافي مبيعاته، وتارجت شهري.
    فواتير نقطة البيع اللي بيعملها بتتعلّم باسمه لوحدها (Invoice.sales_rep)."""
    employee = models.OneToOneField('core.Employee', on_delete=models.CASCADE, related_name='sales_rep',
                                    verbose_name='الموظف')
    van_warehouse = models.ForeignKey('inventory.Warehouse', on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='sales_reps', verbose_name='مخزن العربية')
    commission_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0'),
                                          verbose_name='نسبة العمولة %')
    monthly_target = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'),
                                         verbose_name='التارجت الشهري')
    # the most the rep's credit sales may still owe at once (rep_services.rep_credit_exposure); blank = no limit
    credit_limit = MoneyField(null=True, blank=True, verbose_name='حد الآجل')
    treasury = models.ForeignKey('accounting.Treasury', on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='sales_reps', verbose_name='خزنة المندوب')
    source_warehouse = models.ForeignKey('inventory.Warehouse', on_delete=models.SET_NULL, null=True, blank=True,
                                         related_name='+', verbose_name='المخزن اللي بيحمّل منه')
    # «توالف العربية»: damaged customer returns wait here (is_damaged — never sold) until they are unloaded to
    # the damaged-goods warehouse and written off. Created by van_services.ensure_rep_setup with the van.
    van_damaged_warehouse = models.ForeignKey('inventory.Warehouse', on_delete=models.SET_NULL, null=True, blank=True,
                                              related_name='+', verbose_name='توالف العربية')
    is_active = models.BooleanField(default=True, verbose_name='نشط')

    class Meta:
        verbose_name = 'مندوب مبيعات'
        verbose_name_plural = 'مناديب المبيعات'
        permissions = [('use_rep_app', 'واجهة المندوب على الموبايل (بيع، تحصيل، طلب تحميل وتفريغ)'),
                       ('set_rep_credit_limit', 'تحديد حد الآجل للمناديب'),
                       ('view_rep_aging', 'تقرير أعمار ديون المناديب'),
                       ('manage_rep_routes', 'تخصيص العملاء للمناديب وخطوط السير'),
                       ('view_rep_visits', 'تقرير التزام زيارات المناديب'),
                       ('view_rep_dashboard', 'لوحة المناديب (متابعة اليوم)')]

    def __str__(self):
        return self.employee.user.get_full_name() or self.employee.user.username


class RouteStop(models.Model):
    """خط السير: the customer the rep visits on a weekday, in ``sequence`` order. Weekdays in the Egyptian order
    (0 = السبت … 6 = الجمعة; route_services.route_weekday converts a date). The customer is the rep's
    (partner.sales_rep) and active — route_services keeps it so."""
    SATURDAY, SUNDAY, MONDAY, TUESDAY, WEDNESDAY, THURSDAY, FRIDAY = range(7)
    WEEKDAY_CHOICES = [(0, 'السبت'), (1, 'الأحد'), (2, 'الاتنين'), (3, 'التلات'), (4, 'الأربع'), (5, 'الخميس'),
                       (6, 'الجمعة')]
    rep = models.ForeignKey(SalesRep, on_delete=models.CASCADE, related_name='route_stops', verbose_name='المندوب')
    partner = models.ForeignKey('partners.Partner', on_delete=models.CASCADE, related_name='route_stops',
                                verbose_name='العميل')
    weekday = models.PositiveSmallIntegerField(choices=WEEKDAY_CHOICES, verbose_name='اليوم')
    sequence = models.PositiveIntegerField(default=0, verbose_name='الترتيب')

    class Meta:
        verbose_name = 'زيارة في خط السير'
        verbose_name_plural = 'خطوط السير'
        ordering = ['rep', 'weekday', 'sequence', 'id']
        constraints = [models.UniqueConstraint(fields=['rep', 'weekday', 'partner'], name='uniq_route_stop')]

    def __str__(self):
        return f'{self.rep} — {self.get_weekday_display()} — {self.partner}'


class RepVisit(models.Model):
    """A visit with NO sale and NO collection: why («مفيش بيع»). One per rep, customer and day (editable that day).
    A sale or a collection is never stored here — route_services.visit_status reads them from the invoices and
    receipts, so cancelling an invoice updates the status by itself."""
    CLOSED, OWNER_AWAY, NO_NEED, REFUSED, OTHER = 'CLOSED', 'OWNER_AWAY', 'NO_NEED', 'REFUSED', 'OTHER'
    REASON_CHOICES = [(CLOSED, 'المحل مقفول'), (OWNER_AWAY, 'صاحبه مش موجود'), (NO_NEED, 'مش محتاج'),
                      (REFUSED, 'رفض'), (OTHER, 'سبب تاني')]
    rep = models.ForeignKey(SalesRep, on_delete=models.CASCADE, related_name='visits', verbose_name='المندوب')
    partner = models.ForeignKey('partners.Partner', on_delete=models.CASCADE, related_name='rep_visits',
                                verbose_name='العميل')
    date = models.DateField(verbose_name='التاريخ')
    reason = models.CharField(max_length=12, choices=REASON_CHOICES, verbose_name='السبب')
    note = models.CharField(max_length=255, blank=True, default='', verbose_name='ملاحظة')
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                   verbose_name='سجّلها')

    class Meta:
        verbose_name = 'زيارة من غير بيع'
        verbose_name_plural = 'زيارات من غير بيع'
        constraints = [models.UniqueConstraint(fields=['rep', 'partner', 'date'], name='uniq_rep_visit_day')]

    def __str__(self):
        return f'{self.rep} — {self.partner} — {self.date} — {self.get_reason_display()}'


class RepCommission(models.Model):
    """عمولة مندوب عن شهر (بعد الاعتماد بتتضاف لمرتبه في المسير)."""
    rep = models.ForeignKey(SalesRep, on_delete=models.CASCADE, related_name='commissions', verbose_name='المندوب')
    year = models.PositiveIntegerField(verbose_name='السنة')
    month = models.PositiveSmallIntegerField(verbose_name='الشهر')
    net_sales = models.DecimalField(max_digits=18, decimal_places=2, verbose_name='صافي المبيعات قبل الضريبة')
    rate = models.DecimalField(max_digits=5, decimal_places=2, verbose_name='النسبة %')
    amount = models.DecimalField(max_digits=18, decimal_places=2, verbose_name='العمولة')
    approved_by = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                    verbose_name='اعتمدها')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'عمولة مندوب'
        verbose_name_plural = 'عمولات المناديب'
        unique_together = ('rep', 'year', 'month')


# ---------------------------------------------------------------------------
# Van sales: loading / unloading requests and the rep's cash hand-over
# (invoicing.van_services has the rules; invoicing.rep_app is the rep's mobile screen)
# ---------------------------------------------------------------------------

def _numbered_save(obj, model, prefix_code, *args, **kwargs):
    if not obj.number:
        from django.db import transaction
        from apps.tenant.core.sequences import max_numeric_suffix, next_sequence
        prefix = f'{prefix_code}-{(obj.date or timezone.localdate()).year}-'
        with transaction.atomic():
            n = next_sequence(f'{model._meta.model_name}:{prefix}',
                              seed=lambda: max_numeric_suffix(model.objects.all(), 'number', prefix))
            obj.number = f'{prefix}{n:05d}'
            return models.Model.save(obj, *args, **kwargs)
    return models.Model.save(obj, *args, **kwargs)


class LoadingOrder(models.Model):
    """طلب تحميل: المندوب بيطلب بضاعة من المخزن لعربيته ← اعتماد (بالكميات المعتمدة) ← صرف وترحيل
    (تحويل مخزني من المخزن لعربية المندوب)."""
    PENDING, APPROVED, ISSUED, CANCELLED = 'PENDING', 'APPROVED', 'ISSUED', 'CANCELLED'
    STATUS_CHOICES = [(PENDING, 'مستني الاعتماد'), (APPROVED, 'معتمد — مستني الصرف'),
                      (ISSUED, 'اتصرف واترحل'), (CANCELLED, 'ملغي')]

    number = models.CharField(max_length=30, unique=True, editable=False, verbose_name='رقم الطلب')
    date = models.DateField(default=timezone.localdate, verbose_name='التاريخ')
    rep = models.ForeignKey('invoicing.SalesRep', on_delete=models.PROTECT, related_name='loading_orders',
                            verbose_name='المندوب')
    from_warehouse = models.ForeignKey('inventory.Warehouse', on_delete=models.PROTECT, related_name='+',
                                       verbose_name='من مخزن')
    to_warehouse = models.ForeignKey('inventory.Warehouse', on_delete=models.PROTECT, related_name='+',
                                     verbose_name='لعربية المندوب')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING, db_index=True,
                              verbose_name='الحالة')
    notes = models.TextField(blank=True, default='', verbose_name='ملاحظات')
    requested_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                     verbose_name='طلبه')
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                    verbose_name='اعتمده')
    approved_at = models.DateTimeField(null=True, blank=True, verbose_name='وقت الاعتماد')
    issued_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                  verbose_name='صرفه')
    issued_at = models.DateTimeField(null=True, blank=True, verbose_name='وقت الصرف')
    transfer = models.OneToOneField('inventory.StockTransfer', on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='loading_order', verbose_name='التحويل المخزني')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'طلب تحميل'
        verbose_name_plural = 'طلبات التحميل'
        ordering = ['-date', '-id']
        permissions = [('approve_loadingorder', 'اعتماد طلب التحميل'),
                       ('issue_loadingorder', 'صرف طلب التحميل من المخزن وترحيله')]

    def __str__(self):
        return self.number

    def save(self, *args, **kwargs):
        return _numbered_save(self, LoadingOrder, 'LD', *args, **kwargs)


class LoadingOrderLine(models.Model):
    order = models.ForeignKey(LoadingOrder, on_delete=models.CASCADE, related_name='lines', verbose_name='الطلب')
    product = models.ForeignKey('inventory.Product', on_delete=models.PROTECT, related_name='+', verbose_name='الصنف')
    uom = models.ForeignKey('inventory.ProductUoM', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                            verbose_name='الوحدة')
    conversion_factor = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal('1'),
                                            verbose_name='معامل التحويل')
    requested_qty = models.DecimalField(max_digits=18, decimal_places=4, verbose_name='الكمية المطلوبة')
    approved_qty = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True,
                                       verbose_name='الكمية المعتمدة')

    class Meta:
        verbose_name = 'بند طلب تحميل'
        verbose_name_plural = 'بنود طلبات التحميل'
        ordering = ['id']

    @property
    def uom_name(self):
        return self.uom.uom.name if self.uom_id else self.product.pos_unit_name

    @property
    def final_qty(self):
        return self.requested_qty if self.approved_qty is None else self.approved_qty


class UnloadingOrder(models.Model):
    """طلب تفريغ: المندوب بيرجّع بضاعة من العربية للمخزن (سليم للمخزن، والتالف لمخزن التوالف لو محدد)
    ← أمين المخزن بيستلم بالكميات الفعلية ويرحّل."""
    PENDING, RECEIVED, CANCELLED = 'PENDING', 'RECEIVED', 'CANCELLED'
    STATUS_CHOICES = [(PENDING, 'مستني الاستلام'), (RECEIVED, 'اتستلم واترحل'), (CANCELLED, 'ملغي')]

    number = models.CharField(max_length=30, unique=True, editable=False, verbose_name='رقم الطلب')
    date = models.DateField(default=timezone.localdate, verbose_name='التاريخ')
    rep = models.ForeignKey('invoicing.SalesRep', on_delete=models.PROTECT, related_name='unloading_orders',
                            verbose_name='المندوب')
    from_warehouse = models.ForeignKey('inventory.Warehouse', on_delete=models.PROTECT, related_name='+',
                                       verbose_name='من عربية المندوب')
    to_warehouse = models.ForeignKey('inventory.Warehouse', on_delete=models.PROTECT, related_name='+',
                                     verbose_name='للمخزن')
    damaged_warehouse = models.ForeignKey('inventory.Warehouse', on_delete=models.PROTECT, null=True, blank=True,
                                          related_name='+', verbose_name='مخزن التوالف')
    # where the damaged quantities come FROM: the rep's «توالف العربية», fixed when the request is made (sound ones
    # come from the van, from_warehouse). Old requests: null = from the van itself.
    damaged_from_warehouse = models.ForeignKey('inventory.Warehouse', on_delete=models.PROTECT, null=True,
                                               blank=True, related_name='+', verbose_name='التالف من')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING, db_index=True,
                              verbose_name='الحالة')
    notes = models.TextField(blank=True, default='', verbose_name='ملاحظات')
    requested_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                     verbose_name='طلبه')
    received_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                    verbose_name='استلمه')
    received_at = models.DateTimeField(null=True, blank=True, verbose_name='وقت الاستلام')
    transfer = models.OneToOneField('inventory.StockTransfer', on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='unloading_order', verbose_name='تحويل السليم')
    damaged_transfer = models.OneToOneField('inventory.StockTransfer', on_delete=models.SET_NULL, null=True,
                                            blank=True, related_name='unloading_damaged', verbose_name='تحويل التالف')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'طلب تفريغ'
        verbose_name_plural = 'طلبات التفريغ'
        ordering = ['-date', '-id']
        permissions = [('receive_unloadingorder', 'استلام طلب التفريغ في المخزن وترحيله')]

    def __str__(self):
        return self.number

    def save(self, *args, **kwargs):
        return _numbered_save(self, UnloadingOrder, 'UL', *args, **kwargs)


class UnloadingOrderLine(models.Model):
    order = models.ForeignKey(UnloadingOrder, on_delete=models.CASCADE, related_name='lines', verbose_name='الطلب')
    product = models.ForeignKey('inventory.Product', on_delete=models.PROTECT, related_name='+', verbose_name='الصنف')
    sound_qty = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal('0'),
                                    verbose_name='سليم (بالوحدة الأساسية)')
    damaged_qty = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal('0'),
                                      verbose_name='تالف (بالوحدة الأساسية)')
    # what the rep asked for (sound/damaged above become the counted quantities on receipt)
    requested_sound = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True,
                                          verbose_name='سليم — طلب المندوب')
    requested_damaged = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True,
                                            verbose_name='تالف — طلب المندوب')
    # counted less than asked: (requested sound + damaged) − (counted sound + damaged). The difference stays in
    # the van's stock as it is — no entry, nothing charged to the rep here (that is for the rep's day close).
    shortage_qty = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal('0'),
                                       verbose_name='فرق العدّ (أقل من المطلوب)')
    # the shortage invoice («عجز مبيعات») that settled this count shortage — then it is no longer open
    shortage_invoice = models.ForeignKey('invoicing.Invoice', on_delete=models.SET_NULL, null=True, blank=True,
                                         related_name='settled_unloading_shortages', verbose_name='فاتورة العجز')

    class Meta:
        verbose_name = 'بند طلب تفريغ'
        verbose_name_plural = 'بنود طلبات التفريغ'
        ordering = ['id']


class VanConditionChange(models.Model):
    """Goods moving between the rep's van and his «توالف العربية» (both are stock — a transfer, no entry):
      MARK_DAMAGED  «سجّله تالف»: something broke in the van — done by the rep himself, a reason is required.
      RESTORE_SOUND «رجّعه للسليم»: damaged goods that turn out sound — the rep asks, a supervisor approves, and
                    only then are they moved back into the van to be sold."""
    MARK_DAMAGED, RESTORE_SOUND = 'MARK_DAMAGED', 'RESTORE_SOUND'
    KIND_CHOICES = [(MARK_DAMAGED, 'سجّله تالف'), (RESTORE_SOUND, 'رجّعه للسليم')]
    PENDING, DONE, REJECTED = 'PENDING', 'DONE', 'REJECTED'
    STATUS_CHOICES = [(PENDING, 'مستني موافقة المشرف'), (DONE, 'اتنفّذ'), (REJECTED, 'اترفض')]

    rep = models.ForeignKey('invoicing.SalesRep', on_delete=models.PROTECT, related_name='condition_changes',
                            verbose_name='المندوب')
    kind = models.CharField(max_length=15, choices=KIND_CHOICES, verbose_name='الحركة')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING, db_index=True,
                              verbose_name='الحالة')
    product = models.ForeignKey('inventory.Product', on_delete=models.PROTECT, related_name='+', verbose_name='الصنف')
    quantity = models.DecimalField(max_digits=18, decimal_places=4, verbose_name='الكمية (بالوحدة الأساسية)')
    reason = models.CharField(max_length=255, verbose_name='السبب')
    transfer = models.OneToOneField('inventory.StockTransfer', on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='van_condition_change', verbose_name='التحويل')
    requested_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                     verbose_name='طلبه')
    decided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                   verbose_name='وافق / رفض')
    decided_at = models.DateTimeField(null=True, blank=True, verbose_name='وقت القرار')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'تالف / سليم في عربية المندوب'
        verbose_name_plural = 'حركات التالف والسليم في عربيات المناديب'
        ordering = ['-created_at', '-id']
        permissions = [('approve_vanconditionchange', 'الموافقة على رجوع التالف للسليم في عربية المندوب')]


class RepCashHandover(models.Model):
    """توريد نقدية المندوب: فلوس خزنة المندوب بتتنقل للخزنة الرئيسية أو البنك
    (Dr الخزنة المستلمة / Cr خزنة المندوب). العجز ممكن يتحمّل على المندوب
    (Dr 1135 ذمم الموظفين / Cr خزنة المندوب) ويتخصم من مرتبه كسلفة عجز."""
    number = models.CharField(max_length=30, unique=True, editable=False, verbose_name='رقم التوريد')
    date = models.DateField(default=timezone.localdate, verbose_name='التاريخ')
    rep = models.ForeignKey('invoicing.SalesRep', on_delete=models.PROTECT, related_name='handovers',
                            verbose_name='المندوب')
    expected = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'),
                                   verbose_name='رصيد خزنة المندوب وقت التوريد')
    amount = models.DecimalField(max_digits=18, decimal_places=2, verbose_name='المبلغ المورّد')
    shortage_charged = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'),
                                           verbose_name='عجز اتحمّل على المندوب')
    credit_used = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'),
                                      verbose_name='رصيده تحت الحساب اللي اتخصم')
    treasury = models.ForeignKey('accounting.Treasury', on_delete=models.PROTECT, null=True, blank=True,
                                 related_name='+', verbose_name='الخزنة المستلمة')
    bank_account = models.ForeignKey('accounting.BankAccount', on_delete=models.PROTECT, null=True, blank=True,
                                     related_name='+', verbose_name='البنك المستلم')
    intermediary = models.ForeignKey('accounting.IntermediaryCompany', on_delete=models.PROTECT, null=True, blank=True,
                                     related_name='handovers', verbose_name='ورّد عن طريق شركة وسيطة')
    reference = models.CharField(max_length=100, blank=True, default='', verbose_name='رقم العملية (فوري / أمان…)')
    notes = models.CharField(max_length=255, blank=True, default='', verbose_name='ملاحظات')
    journal_entry = models.ForeignKey('accounting.JournalEntry', on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='+', verbose_name='القيد')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                   verbose_name='استلمه')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'توريد نقدية مندوب'
        verbose_name_plural = 'توريدات المناديب'
        ordering = ['-date', '-id']
        constraints = [models.UniqueConstraint(   # one Fawry / Aman receipt = one hand-over
            fields=['intermediary', 'reference'], condition=models.Q(intermediary__isnull=False) & ~models.Q(reference=''),
            name='uniq_intermediary_handover_ref')]

    def __str__(self):
        return self.number

    def save(self, *args, **kwargs):
        return _numbered_save(self, RepCashHandover, 'RH', *args, **kwargs)


class ClosedShiftPaymentCorrection(models.Model):
    """A sale of a closed shift recorded with the wrong payment method, fixed by one entry — see
    invoicing.closed_shift_correction. Once per invoice, both ways:
      * recorded CASH, really card / wallet / transfer: Dr where the money went / Cr the shift's SHORTAGE account;
      * recorded card / wallet / transfer, really CASH: Dr the shift's OVERAGE account / Cr the bank / wallet
        the invoice was booked to."""
    CASH, CARD, EWALLET, BANK_TRANSFER = 'CASH', 'CARD', 'EWALLET', 'BANK_TRANSFER'
    METHOD_CHOICES = [(CASH, 'نقدي'), (CARD, 'فيزا'), (EWALLET, 'محفظة إلكترونية'),
                      (BANK_TRANSFER, 'تحويل بنكي / إنستاباي')]

    invoice = models.OneToOneField(Invoice, on_delete=models.PROTECT, related_name='closed_shift_correction',
                                   verbose_name='الفاتورة')
    session = models.ForeignKey(POSSession, on_delete=models.PROTECT, related_name='payment_corrections',
                                verbose_name='الوردية')
    recorded_method = models.CharField(max_length=20, choices=METHOD_CHOICES, default=CASH,
                                       verbose_name='الطريقة اللي اتسجلت')
    method = models.CharField(max_length=20, choices=METHOD_CHOICES, verbose_name='الطريقة الصح')
    bank_account = models.ForeignKey('accounting.BankAccount', on_delete=models.PROTECT, null=True, blank=True,
                                     related_name='+', verbose_name='الحساب البنكي / ماكينة الفيزا')
    ewallet = models.ForeignKey('accounting.EWallet', on_delete=models.PROTECT, null=True, blank=True,
                                related_name='+', verbose_name='المحفظة')
    amount = models.DecimalField(max_digits=18, decimal_places=2, verbose_name='المبلغ')
    variance_account = models.ForeignKey('accounting.Account', on_delete=models.PROTECT, related_name='+',
                                         verbose_name='حساب العجز / الزيادة (من قيد قفل الوردية)')
    reason = models.CharField(max_length=255, verbose_name='السبب')
    journal_entry = models.ForeignKey('accounting.JournalEntry', on_delete=models.PROTECT, related_name='+',
                                      verbose_name='القيد')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                   verbose_name='صحّحها')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'تصحيح طريقة سداد (وردية مقفولة)'
        verbose_name_plural = 'تصحيحات طريقة السداد (ورديات مقفولة)'
        ordering = ['-created_at']
        permissions = [('correct_closed_shift_payment', 'تصحيح طريقة سداد فاتورة في وردية مقفولة')]


class _LineTaxBase(models.Model):
    """One tax of one document line, as the engine (accounting.taxes.compute_line_taxes) applied it — the rate is
    kept, so a rate changed later never touches this document."""
    tax_type = models.ForeignKey('accounting.TaxType', on_delete=models.PROTECT, related_name='+',
                                 verbose_name='الضريبة')
    kind = models.CharField(max_length=10, verbose_name='تُضاف / تُخصم')
    rate = models.DecimalField(max_digits=5, decimal_places=2, verbose_name='النسبة %')
    base = MoneyField(default=Decimal('0'), verbose_name='الأساس')
    amount = MoneyField(default=Decimal('0'), verbose_name='المبلغ')
    account_code = models.CharField(max_length=20, verbose_name='الحساب (كود)')
    eta_type = models.CharField(max_length=10, blank=True, default='', verbose_name='نوع الضريبة (الفاتورة الإلكترونية)')
    eta_subtype = models.CharField(max_length=10, blank=True, default='', verbose_name='الكود الفرعي')

    class Meta:
        abstract = True
        ordering = ['id']


class InvoiceLineTax(_LineTaxBase):
    line = models.ForeignKey(InvoiceLine, on_delete=models.CASCADE, related_name='taxes', verbose_name='السطر')

    class Meta(_LineTaxBase.Meta):
        verbose_name = 'ضريبة سطر فاتورة'
        verbose_name_plural = 'ضرايب سطور الفواتير'


class QuotationLineTax(_LineTaxBase):
    line = models.ForeignKey(QuotationLine, on_delete=models.CASCADE, related_name='taxes', verbose_name='السطر')

    class Meta(_LineTaxBase.Meta):
        verbose_name = 'ضريبة سطر عرض سعر'
        verbose_name_plural = 'ضرايب سطور عروض الأسعار'



# ---------------------------------------------------------------------------
# قفل يوم المندوب
# ---------------------------------------------------------------------------

class RepDay(models.Model):
    """يوم المندوب: opened by itself with the rep's first operation of a date (rep_day.get_or_open_day), ended by him
    (CLOSING — nothing more is sold, returned, collected or cancelled that day) and closed by a supervisor after the
    van is counted. Everything about it goes through invoicing.rep_day; a day never closed is an alert, not a block."""
    OPEN, CLOSING, CLOSED = 'OPEN', 'CLOSING', 'CLOSED'
    STATUS_CHOICES = [(OPEN, 'مفتوح'), (CLOSING, 'في القفل'), (CLOSED, 'مقفول')]

    rep = models.ForeignKey(SalesRep, on_delete=models.PROTECT, related_name='days', verbose_name='المندوب')
    date = models.DateField(default=timezone.localdate, verbose_name='التاريخ')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=OPEN, db_index=True, verbose_name='الحالة')
    closed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                  verbose_name='قفله')
    closed_at = models.DateTimeField(null=True, blank=True, verbose_name='وقت القفل')
    close_reason = models.CharField(max_length=255, blank=True, default='', verbose_name='سبب إعادة الفتح')
    # the figures as they were when it was closed (rep_day.day_summary + the count sheet), money as text
    summary = models.JSONField(default=dict, blank=True, verbose_name='أرقام اليوم وقت القفل')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'يوم مندوب'
        verbose_name_plural = 'يوميات المناديب'
        ordering = ['-date', '-id']
        constraints = [models.UniqueConstraint(fields=['rep', 'date'], name='uniq_rep_day')]
        permissions = [('close_rep_day', 'قفل يوم المندوب (الجرد والتأكيد وإعادة الفتح)')]

    def __str__(self):
        return f'{self.rep} — {self.date:%d/%m/%Y}'


class RepDayEvent(models.Model):
    """What happened to a rep's day: who ended, closed and reopened it, the documents the close made (a shortage
    invoice and a surplus adjustment per store: the van and «توالف العربية») and what was changed after the close."""
    ENDED, RETURNED_OPEN, CLOSED, REOPENED = 'ENDED', 'RETURNED_OPEN', 'CLOSED', 'REOPENED'
    SHORTAGE_INVOICE, SURPLUS_ADJUSTMENT, AFTER_CLOSE = 'SHORTAGE_INVOICE', 'SURPLUS_ADJUSTMENT', 'AFTER_CLOSE'
    KIND_CHOICES = [(ENDED, 'إنهاء اليوم'), (RETURNED_OPEN, 'رجع مفتوح'), (CLOSED, 'تأكيد القفل'),
                    (REOPENED, 'إعادة فتح اليوم'), (SHORTAGE_INVOICE, 'فاتورة عجز'),
                    (SURPLUS_ADJUSTMENT, 'تسوية زيادة'), (AFTER_CLOSE, 'تعديل بعد القفل')]

    day = models.ForeignKey(RepDay, on_delete=models.CASCADE, related_name='events', verbose_name='اليوم')
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, verbose_name='الحدث')
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, null=True, blank=True, related_name='rep_day_events',
                                verbose_name='الفاتورة')
    adjustment = models.ForeignKey('inventory.StockAdjustment', on_delete=models.PROTECT, null=True, blank=True,
                                   related_name='rep_day_events', verbose_name='التسوية')
    note = models.CharField(max_length=500, blank=True, default='', verbose_name='البيان')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                   verbose_name='بواسطة')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'حدث في يوم مندوب'
        verbose_name_plural = 'أحداث أيام المناديب'
        ordering = ['id']

    def __str__(self):
        return f'{self.day} — {self.get_kind_display()}'

    @property
    def value(self):
        """What its document is worth: the invoice's total, or the goods of the adjustment at cost."""
        if self.invoice_id:
            return self.invoice.total_amount
        return sum((ln.quantity * ln.unit_cost for ln in self.adjustment.lines.all()), Decimal('0')) \
            if self.adjustment_id else None
