"""الأصول الثابتة والقروض (مراجعة المحاسبة 5/5): the opening entry of an existing asset, the register against the
ledger, the month a depreciation run may take, the supplier's own account, and the fixes — «إلغاء آخر إهلاك»,
«إلغاء الاستبعاد», «إلغاء سداد قسط» — each with a reason, logged, by ordinary entries."""
import calendar
import datetime
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

ZERO = Decimal('0')
OPENING_PREFIX = 'OPENING-ASSET'
REVERT_ASSET = 'accounting.revert_fixedasset'
REVERT_INSTALLMENT = 'accounting.revert_loaninstallment'


def month_end(year, month):
    return datetime.date(int(year), int(month), calendar.monthrange(int(year), int(month))[1])


def check_run_date(year, month, run_date):
    """A depreciation run of (year, month) is dated inside that month."""
    first, last = datetime.date(int(year), int(month), 1), month_end(year, month)
    if not (first <= run_date <= last):
        raise ValidationError(f'تاريخ ترحيل إهلاك شهر {int(month):02d}/{year} لازم يكون جوّه الشهر '
                              f'({first:%Y-%m-%d} — {last:%Y-%m-%d}).')


def in_month(asset, year, month):
    """The asset takes the depreciation of (year, month) only if it was bought by the month's last day."""
    return asset.purchase_date <= month_end(year, month)


def opening_reference(asset):
    return f'{OPENING_PREFIX}-{asset.pk}'


def opening_entry(asset):
    from .models import JournalEntry
    return JournalEntry.objects.filter(reference=opening_reference(asset)).first() if asset.pk else None


def opening_amounts(asset):
    """(cost, opening accumulated depreciation, net to 3999)."""
    cost = Decimal(str(asset.purchase_cost or 0))
    dep = Decimal(str(asset.opening_accumulated_depreciation or 0))
    return cost, dep, cost - dep


def opening_date(asset):
    """The opening entry's date: the asset's opening-balance date, else today — like a treasury's (never the
    purchase date: an old asset would land in closed years and split the opening trial balance)."""
    return asset.opening_balance_date or timezone.localdate()


def book_asset_opening(asset):
    """The opening entry of an asset that existed before the system (like a treasury's book_opening_balance):
    Dr the asset account (cost) / Cr the accumulated depreciation (its opening part, if any) / Cr 3999 (the net),
    dated its opening-balance date (else today), reference OPENING-ASSET-<id>. Idempotent: a posted one is
    returned as it is."""
    from apps.tenant.services.journal_service import _get_system_account
    from .models import JournalEntry, JournalItem
    cost, dep, net = opening_amounts(asset)
    if cost <= 0:
        return None
    with transaction.atomic():
        existing = JournalEntry.objects.select_for_update(of=('self',)).filter(reference=opening_reference(asset)).first()
        if existing is not None and existing.status == JournalEntry.POSTED:
            return existing
        if existing is not None:
            existing.items.all().delete()
            entry = existing
        else:
            if not asset.opening_balance_date:                # the date it is booked at is kept on the asset
                asset.opening_balance_date = opening_date(asset)
                type(asset).objects.filter(pk=asset.pk).update(opening_balance_date=asset.opening_balance_date)
            entry = JournalEntry.objects.create(date=asset.opening_balance_date, reference=opening_reference(asset),
                                                description=f'رصيد افتتاحي - أصل {asset.code} {asset.name}',
                                                status=JournalEntry.DRAFT)
        from django.contrib.contenttypes.models import ContentType
        entry.content_type = ContentType.objects.get_for_model(asset)
        entry.object_id = asset.pk
        entry.save(update_fields=['content_type', 'object_id'])
        JournalItem.objects.create(entry=entry, account=asset.asset_account, debit=cost, credit=ZERO,
                                   description=f'تكلفة أصل قائم {asset.name}')
        if dep > 0:
            JournalItem.objects.create(entry=entry, account=asset.accumulated_depreciation_account, debit=ZERO,
                                       credit=dep, description=f'مجمع إهلاك سابق {asset.name}')
        if net > 0:
            JournalItem.objects.create(entry=entry, account=_get_system_account('3999'), debit=ZERO, credit=net,
                                       description=f'رصيد افتتاحي - أصل {asset.name}')
        entry.post()
        return entry


