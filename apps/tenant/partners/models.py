"""
Partners models: Partner (Customer/Supplier). Receipts / payments are accounting.Voucher (the legacy partners.Payment was removed: 0018).

Partner is a unified model for both customers and suppliers.
"""
from django.utils import timezone
from django.core.exceptions import ValidationError
from django.core.validators import MaxLengthValidator
from django.db import models, transaction
from django.db.models import Sum

from apps.tenant.core.crypto import EncryptedCharField
from apps.tenant.partners.terms import (PAYMENT_TERMS_CHOICES, PAYMENT_TERMS_BASIS_CHOICES, BASIS_INVOICE_DATE,
                                        clean_payment_terms)
from decimal import Decimal
import datetime


# ---------------------------------------------------------------------------
# Partner
# ---------------------------------------------------------------------------

class Partner(models.Model):
    """
    A business entity that is either a Customer, Supplier, or both.
    Links to accounting accounts for A/R and A/P tracking.
    """
    CUSTOMER = 'CUSTOMER'
    SUPPLIER = 'SUPPLIER'
    BOTH = 'BOTH'

    PARTNER_TYPE_CHOICES = [
        (CUSTOMER, 'عميل'),
        (SUPPLIER, 'مورد'),
        (BOTH, 'عميل ومورد'),
    ]

    name = models.CharField(max_length=300, verbose_name='الاسم')
    partner_type = models.CharField(
        max_length=10, choices=PARTNER_TYPE_CHOICES, default=CUSTOMER,
        verbose_name='نوع الشريك'
    )
    phone = models.CharField(max_length=30, blank=True, verbose_name='الهاتف')
    mobile = models.CharField(max_length=30, blank=True, verbose_name='الموبايل')
    email = models.EmailField(null=True, blank=True, verbose_name='البريد الإلكتروني')
    # encrypted at rest (core.crypto); the column holds the ciphertext, the value itself is at most 20
    national_id = EncryptedCharField(max_length=255, null=True, blank=True, validators=[MaxLengthValidator(20)],
                                     verbose_name='الرقم القومي')
    tax_id = models.CharField(
        max_length=50, blank=True, verbose_name='الرقم الضريبي'
    )
    # «خاضع للضريبة»: the tax engine applies the active tax types when both the product and the partner are
    is_taxable = models.BooleanField(default=True, verbose_name='خاضع للضريبة')
    # «الخصم والإضافة الافتراضي»: the one deducted tax his documents start with (changeable on the document)
    default_deduct_tax = models.ForeignKey('accounting.TaxType', on_delete=models.PROTECT, null=True, blank=True,
                                           related_name='default_for_partners', limit_choices_to={'kind': 'DEDUCT'},
                                           verbose_name='الخصم والإضافة الافتراضي')
    address = models.TextField(blank=True, verbose_name='العنوان (الشارع)')
    eta_governate = models.CharField(max_length=100, blank=True, default='', verbose_name='المحافظة')
    eta_region_city = models.CharField(max_length=100, blank=True, default='', verbose_name='المدينة / المنطقة')
    eta_building_number = models.CharField(max_length=50, blank=True, default='', verbose_name='رقم المبنى')
    # «عجز مبيعات»: the one cash customer of the reps' shortage invoices (goods missing from a van are sold to
    # it, the money becomes the rep's to hand over). Never deleted, the flag never removed; its invoices never
    # count in a rep's sales, commission or target. See rep_shortage_partner().
    is_rep_shortage = models.BooleanField(default=False, db_index=True, verbose_name='عميل عجز المناديب')
    # the generic walk-in «عميل نقدي» (or cash supplier): no credit, no rep — known by this flag, never by its name
    is_cash_customer = models.BooleanField(default=False, db_index=True, verbose_name='عميل / مورد نقدي (عام)')
    # the rep responsible for this customer (route, «زيارات النهارده»); changed through
    # invoicing.route_services.transfer_customers so his route stops move with him
    sales_rep = models.ForeignKey('invoicing.SalesRep', on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='customers', verbose_name='المندوب المسؤول')
    sector = models.ForeignKey(
        'pricing.CustomerSector',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='partners',
        verbose_name='قطاع العميل',
        help_text='اختياري: لتطبيق قائمة أسعار القطاع على العميل تلقائياً'
    )

    # Accounting accounts (optional - if set, used for automated journal entries)
    receivable_account = models.ForeignKey(
        'accounting.Account',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='receivable_partners',
        verbose_name='حساب الذمم المدينة',
        help_text='تُستخدم لتسجيل المبيعات الآجلة'
    )
    payable_account = models.ForeignKey(
        'accounting.Account',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='payable_partners',
        verbose_name='حساب الذمم الدائنة',
        help_text='تُستخدم لتسجيل المشتريات الآجلة'
    )
    account = models.ForeignKey(
        'accounting.Account',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='general_partners',
        verbose_name='الحساب الموحد'
    )

    credit_limit = models.DecimalField(
        max_digits=18, decimal_places=4, default=Decimal('0'),
        verbose_name='حد الائتمان'
    )
    payment_terms_days = models.IntegerField(
        default=30, choices=PAYMENT_TERMS_CHOICES, verbose_name='مدة السداد (أيام)'
    )
    payment_terms_basis = models.CharField(
        max_length=20, choices=PAYMENT_TERMS_BASIS_CHOICES, default=BASIS_INVOICE_DATE,
        verbose_name='الاستحقاق محسوب'
    )
    is_active = models.BooleanField(default=True, verbose_name='نشط')
    # «إيقاف» by hand (partners.suspension): no sale to a suspended customer / no purchase from a suspended supplier
    # — vouchers, returns, settlements and statements go on. Nothing suspends a partner by itself.
    is_suspended = models.BooleanField(default=False, verbose_name='موقوف')
    suspended_reason = models.CharField(max_length=255, blank=True, default='', verbose_name='سبب الإيقاف')
    suspended_by = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                     verbose_name='أوقفه')
    suspended_at = models.DateTimeField(null=True, blank=True, verbose_name='وقت الإيقاف')
    notes = models.TextField(blank=True, verbose_name='ملاحظات')

    # الرصيد الافتتاحي (أول مدة)
    OPENING_DEBIT = 'DEBIT'
    OPENING_CREDIT = 'CREDIT'
    OPENING_TYPE_CHOICES = [
        (OPENING_DEBIT, 'مدين (عليه مديونية لنا)'),
        (OPENING_CREDIT, 'دائن (له مستحقات علينا)'),
    ]

    opening_balance = models.DecimalField(
        max_digits=18, decimal_places=4, default=Decimal('0'),
        verbose_name='رصيد أول مدة'
    )
    opening_balance_type = models.CharField(
        max_length=10, choices=OPENING_TYPE_CHOICES, default=OPENING_DEBIT,
        verbose_name='طبيعة رصيد أول مدة'
    )
    opening_balance_date = models.DateField(
        null=True, blank=True,
        verbose_name='تاريخ رصيد أول مدة'
    )
    opening_journal_entry = models.OneToOneField(
        'accounting.JournalEntry',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='partner_opening_balance',
        verbose_name='قيد الرصيد الافتتاحي'
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'شريك'
        verbose_name_plural = 'الشركاء'
        ordering = ['name']
        permissions = [('change_opening_balance', 'تعديل الرصيد الافتتاحي للعميل / المورد بعد إنشائه'),
                       ('suspend_partner', 'إيقاف عميل / مورد عن البيع والشراء وإلغاء الإيقاف'),
                       ('import_legacy_data', 'نقل البيانات من برنامج تاني (إكسيل)')]

    def __str__(self):
        return f'{self.name} [{self.get_partner_type_display()}]'

    @staticmethod
    def clean_identity(tax_id, national_id):
        """(tax_id, national_id) without spaces / dashes; ValidationError when not 9 / 14 digits."""
        from django.core.exceptions import ValidationError
        tax_id = ''.join(ch for ch in (tax_id or '') if ch not in ' -')
        national_id = ''.join(ch for ch in (national_id or '') if ch not in ' -')
        if tax_id and not (tax_id.isdigit() and len(tax_id) == 9):
            raise ValidationError('الرقم الضريبي لازم يكون 9 أرقام.')
        if national_id and not (national_id.isdigit() and len(national_id) == 14):
            raise ValidationError('الرقم القومي لازم يكون 14 رقم.')
        return tax_id, national_id

    def rep_assignment_error(self):
        """Why this partner cannot have a responsible rep (None = it can): customers only, never the walk-in
        «عميل نقدي» nor the reps' shortage customer."""
        if self.partner_type not in (self.CUSTOMER, self.BOTH):
            return f'"{self.name}" مش عميل — المندوب المسؤول للعملاء بس.'
        if self.is_rep_shortage:
            return '«عجز مبيعات» مالوش مندوب مسؤول.'
        if self.is_cash_customer:
            return '«عميل نقدي» مالوش مندوب مسؤول.'
        return None

    @classmethod
    def cash_customer(cls):
        """The walk-in «عميل نقدي» (created, flagged, on first use)."""
        partner = cls.objects.filter(is_cash_customer=True, partner_type__in=[cls.CUSTOMER, cls.BOTH]).order_by('pk').first()
        if partner is None:
            partner = cls.objects.create(name='عميل نقدي', partner_type=cls.CUSTOMER, is_active=True,
                                         is_cash_customer=True, is_taxable=False)
        return partner


    def _guard_card(self):
        """An existing partner: the opening balance (amount / side / date) is locked — only adjust_opening_balance
        (partners.change_opening_balance, a reason) changes it; the type is one of the choices and is narrowed only
        while the side it drops has no movement; deactivating with a balance or open invoices needs
        ``_confirm_deactivate`` (logged by the screen)."""
        if self.partner_type not in dict(self.PARTNER_TYPE_CHOICES):
            raise ValidationError('نوع الشريك غير صالح.')
        if self._state.adding or not self.pk:
            return
        old = Partner.objects.filter(pk=self.pk).values(
            'opening_balance', 'opening_balance_type', 'opening_balance_date', 'partner_type', 'is_active').first()
        if old is None:
            return
        if not getattr(self, '_adjusting_opening', False) and (
                Decimal(str(old['opening_balance'] or 0)) != Decimal(str(self.opening_balance or 0))
                or old['opening_balance_type'] != self.opening_balance_type
                or (old['opening_balance_date'] != self.opening_balance_date and (self.opening_balance or 0) > 0)):
            raise ValidationError('رصيد أول المدة مقفول بعد الإنشاء — غيّره من «تعديل الرصيد الافتتاحي» '
                                  '(بصلاحية، وبسبب، وبيتسجل).')
        if old['partner_type'] != self.partner_type:
            dropped = []
            if old['partner_type'] in (self.CUSTOMER, self.BOTH) and not self.is_customer:
                dropped.append(('العميل', self.receivable_account_id))
            if old['partner_type'] in (self.SUPPLIER, self.BOTH) and not self.is_supplier:
                dropped.append(('المورد', self.payable_account_id))
            from apps.tenant.accounting.models import JournalItem
            for label, acc_id in dropped:
                if acc_id and JournalItem.objects.filter(account_id=acc_id).exists():
                    from django.db.models import Sum
                    agg = JournalItem.objects.filter(account_id=acc_id, entry__status='POSTED').aggregate(
                        d=Sum('debit'), c=Sum('credit'))
                    net = (agg['d'] or Decimal('0')) - (agg['c'] or Decimal('0'))
                    raise ValidationError(f'مينفعش تشيل «{label}» من نوع الشريك: حسابه عليه حركات '
                                          f'(الرصيد {net:,.2f}). وسّع النوع بس، أو صفّي الحساب الأول.')
        if old['is_active'] and not self.is_active and not getattr(self, '_confirm_deactivate', False):
            reason = self.deactivation_block()
            if reason:
                raise ValidationError(f'{reason} — لو عايز توقفه برضه أكّد «أوقفه رغم الرصيد».')

    def deactivation_block(self):
        """Why stopping this partner hides money (a balance ≠ 0 or open invoices), or None."""
        from .balances import ledger_balance_map
        customer, supplier = ledger_balance_map([self])[self.pk]
        parts = []
        if customer:
            parts.append(f'رصيد العميل {customer:,.2f}')
        if supplier:
            parts.append(f'رصيد المورد {supplier:,.2f}')
        from apps.tenant.accounting.allocation_services import KIND_OF_INVOICE
        open_count = self.invoices.filter(status='POSTED', payment_type__in=['CREDIT', 'SPLIT'],
                                          invoice_type__in=list(KIND_OF_INVOICE)).count() if not parts else 0
        if parts:
            return 'الشريك عليه ' + ' و'.join(parts)
        if open_count:
            from apps.tenant.accounting.allocation_services import open_invoices
            rows = []
            for kind in ('SALE', 'PURCHASE'):
                rows += [r for r in (open_invoices([self], kind).get(self.pk) or {}).get('rows') or []
                         if r['outstanding'] > 0]
            if rows:
                return f'الشريك ليه {len(rows)} فاتورة مفتوحة'
        return None

    def save(self, *args, **kwargs):
        created = self._state.adding
        if self.is_cash_customer or self.is_rep_shortage:
            self.is_taxable = False                      # the walk-in / the shortage customer is never «خاضع»
        self._guard_card()
        # the term only from the list (PAYMENT_TERMS_CHOICES), whatever the path: card, API, import, code
        self.payment_terms_days, self.payment_terms_basis = clean_payment_terms(self.payment_terms_days,
                                                                                self.payment_terms_basis)
        if self.sales_rep_id and self.rep_assignment_error():
            raise ValidationError(self.rep_assignment_error())
        if not created and not self.is_rep_shortage and \
                Partner.objects.filter(pk=self.pk, is_rep_shortage=True).exists():
            raise ValidationError('عميل «عجز مبيعات» مينفعش يتشال منه إنه عميل عجز المناديب.')
        # ONE transaction: the partner, its sub-accounts (1130 / 2110) and its opening-balance entry are saved
        # together or not at all — a missing parent account or a closed period refuses the whole save
        with transaction.atomic():
            super().save(*args, **kwargs)
            # explicit (no signal): sub-accounts under 1130 / 2110 + the opening-balance entry
            create_partner_account(Partner, self, created)

    @property
    def customer_balance(self):
        """رصيد العميل من دفتر الأستاذ (حسابه 1130-x): مدين − دائن. موجب = عليه لنا، سالب = له رصيد عندنا.
        قيد يدوي على حسابه (إعدام دين، خصم مسموح به، مقاصة…) بيتحسب — زي ميزان المراجعة بالظبط."""
        if not hasattr(self, '_cached_customer_balance'):
            from .balances import ledger_balance_map
            self._cached_customer_balance, self._cached_supplier_balance = ledger_balance_map([self])[self.pk]
        return self._cached_customer_balance

    @property
    def supplier_balance(self):
        """رصيد المورد من دفتر الأستاذ (حسابه 2110-x): دائن − مدين. موجب = له علينا، سالب = دفعنا له زيادة."""
        if not hasattr(self, '_cached_supplier_balance'):
            from .balances import ledger_balance_map
            self._cached_customer_balance, self._cached_supplier_balance = ledger_balance_map([self])[self.pk]
        return self._cached_supplier_balance

    def document_balances(self):
        """(customer, supplier) balance re-added from the documents (the old way) — only to CHECK the ledger
        (manage.py partner_ledger_check). The ledger is the reference."""
        from django.db.models import Sum
        from apps.tenant.accounting.models import EServiceTransaction
        Z = Decimal('0')
        cust = supp = Z
        if self.is_customer:
            opening = Z
            if self.opening_balance and (self.partner_type == self.CUSTOMER
                                         or self.opening_balance_type == self.OPENING_DEBIT):
                opening = self.opening_balance if self.opening_balance_type == self.OPENING_DEBIT else -self.opening_balance
            inv = _credit_invoice_sums(self, 'SALE', 'RETURN_SALE')
            receipts = (self.vouchers.filter(voucher_type='RECEIPT', status='POSTED').aggregate(s=Sum('amount'))['s'] or Z) \
                + (self.cheques.filter(cheque_type='RECEIVABLE').exclude(status__in=['BOUNCED', 'CANCELLED'])
                   .aggregate(s=Sum('amount'))['s'] or Z)
            cust = opening + inv['doc'] + inv['doc_split'] - inv['ret'] - inv['ret_split'] - receipts
        if self.is_supplier:
            opening = Z
            if self.opening_balance and (self.partner_type == self.SUPPLIER
                                         or self.opening_balance_type == self.OPENING_CREDIT):
                opening = self.opening_balance if self.opening_balance_type == self.OPENING_CREDIT else -self.opening_balance
            inv = _credit_invoice_sums(self, 'PURCHASE', 'RETURN_PURCHASE')
            paid = (self.vouchers.filter(voucher_type='PAYMENT', status='POSTED').aggregate(s=Sum('amount'))['s'] or Z) \
                + (self.cheques.filter(cheque_type='PAYABLE', status__in=['ISSUED', 'CLEARED'])
                   .aggregate(s=Sum('amount'))['s'] or Z)
            es = self.eservice_recharges.filter(transaction_type=EServiceTransaction.MERCHANT_RECHARGE,
                                                paid_on_credit=True, status=EServiceTransaction.POSTED).aggregate(
                p=Sum('principal_amount'), f=Sum('commission_expense'))
            supp = opening + inv['doc'] + inv['doc_split'] + (es['p'] or Z) + (es['f'] or Z) \
                - inv['ret'] - inv['ret_split'] - paid
        return cust, supp

    @property
    def outstanding_balance(self):
        """
        الرصيد المعلق للشريك:
        - للعميل: customer_balance (موجب = مدين لنا).
        - للمورد: supplier_balance (موجب = مستحق له علينا).
        - للعميل والمورد معاً (BOTH): صافي الرصيد العام (customer_balance - supplier_balance).
        """
        if self.partner_type == self.CUSTOMER:
            return self.customer_balance
        elif self.partner_type == self.SUPPLIER:
            return self.supplier_balance
        else:
            return self.customer_balance - self.supplier_balance

    @property
    def is_customer(self):
        return self.partner_type in (self.CUSTOMER, self.BOTH)

    @property
    def is_supplier(self):
        return self.partner_type in (self.SUPPLIER, self.BOTH)

    def sync_opening_journal_entry(self):
        """
        إنشاء أو تحديث قيد اليومية الافتتاحي للشريك مع حساب الأرصدة الافتتاحية (3999).
        """
        from apps.tenant.accounting.models import JournalEntry, JournalItem
        from apps.tenant.services.journal_service import _get_system_account
        from django.utils import timezone
        from decimal import Decimal

        partner_acc = None
        if self.opening_balance_type == self.OPENING_DEBIT:
            partner_acc = self.receivable_account or self.account
        else:
            partner_acc = self.payable_account or self.account

        with transaction.atomic():
            if self.pk:
                # lock the partner row and re-read its entry link: two saves at once can't book two entries
                Partner.objects.select_for_update(of=('self',)).filter(pk=self.pk).first()
                self.refresh_from_db(fields=['opening_journal_entry'])
            self._sync_opening_journal_entry_locked(partner_acc)

    def _sync_opening_journal_entry_locked(self, partner_acc):
        """Keep the opening-balance entry in step with the partner card. A posted entry is never rewritten
        or deleted: when the opening balance changes the old entry is reversed and a new one is posted."""
        from apps.tenant.accounting.models import JournalEntry, JournalItem
        from apps.tenant.services.journal_service import _get_system_account, reverse_entry_if_active, unique_reference
        from django.utils import timezone

        amt = self.opening_balance or Decimal('0')
        wanted = amt > Decimal('0') and partner_acc is not None
        equity_acc = (_get_system_account('3999') or _get_system_account('3100')) if wanted else None
        if wanted and not equity_acc:
            return
        op_date = self.opening_balance_date or (self.created_at.date() if self.created_at else timezone.localdate())
        if self.opening_balance_type == self.OPENING_DEBIT:
            lines = [(partner_acc, amt, Decimal('0'), f"رصيد افتتاحي مدين - {self.name}"),
                     (equity_acc, Decimal('0'), amt, f"تسوية رصيد افتتاحي - {self.name}")]
        else:
            lines = [(equity_acc, amt, Decimal('0'), f"تسوية رصيد افتتاحي - {self.name}"),
                     (partner_acc, Decimal('0'), amt, f"رصيد افتتاحي دائن - {self.name}")]

        old = self.opening_journal_entry
        if old is not None and wanted and old.status == JournalEntry.POSTED and old.date == op_date:
            have = sorted((i.account_id, i.debit, i.credit) for i in old.items.all())
            if have == sorted((a.id, d, c) for a, d, c, _ in lines):
                return                                           # unchanged: nothing to book
        if old is not None:
            reverse_entry_if_active(old, reason=f'تعديل رصيد أول المدة - {self.name}')
            Partner.objects.filter(id=self.id).update(opening_journal_entry=None)
            self.opening_journal_entry = None
        if not wanted:
            return
        entry = JournalEntry.objects.create(
            date=op_date, reference=unique_reference(f"OPENING-PRT-{self.id}"),
            description=f"رصيد افتتاحي - {self.name} ({self.get_partner_type_display()})", status=JournalEntry.DRAFT)
        for account, debit, credit, desc in lines:
            JournalItem.objects.create(entry=entry, account=account, debit=debit, credit=credit, description=desc)
        entry.post(document=self)
        Partner.objects.filter(id=self.id).update(opening_journal_entry=entry)
        self.opening_journal_entry = entry


import logging

partner_logger = logging.getLogger(__name__)

def create_partner_account(sender, instance, created, **kwargs):
    from apps.tenant.accounting.models import Account
    from apps.tenant.services.journal_service import _get_system_account
    
    fields_to_update = {}
    
    # 1. Receivable account for customers (Parent: 1130 ذمم مدينة - عملاء)
    has_valid_receivable = instance.receivable_account and getattr(instance.receivable_account, 'code', None) != '1130'
    if instance.is_customer:
        if not has_valid_receivable:
            # a missing parent account refuses the save (never swallowed)
            parent_acc = _get_system_account('1130')
            code = f"1130-{instance.id}"
            acc_name = f"{instance.name} (عميل)" if instance.partner_type == Partner.BOTH else instance.name
            acc, _ = Account.objects.get_or_create(
                code=code,
                defaults={
                    'name': acc_name,
                    'account_type': parent_acc.account_type,
                    'parent': parent_acc,
                    'allow_reconcile': True
                }
            )
            fields_to_update['receivable_account'] = acc
            if not instance.account:
                fields_to_update['account'] = acc
        else:
            # Sync account name if partner was renamed
            expected_name = f"{instance.name} (عميل)" if instance.partner_type == Partner.BOTH else instance.name
            if instance.receivable_account and instance.receivable_account.name != expected_name:
                instance.receivable_account.name = expected_name
                instance.receivable_account.save(update_fields=['name'])

    # 2. Payable account for suppliers (Parent: 2110 ذمم دائنة - موردون)
    has_valid_payable = instance.payable_account and getattr(instance.payable_account, 'code', None) != '2110'
    if instance.is_supplier:
        if not has_valid_payable:
            # a missing parent account refuses the save (never swallowed)
            parent_acc = _get_system_account('2110')
            code = f"2110-{instance.id}"
            acc_name = f"{instance.name} (مورد)" if instance.partner_type == Partner.BOTH else instance.name
            acc, _ = Account.objects.get_or_create(
                code=code,
                defaults={
                    'name': acc_name,
                    'account_type': parent_acc.account_type,
                    'parent': parent_acc,
                    'allow_reconcile': True
                }
            )
            fields_to_update['payable_account'] = acc
            if not instance.account or ('account' not in fields_to_update and instance.partner_type == Partner.SUPPLIER):
                fields_to_update['account'] = acc
        else:
            # Sync account name if partner was renamed
            expected_name = f"{instance.name} (مورد)" if instance.partner_type == Partner.BOTH else instance.name
            if instance.payable_account and instance.payable_account.name != expected_name:
                instance.payable_account.name = expected_name
                instance.payable_account.save(update_fields=['name'])

    # Ensure general account is set
    if not instance.account or getattr(instance.account, 'code', None) in ('1130', '2110'):
        if 'receivable_account' in fields_to_update:
            fields_to_update['account'] = fields_to_update['receivable_account']
        elif instance.receivable_account:
            fields_to_update['account'] = instance.receivable_account
        elif 'payable_account' in fields_to_update:
            fields_to_update['account'] = fields_to_update['payable_account']
        elif instance.payable_account:
            fields_to_update['account'] = instance.payable_account

    if fields_to_update:
        Partner.objects.filter(id=instance.id).update(**fields_to_update)
        for f, val in fields_to_update.items():
            setattr(instance, f, val)

    # a refused entry (closed period, missing account…) refuses the whole save — never swallowed
    instance.sync_opening_journal_entry()


def _credit_invoice_sums(partner, doc_type, return_type):
    """On-account parts of the partner's posted invoices in ONE query: the full total of
    CREDIT invoices and the credit leg (paid_credit) of SPLIT ones, for the document type
    and its return type."""
    from decimal import Decimal
    from django.db.models import Q, Sum
    posted = partner.invoices.filter(status='POSTED', invoice_type__in=[doc_type, return_type])
    agg = posted.aggregate(
        doc=Sum('total_amount', filter=Q(invoice_type=doc_type, payment_type='CREDIT')),
        doc_split=Sum('paid_credit', filter=Q(invoice_type=doc_type, payment_type='SPLIT')),
        ret=Sum('total_amount', filter=Q(invoice_type=return_type, payment_type='CREDIT')),
        ret_split=Sum('paid_credit', filter=Q(invoice_type=return_type, payment_type='SPLIT')),
    )
    return {k: v or Decimal('0') for k, v in agg.items()}


REP_SHORTAGE_NAME = 'عجز مبيعات'


def rep_shortage_partner():
    """The «عجز مبيعات» cash customer of the reps' shortage invoices — created the first time it is needed."""
    partner = Partner.objects.filter(is_rep_shortage=True).order_by('pk').first()
    if partner is None:
        # an internal recovery from the rep, not a taxable sale to a customer: no VAT / withholding
        partner = Partner.objects.create(name=REP_SHORTAGE_NAME, partner_type=Partner.CUSTOMER, is_active=True,
                                         is_rep_shortage=True)
    return partner


def _protect_rep_shortage_partner(sender, instance, **kwargs):
    if instance.is_rep_shortage:
        raise ValidationError('عميل «عجز مبيعات» مينفعش يتمسح — عليه فواتير عجز المناديب.')


models.signals.pre_delete.connect(_protect_rep_shortage_partner, sender=Partner,
                                  dispatch_uid='protect_rep_shortage_partner')


def adjust_partner_opening_balance(partner, amount, side, date, user, reason):
    """«تعديل الرصيد الافتتاحي» of a customer / supplier (partners.change_opening_balance, the manager): the old opening
    entry is reversed and a new one booked (sync_opening_journal_entry), a reason required, logged."""
    from django.core.exceptions import ValidationError
    from apps.tenant.core.audit import _write
    if user is None or not user.has_perm('partners.change_opening_balance'):
        raise ValidationError('تعديل الرصيد الافتتاحي محتاج صلاحية «تعديل الرصيد الافتتاحي للشركاء».')
    reason = (reason or '').strip()
    if len(reason) < 3:
        raise ValidationError('اكتب سبب تعديل الرصيد الافتتاحي.')
    amount = Decimal(str(amount if amount not in (None, '') else 0))
    if amount < 0 or not amount.is_finite():
        raise ValidationError('الرصيد الافتتاحي رقم موجب أو صفر — النوع (مدين / دائن) بيحدد الاتجاه.')
    if side not in (Partner.OPENING_DEBIT, Partner.OPENING_CREDIT):
        raise ValidationError('نوع رصيد أول المدة غير صالح.')
    with transaction.atomic():
        p = Partner.objects.select_for_update(of=('self',)).get(pk=partner.pk)
        before = f'{p.opening_balance or 0:,.2f} {p.get_opening_balance_type_display()} ({p.opening_balance_date or "—"})'
        p.opening_balance, p.opening_balance_type = amount, side
        p.opening_balance_date = date or p.opening_balance_date or timezone.localdate()
        p._adjusting_opening = True
        p.save()
        _write('UPDATE', p, changes={'الرصيد الافتتاحي': [
            before, f'{amount:,.2f} {p.get_opening_balance_type_display()} ({p.opening_balance_date}) — السبب: {reason}']},
            user=user)
        return p


def is_generic_cash_partner(partner):
    """No real customer / supplier: none, or the flagged walk-in one."""
    return partner is None or bool(getattr(partner, 'is_cash_customer', False))


# ---------------------------------------------------------------------------
# «نقل البيانات من برنامج تاني» (partners.legacy_import): Excel sheets -> customers / suppliers with their opening
# balances, expense types (accounts), and the old program's invoices as a read-only archive.
# ---------------------------------------------------------------------------
class DataImport(models.Model):
    """One sheet moved in. ``changes`` keeps how to take it back: [{"model": "partner" | "account" | "legacy",
    "id": …, "created": true} | {"model": "partner", "id": …, "created": false, "before": {field: old value}}]."""
    CUSTOMERS, SUPPLIERS, EXPENSE_TYPES, INVOICES = 'CUSTOMERS', 'SUPPLIERS', 'EXPENSE_TYPES', 'INVOICES'
    KIND_CHOICES = [(CUSTOMERS, 'العملاء'), (SUPPLIERS, 'الموردين'), (EXPENSE_TYPES, 'أنواع المصروفات'),
                    (INVOICES, 'أرشيف الفواتير')]
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, verbose_name='النوع')
    file_name = models.CharField(max_length=255, verbose_name='الملف')
    file_hash = models.CharField(max_length=64, db_index=True, verbose_name='بصمة الملف (sha256)')
    opening_date = models.DateField(null=True, blank=True, verbose_name='تاريخ الأرصدة الافتتاحية')
    created_count = models.PositiveIntegerField(default=0, verbose_name='جديد')
    updated_count = models.PositiveIntegerField(default=0, verbose_name='اتحدّث')
    skipped_count = models.PositiveIntegerField(default=0, verbose_name='متساب')
    changes = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                   verbose_name='بواسطة')
    created_at = models.DateTimeField(auto_now_add=True)
    reverted_at = models.DateTimeField(null=True, blank=True, verbose_name='اتلغى في')
    reverted_by = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                    verbose_name='لغاه')

    class Meta:
        verbose_name = 'نقل بيانات'
        verbose_name_plural = 'عمليات نقل البيانات'
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f'{self.get_kind_display()} - {self.file_name}'


