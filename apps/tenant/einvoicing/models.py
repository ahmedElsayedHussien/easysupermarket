import secrets
from decimal import Decimal

from django.db import models
from apps.tenant.core.crypto import EncryptedCharField
from apps.tenant.invoicing.models import Invoice

class TaxIntegrationSettings(models.Model):
    # where the documents go: the ETA itself, its pre-production system, or nowhere (a local simulation that reviews
    # each document as the ETA would — nothing is sent, no credentials needed)
    PRODUCTION, PREPROD, SIMULATION = 'PRODUCTION', 'PREPROD', 'SIMULATION'
    MODE_CHOICES = ((PRODUCTION, 'فعلي'), (PREPROD, 'تجريبي (preprod)'), (SIMULATION, 'محاكاة'))
    SIMULATION_BANNER = 'وضع المحاكاة — مفيش حاجة بتتبعت للضرائب'
    SIMULATION_ONLY = 'مش متاحة في المحاكاة.'

    mode = models.CharField(max_length=12, choices=MODE_CHOICES, default=PREPROD, verbose_name='وضع التشغيل')
    client_id = models.CharField(max_length=255, blank=True, default='', verbose_name="معرف العميل (Client ID)")
    # encrypted at rest (core.crypto): a database backup alone never reveals it
    client_secret = EncryptedCharField(max_length=500, blank=True, default='', verbose_name="كلمة السر (Client Secret)")
    taxpayer_activity_code = models.CharField(
        max_length=10, blank=True, default="", verbose_name="كود النشاط (Activity Code)",
        help_text="كود النشاط المسجل لك في مصلحة الضرائب (4 أرقام) — مثال: 4711 لمحلات السوبر ماركت.")
    enable_einvoicing = models.BooleanField(default=True, verbose_name="تفعيل المنظومة (إرسال الفواتير)")
    company_id = models.CharField(max_length=50, blank=True, null=True, verbose_name="رقم التسجيل الضريبي (Issuer ID)")
    # Issuer name comes from Settings > store name (core.company); this is only a fallback.
    company_name = models.CharField(max_length=255, blank=True, null=True, verbose_name="اسم الشركة (Issuer Name)")

    # Intermediary login only: registration number of the taxpayer represented ("onbehalfof")
    on_behalf_of = models.CharField(max_length=20, blank=True, default="",
                                    verbose_name="الدخول كوسيط نيابة عن (رقم التسجيل)",
                                    help_text="اتركه فارغاً إلا إذا كنت تدخل كوسيط (Intermediary) نيابة عن ممول آخر.")

    # --- Issuer address exactly as registered at the Tax Authority ---
    branch_code = models.CharField(max_length=20, default="0", verbose_name="كود الفرع لدى الضرائب (Branch ID)",
                                   help_text="0 للمركز الرئيسي، أو كود الفرع المسجل في بوابة الضرائب.")
    governate = models.CharField(max_length=100, blank=True, default="", verbose_name="المحافظة")
    region_city = models.CharField(max_length=100, blank=True, default="", verbose_name="المدينة / المنطقة")
    street = models.CharField(max_length=200, blank=True, default="", verbose_name="الشارع")
    building_number = models.CharField(max_length=50, blank=True, default="", verbose_name="رقم المبنى")
    postal_code = models.CharField(max_length=20, blank=True, default="", verbose_name="الرقم البريدي (اختياري)")
    floor = models.CharField(max_length=20, blank=True, default="", verbose_name="الدور (اختياري)")
    room = models.CharField(max_length=20, blank=True, default="", verbose_name="رقم المحل / الشقة (اختياري)")
    landmark = models.CharField(max_length=200, blank=True, default="", verbose_name="علامة مميزة (اختياري)")

    # --- Tax codes ---
    wht_subtype = models.CharField(
        max_length=10, blank=True, default="W010", verbose_name="كود نوع الخصم والإضافة (T4)",
        help_text="كود نوع ضريبة الخصم والإضافة من دليل أكواد الضرائب حسب طبيعة التعامل (يُستخدم فقط إذا كانت الفاتورة عليها خصم وإضافة).")
    receiver_id_threshold = models.DecimalField(
        max_digits=18, decimal_places=2, default=Decimal('50000'), verbose_name="حد إلزام الرقم القومي للعميل الفرد",
        help_text="فاتورة لعميل فرد بقيمة تساوي أو تزيد عن هذا المبلغ لا تُرسل إلا ومعها الرقم القومي للعميل.")
    # a document sent later than this after its issue may be refused by the ETA: a warning, never a refusal here
    max_submission_days = models.PositiveSmallIntegerField(
        default=1, verbose_name='أقصى مدة للإرسال بعد الإصدار (أيام)',
        help_text='فاتورة أقدم من كده بيظهر عليها تحذير وقت الاعتماد والرفع — المنظومة ممكن ترفضها.')
    # Shared secret used by the Local Signer: "Authorization: Bearer <api_token>".
    api_token = EncryptedCharField(max_length=300, blank=True, default='', editable=False,
                                 verbose_name="مفتاح ربط برنامج التوقيع (API Token)")

    class Meta:
        verbose_name = "إعدادات الفاتورة الإلكترونية"
        verbose_name_plural = "إعدادات الفاتورة الإلكترونية"

    @property
    def is_production(self):
        return self.mode == self.PRODUCTION

    @property
    def is_simulation(self):
        return self.mode == self.SIMULATION

    @staticmethod
    def generate_api_token():
        return secrets.token_urlsafe(32)

    def regenerate_api_token(self):
        self.api_token = self.generate_api_token()
        self.save(update_fields=['api_token'])
        return self.api_token

    def save(self, *args, **kwargs):
        # one settings row: a second one would make "which credentials?" ambiguous
        if self._state.adding and TaxIntegrationSettings.objects.exists():
            raise ValueError('إعدادات الفاتورة الإلكترونية صف واحد بس — عدّل الموجود.')
        if not self.api_token:
            self.api_token = self.generate_api_token()
            update_fields = kwargs.get('update_fields')
            if update_fields is not None and 'api_token' not in update_fields:
                kwargs['update_fields'] = list(update_fields) + ['api_token']
        super().save(*args, **kwargs)

    def __str__(self):
        return f"إعدادات الضرائب - {self.get_mode_display()}"