def assets_without_opening():
    """Opening-balance assets with no opening entry yet (made before it was booked automatically)."""
    from .models import FixedAsset, JournalEntry
    booked = set(JournalEntry.objects.filter(reference__startswith=f'{OPENING_PREFIX}-')
                 .values_list('reference', flat=True))
    return [a for a in FixedAsset.objects.filter(is_opening_balance=True).select_related('asset_account').order_by('pk')
            if opening_reference(a) not in booked]


def has_postings(asset):
    """The asset has a purchase entry, an opening entry, or a depreciation log: its accounts / date are locked."""
    if not asset.pk:
        return False
    return bool(asset.purchase_entry_id) or asset.depreciation_logs.exists() or opening_entry(asset) is not None


def supplier_payable_account(supplier):
    """The supplier's OWN account for a credit purchase — never the general 2110 (like a cheque's partner)."""
    acc = supplier.payable_account or supplier.account
    if acc is None or acc.code in ('2110', '1130') or acc.children.exists():
        raise ValidationError(f'المورد «{supplier.name}» مالوش حساب خاص بيه — افتح شاشته واحفظها علشان يتعمله حساب.')
    return acc


def register_vs_ledger():
    """«سجل الأصول مقابل الأستاذ»: per asset account and accumulated-depreciation account, the register (cost of the
    assets not disposed; their opening depreciation + logs) against the ledger balance, and the difference."""
    from .models import Account, AssetDepreciationLog, FixedAsset, JournalItem
    live = FixedAsset.objects.exclude(status=FixedAsset.AssetStatus.DISPOSED)
    cost = {r['asset_account']: r['s'] for r in live.values('asset_account').annotate(s=Sum('purchase_cost'))}
    opening = {r['accumulated_depreciation_account']: r['s'] for r in
               live.values('accumulated_depreciation_account').annotate(s=Sum('opening_accumulated_depreciation'))}
    logged = {r['asset__accumulated_depreciation_account']: r['s'] for r in
              AssetDepreciationLog.objects.filter(asset__in=live).values('asset__accumulated_depreciation_account')
              .annotate(s=Sum('amount'))}
    acc_ids = set(FixedAsset.objects.values_list('asset_account', flat=True))
    dep_ids = set(FixedAsset.objects.values_list('accumulated_depreciation_account', flat=True))
    sums = {r['account']: (r['d'] or ZERO) - (r['c'] or ZERO) for r in
            JournalItem.objects.filter(entry__status='POSTED', account__in=acc_ids | dep_ids)
            .values('account').annotate(d=Sum('debit'), c=Sum('credit'))}
    accounts = Account.objects.in_bulk(acc_ids | dep_ids)
    rows = []
    for pk in sorted(acc_ids, key=lambda i: accounts[i].code):
        reg, led = cost.get(pk) or ZERO, sums.get(pk, ZERO)
        rows.append({'account': accounts[pk], 'kind': 'تكلفة الأصول', 'register': reg, 'ledger': led, 'diff': reg - led})
    for pk in sorted(dep_ids, key=lambda i: accounts[i].code):
        reg = (opening.get(pk) or ZERO) + (logged.get(pk) or ZERO)
        led = -sums.get(pk, ZERO)                          # a credit balance, shown positive
        rows.append({'account': accounts[pk], 'kind': 'مجمع الإهلاك', 'register': reg, 'ledger': led, 'diff': reg - led})
    return rows


def _reason(reason):
    reason = (reason or '').strip()
    if len(reason) < 3:
        raise ValidationError('اكتب سبب التصليح.')
    return reason


def _log(obj, label, before, after, reason, user):
    from apps.tenant.core.audit import _write
    _write('UPDATE', obj, changes={label: [before, f'{after} — السبب: {reason}']}, user=user)