class LegacyInvoice(models.Model):
    """An invoice of the old program, kept to look at only: it moves no stock, books no entry and is not in
    any balance (the partner's opening balance carries what was left on it)."""
    SALE, PURCHASE, RETURN_SALE, RETURN_PURCHASE = 'SALE', 'PURCHASE', 'RETURN_SALE', 'RETURN_PURCHASE'
    KIND_CHOICES = [(SALE, 'بيع'), (PURCHASE, 'شراء'), (RETURN_SALE, 'مرتجع بيع'), (RETURN_PURCHASE, 'مرتجع شراء')]
    data_import = models.ForeignKey(DataImport, on_delete=models.CASCADE, related_name='legacy_invoices',
                                    verbose_name='النقل')
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, verbose_name='النوع')
    number = models.CharField(max_length=60, verbose_name='رقم الفاتورة')
    date = models.DateField(verbose_name='التاريخ')
    due_date = models.DateField(null=True, blank=True, verbose_name='تاريخ الاستحقاق',
                                help_text='فاضي = من مدة سداد العميل / المورد')
    partner = models.ForeignKey(Partner, on_delete=models.PROTECT, null=True, blank=True,
                                related_name='legacy_invoices', verbose_name='العميل / المورد')
    partner_name = models.CharField(max_length=300, blank=True, default='', verbose_name='الاسم في الملف')
    total = models.DecimalField(max_digits=18, decimal_places=2, default=0, verbose_name='الإجمالي')
    paid = models.DecimalField(max_digits=18, decimal_places=2, default=0, verbose_name='المدفوع')
    notes = models.CharField(max_length=500, blank=True, default='', verbose_name='ملاحظات')

    class Meta:
        verbose_name = 'فاتورة من البرنامج القديم'
        verbose_name_plural = 'أرشيف فواتير البرنامج القديم'
        ordering = ['-date', '-id']
        indexes = [models.Index(fields=['partner', 'date'])]

    def __str__(self):
        return f'{self.get_kind_display()} {self.number}'

    @property
    def remaining(self):
        return self.total - self.paid

    def due(self):
        """Its due date, else the partner's payment term from its date (as a new invoice would get)."""
        if self.due_date:
            return self.due_date
        from .terms import compute_due_date
        p = self.partner
        return compute_due_date(self.date, p.payment_terms_days, p.payment_terms_basis) if p else self.date


class LegacyInvoiceLine(models.Model):
    invoice = models.ForeignKey(LegacyInvoice, on_delete=models.CASCADE, related_name='lines', verbose_name='الفاتورة')
    product_name = models.CharField(max_length=300, verbose_name='الصنف')
    quantity = models.DecimalField(max_digits=18, decimal_places=4, default=0, verbose_name='الكمية')
    price = models.DecimalField(max_digits=18, decimal_places=4, default=0, verbose_name='السعر')
    total = models.DecimalField(max_digits=18, decimal_places=2, default=0, verbose_name='الإجمالي')

    class Meta:
        verbose_name = 'صنف في فاتورة قديمة'
        verbose_name_plural = 'أصناف الفواتير القديمة'
        ordering = ['id']