def excluded_from_eta(invoice):
    """A shortage invoice («عجز مبيعات») when SystemSetting.einvoice_rep_shortage is off: never sent."""
    partner = getattr(invoice, 'partner', None)
    if partner is None or not partner.is_rep_shortage:
        return False
    from apps.tenant.core.models import SystemSetting
    return not SystemSetting.get_settings().einvoice_rep_shortage


class EInvoiceLog(models.Model):
    STATUS_CHOICES = [
        ('WAITING_APPROVAL', 'في انتظار التأكيد'),
        ('PENDING', 'قيد الانتظار'),
        ('SIGNED', 'تم التوقيع'),
        ('SUBMITTED', 'تم الإرسال للضرائب'),
        ('VALID', 'مقبولة (Valid)'),
        ('INVALID', 'مرفوضة (Invalid)'),
        ('ERROR', 'خطأ في الإرسال'),
        ('REJECTED', 'مرفوضة من المستلم'),
        ('CANCEL_PENDING', 'ملغاة بالبرنامج — مطلوب إلغاؤها لدى الضرائب'),
        ('CANCEL_REQUESTED', 'تم طلب الإلغاء من الضرائب'),
        ('CANCELLED', 'ملغاة لدى الضرائب'),
        ('CANCEL_DECLINED', 'العميل رفض الإلغاء — اعمل مرتجع (إشعار دائن)'),
        ('REJECT_REQUESTED', 'العميل طلب رفض الفاتورة'),
    ]
    
    invoice = models.OneToOneField(Invoice, on_delete=models.PROTECT, related_name='einvoice_log', verbose_name="الفاتورة")
    # 4) the Local Signer / status sync look these up all the time
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='WAITING_APPROVAL', db_index=True,
                              verbose_name="الحالة")
    uuid = models.CharField(max_length=255, blank=True, null=True, db_index=True, verbose_name="UUID الفاتورة بالضرائب")
    submission_id = models.CharField(max_length=255, blank=True, null=True, db_index=True,
                                     verbose_name="رقم الإرسال (Submission ID)")
    # ETA "longId": the long unique id meant for document printouts (anonymous lookup).
    long_id = models.CharField(max_length=100, blank=True, default='', verbose_name="الرقم الطويل للطباعة (Long ID)")
    # Public read-only link to the document at the ETA (from Search Documents: publicUrl)
    public_url = models.URLField(max_length=500, blank=True, default='', verbose_name="رابط الفاتورة لدى الضرائب")
    signed_payload = models.JSONField(blank=True, null=True, verbose_name="ملف التوقيع (JSON)")
    eta_response = models.JSONField(blank=True, null=True, verbose_name="رد مصلحة الضرائب")
    # What the document sent to the ETA says (official formulas, 5 places — einvoicing.services), kept next to
    # the invoice's own 2-place figures: rounding_diff = the invoice's VAT − the document's VAT (T1).
    # Recorded when the document is built for signing and again from the signed payload.
    eta_tax_total = models.DecimalField(max_digits=18, decimal_places=5, null=True, blank=True,
                                        verbose_name='ضريبة القيمة المضافة في المستند (T1)')
    eta_total = models.DecimalField(max_digits=18, decimal_places=5, null=True, blank=True,
                                    verbose_name='إجمالي المستند')
    # per tax: {tax type id: {kind, eta (the document's 5-place amount), booked (the tax lines'), diff}}
    tax_breakdown = models.JSONField(default=dict, blank=True, verbose_name='الضرايب حسب النوع')
    rounding_diff = models.DecimalField(max_digits=18, decimal_places=5, null=True, blank=True,
                                        verbose_name='فرق التقريب (ضريبة الفاتورة − ضريبة المستند)')
    # the VAT close that settled this document's rounding difference — once per document, whatever the
    # invoice date (a document accepted after its month was closed is settled by the next close)
    settlement = models.ForeignKey('accounting.TaxSettlement', on_delete=models.PROTECT, null=True, blank=True,
                                   related_name='einvoice_logs', verbose_name='التسوية الضريبية اللي سوّت فرقه')
    # made in the simulation mode: never at the ETA (its rounding difference is never settled by a VAT close; back to
    # the queue when the mode leaves the simulation)
    simulated = models.BooleanField(default=False, db_index=True, verbose_name='محاكاة')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="تاريخ الإنشاء")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="تاريخ التحديث")
    
    # documents the ETA holds as valid (a cancel / reject request that was not granted leaves it valid)
    ACCEPTED_STATES = ('VALID', 'CANCEL_REQUESTED', 'CANCEL_DECLINED', 'REJECT_REQUESTED')
    # the ETA holds the document: its invoice is not cancelled in the program until the ETA cancelled it
    # (CANCELLED) — ask the cancellation from the e-invoice screen first, or make a return. CANCEL_PENDING (old
    # records only) is never set any more.
    HELD_BY_ETA = ('SUBMITTED', 'VALID', 'CANCEL_REQUESTED', 'CANCEL_DECLINED', 'REJECT_REQUESTED')
    HELD_MESSAGE = 'الفاتورة مقبولة لدى الضرائب: اطلب إلغاءها من شاشة الفاتورة الإلكترونية الأول، أو اعمل مرتجع.'

    @classmethod
    def held_by_eta(cls, invoice):
        return cls.objects.filter(invoice=invoice, status__in=cls.HELD_BY_ETA).exists()

    def record_eta_totals(self, document, save=True):
        """Keep the document's taxes and total, and the rounding difference against the invoice's tax lines — per tax
        (tax_breakdown {tax type id: {kind, eta, booked, diff}}); eta_tax_total / rounding_diff: the added taxes."""
        from decimal import Decimal
        from .services import document_tax_by_type
        from apps.tenant.accounting.models import TaxType
        breakdown, eta_add, diff_add = {}, Decimal('0'), Decimal('0')
        per_type = document_tax_by_type(self.invoice)
        # the document is the reference: what it declares per ETA tax type (T1, T4 …) is split over the invoice's
        # taxes of that type as the lines give it, any gap on the first of them
        eta_types = dict(TaxType.objects.filter(pk__in=per_type).values_list('pk', 'eta_type'))
        declared = {}
        for t in document.get('taxTotals') or ():
            declared[t.get('taxType')] = declared.get(t.get('taxType'), Decimal('0')) + Decimal(str(t.get('amount') or 0))
        for code, amount in declared.items():
            ids = [i for i in per_type if eta_types.get(i) == code]
            if ids:
                gap = amount - sum((per_type[i][1] for i in ids), Decimal('0'))
                kind, eta, booked = per_type[ids[0]]
                per_type[ids[0]] = (kind, eta + gap, booked)
        for type_id, (kind, eta, booked) in per_type.items():
            breakdown[str(type_id)] = {'kind': kind, 'eta': str(eta), 'booked': str(booked), 'diff': str(booked - eta)}
            if kind == 'ADD':
                eta_add += eta
                diff_add += booked - eta
        self.tax_breakdown = breakdown
        self._check_strict(breakdown)
        self.eta_tax_total = eta_add
        self.eta_total = Decimal(str(document.get('totalAmount') or 0))
        self.rounding_diff = diff_add
        if save:
            self.save(update_fields=['eta_tax_total', 'eta_total', 'rounding_diff', 'tax_breakdown', 'updated_at'])

    def _check_strict(self, breakdown):
        """Test-only (settings.TAX_POSTING_STRICT): per tax, the document's amount minus its rounding difference is
        what the journal booked on that tax's account; the difference itself is small (rounding, under a pound)."""
        from decimal import Decimal
        from django.conf import settings
        if not getattr(settings, 'TAX_POSTING_STRICT', False) or not self.invoice.journal_entry_id:
            return
        from django.db.models import Sum
        from apps.tenant.invoicing.models import InvoiceLineTax
        from apps.tenant.services.journal_service import _get_system_account
        by_code = {}
        for type_id, b in breakdown.items():
            code = (InvoiceLineTax.objects.filter(line__invoice=self.invoice, tax_type_id=type_id)
                    .values_list('account_code', flat=True).first())
            eta_less_diff = Decimal(b['eta']) + Decimal(b['diff'])
            if abs(Decimal(b['diff'])) >= 1:
                raise AssertionError(f'{self.invoice.invoice_number}: tax {type_id} differs by {b["diff"]}')
            by_code[code] = by_code.get(code, Decimal('0')) + eta_less_diff
        for code, amount in by_code.items():
            got = self.invoice.journal_entry.items.filter(account=_get_system_account(code)).aggregate(
                d=Sum('debit'), c=Sum('credit'))
            booked = abs((got['d'] or Decimal('0')) - (got['c'] or Decimal('0')))
            if booked != amount:
                raise AssertionError(f'{self.invoice.invoice_number}: e-invoice {amount} != journal {booked} on {code}')

    class Meta:
        verbose_name = "سجل الفاتورة الإلكترونية"
        verbose_name_plural = "سجل الفواتير الإلكترونية"
        permissions = [
            ('cancel_einvoice', 'إلغاء فاتورة مرسلة لدى الضرائب'),
            ('reject_received_einvoice', 'رفض فاتورة واردة من مورد'),
            ('manage_egs_codes', 'تسجيل أكواد الأصناف EGS'),
        ]

    def __str__(self):
        return f"سجل فاتورة {self.invoice.id} - {self.get_status_display()}"