def revert_last_depreciation(asset, reason, user):
    """«إلغاء آخر إهلاك»: the asset's LAST log only — its own share reversed by a two-line entry (the month's entry is
    shared by every asset, so it is not reversed), the log deleted, FULLY_DEPRECIATED → ACTIVE."""
    from apps.tenant.services.journal_service import unique_reference
    from .models import FixedAsset, JournalEntry, JournalItem
    if user is None or not user.has_perm(REVERT_ASSET):
        raise ValidationError('إلغاء الإهلاك محتاج صلاحية «تصليح الأصول».')
    reason = _reason(reason)
    with transaction.atomic():
        asset = FixedAsset.objects.select_for_update(of=('self',)).get(pk=asset.pk)
        if asset.status == FixedAsset.AssetStatus.DISPOSED:
            raise ValidationError('الأصل مستبعد — الغي الاستبعاد الأول.')
        log = asset.depreciation_logs.order_by('-year', '-month', '-id').first()
        if log is None:
            raise ValidationError('الأصل مالوش إهلاك يتلغي.')
        when = max(timezone.localdate(), log.date)
        entry = JournalEntry.objects.create(
            date=when, reference=unique_reference(f'AST-DEP-REV-{asset.pk}-{log.year}-{log.month:02d}'),
            description=f'إلغاء إهلاك {log.month:02d}/{log.year} للأصل {asset.code} - {asset.name}: {reason}',
            status=JournalEntry.DRAFT, created_by=user)
        JournalItem.objects.create(entry=entry, account=asset.accumulated_depreciation_account, debit=log.amount,
                                   credit=ZERO, description=f'إلغاء إهلاك {asset.name}')
        JournalItem.objects.create(entry=entry, account=asset.depreciation_expense_account, debit=ZERO,
                                   credit=log.amount, description=f'إلغاء إهلاك {asset.name}')
        entry.post(user=user, document=asset)
        label = f'{log.month:02d}/{log.year} ({log.amount})'
        log.delete()
        if asset.status == FixedAsset.AssetStatus.FULLY_DEPRECIATED:
            asset.status = FixedAsset.AssetStatus.ACTIVE
            FixedAsset.objects.filter(pk=asset.pk).update(status=asset.status)
        _log(asset, 'إلغاء آخر إهلاك', label, f'قيد {entry.reference}', reason, user)
        return entry


def revert_disposal(asset, reason, user):
    """«إلغاء الاستبعاد»: the disposal entry reversed, the asset back to what it was (active, or fully depreciated)."""
    from apps.tenant.services.journal_service import reverse_journal_entry
    from .models import FixedAsset
    if user is None or not user.has_perm(REVERT_ASSET):
        raise ValidationError('إلغاء الاستبعاد محتاج صلاحية «تصليح الأصول».')
    reason = _reason(reason)
    with transaction.atomic():
        asset = FixedAsset.objects.select_for_update(of=('self',)).get(pk=asset.pk)
        if asset.status != FixedAsset.AssetStatus.DISPOSED or not asset.disposal_entry_id:
            raise ValidationError('الأصل مش مستبعد.')
        rev = reverse_journal_entry(asset.disposal_entry, reason=f'إلغاء استبعاد {asset.code}: {reason}', user=user)
        full = asset.depreciable_base > 0 and asset.total_accumulated_depreciation >= asset.depreciable_base
        before = f'مستبعد {asset.disposal_date} بـ {asset.disposal_amount}'
        FixedAsset.objects.filter(pk=asset.pk).update(
            status=FixedAsset.AssetStatus.FULLY_DEPRECIATED if full else FixedAsset.AssetStatus.ACTIVE,
            disposal_date=None, disposal_amount=ZERO, disposal_entry=None, disposal_notes='')
        _log(asset, 'إلغاء الاستبعاد', before, f'قيد عكسي {rev.reference}', reason, user)
        return rev


def revert_last_installment(loan, reason, user):
    """«إلغاء سداد قسط»: the LAST paid installment only — its entry reversed (the money comes back to its box: no
    balance check), unpaid again, the loan ACTIVE."""
    from apps.tenant.services.journal_service import reverse_journal_entry
    from .models import Loan, LoanInstallment
    if user is None or not user.has_perm(REVERT_INSTALLMENT):
        raise ValidationError('إلغاء سداد القسط محتاج صلاحية «إلغاء سداد قسط».')
    reason = _reason(reason)
    with transaction.atomic():
        loan = Loan.objects.select_for_update(of=('self',)).get(pk=loan.pk)
        inst = (LoanInstallment.objects.select_for_update(of=('self',)).filter(loan=loan, is_paid=True)
                .order_by('-installment_number').first())
        if inst is None:
            raise ValidationError('مفيش قسط مدفوع يتلغي.')
        rev = None
        if inst.payment_entry_id:
            rev = reverse_journal_entry(inst.payment_entry, reason=f'إلغاء سداد قسط #{inst.installment_number} '
                                                                   f'لقرض {loan.code}: {reason}', user=user)
        before = f'قسط #{inst.installment_number} مدفوع {inst.payment_date}'
        LoanInstallment.objects.filter(pk=inst.pk).update(is_paid=False, payment_date=None, payment_entry=None,
                                                         paid_treasury=None, paid_bank=None, payment_notes='')
        Loan.objects.filter(pk=loan.pk).update(status=Loan.LoanStatus.ACTIVE)
        _log(loan, 'إلغاء سداد قسط', before, f'قيد عكسي {rev.reference if rev else "—"}', reason, user)
        return rev


ACQUISITION_SOURCES = (('OPENING', 'رصيد افتتاحي (موجودة قبل البرنامج)'), ('TREASURY', 'شراء نقدي من خزنة'),
                       ('BANK', 'شراء بنكي'), ('SUPPLIER', 'شراء آجل من مورد'))


def book_asset_acquisition(asset, source, treasury=None, bank_account=None, supplier=None, user=None):
    """How a new fixed asset enters the books: OPENING → its opening entry (book_asset_opening, at its opening-balance
    date); TREASURY / BANK → Dr asset / Cr the box (never below zero, locked); SUPPLIER → Dr asset / Cr the
    supplier's own account. Returns the entry (or None for nothing to book)."""
    from apps.tenant.services.journal_service import unique_reference
    from .models import JournalEntry, JournalItem, guard_money_out
    if source == 'OPENING' or asset.is_opening_balance:
        if not asset.is_opening_balance:
            asset.is_opening_balance = True
            type(asset).objects.filter(pk=asset.pk).update(is_opening_balance=True)
        return book_asset_opening(asset)
    if source == 'TREASURY':
        if treasury is None:
            raise ValidationError('حدد الخزنة اللي اتدفع منها تمن الأصل.')
        from apps.tenant.invoicing.shift_services import guard_other_shift_drawer
        guard_other_shift_drawer(treasury=treasury, user=user)
        credit_acc, how = treasury.ensure_account(), f'سداد نقدي من {treasury.name}'
    elif source == 'BANK':
        if bank_account is None:
            raise ValidationError('حدد البنك اللي اتدفع منه تمن الأصل.')
        credit_acc, how = bank_account.ensure_account(), f'سداد بنكي من {bank_account.name}'
    elif source == 'SUPPLIER':
        if supplier is None:
            raise ValidationError('حدد المورد للشراء الآجل.')
        credit_acc, how = supplier_payable_account(supplier), f'شراء آجل من المورد {supplier.name}'
    else:
        raise ValidationError('مصدر تكلفة الأصل غير صالح.')
    if credit_acc is None:
        raise ValidationError('حساب الدفع مش مربوط بالشجرة.')
    if source in ('TREASURY', 'BANK'):
        from .money_access import assert_can_pay_from
        assert_can_pay_from(user, credit_acc)

    def _book():
        entry = JournalEntry.objects.create(
            date=asset.purchase_date, reference=unique_reference(f'AST-PUR-{asset.purchase_date.year}-{asset.id:04d}'),
            description=f'إثبات شراء أصل ثابت {asset.code} - {asset.name} ({how})', status=JournalEntry.POSTED)
        JournalItem.objects.create(entry=entry, account=asset.asset_account, debit=asset.purchase_cost, credit=ZERO,
                                   description=f'تكلفة شراء أصل {asset.name}')
        JournalItem.objects.create(entry=entry, account=credit_acc, debit=ZERO, credit=asset.purchase_cost,
                                   description=f'سداد تكلفة أصل {asset.name}')
        entry.post(document=asset)
        type(asset).objects.filter(pk=asset.pk).update(purchase_entry=entry)
        asset.purchase_entry = entry
        return entry
    return guard_money_out({credit_acc.pk} if source in ('TREASURY', 'BANK') else set(), _book)
