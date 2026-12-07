"""
التسوية الضريبية: إقفال ضريبة القيمة المضافة لفترة، وسداد المستحق، وسداد ضريبة الخصم والإضافة.
Balances are read from the ledger up to the chosen date (database aggregates).
"""
from django.utils import timezone
import datetime
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import DecimalField, F, Sum, Value
from django.db.models.functions import Coalesce

from .models import JournalEntry, JournalItem, TaxSettlement
from apps.tenant.core.money import money

ZERO = Decimal('0')
MONEY = DecimalField(max_digits=20, decimal_places=2)
OUTPUT_VAT, INPUT_VAT, VAT_PAYABLE, WHT_PAYABLE, WHT_RECEIVABLE = '2130', '1190', '2135', '2120', '1155'
ROUNDING = '5115'          # فروق التقريب — resolved through account_mapping like every system account


def _balance(code, as_of, credit_side=True):
    """Own balance of the account ``code`` (posted, up to ``as_of``): credit-debit for a
    liability, debit-credit for an asset."""
    from apps.tenant.services.journal_service import _get_system_account
    acc = _get_system_account(code)
    expr = F('credit') - F('debit') if credit_side else F('debit') - F('credit')
    return JournalItem.objects.filter(account=acc, entry__status=JournalEntry.POSTED, entry__date__lte=as_of).aggregate(
        s=Coalesce(Sum(expr), Value(ZERO), output_field=MONEY))['s'], acc


def position(as_of=None):
    as_of = as_of or timezone.localdate()
    out_vat, _ = _balance(OUTPUT_VAT, as_of)
    in_vat, _ = _balance(INPUT_VAT, as_of, credit_side=False)
    payable, _ = _balance(VAT_PAYABLE, as_of)
    wht, _ = _balance(WHT_PAYABLE, as_of)
    wht_rec, _ = _balance(WHT_RECEIVABLE, as_of, credit_side=False)
    return {'as_of': as_of, 'output_vat': out_vat, 'input_vat': in_vat, 'net_vat': out_vat - in_vat,
            'vat_payable': payable, 'wht_payable': wht, 'wht_receivable': wht_rec}


def _post(obj, label, lines, user):
    """Posted entry dated on the settlement date (the closing belongs to its period)."""
    from apps.tenant.accounting.posting import post_entry
    return post_entry(date=obj.date, reference=f'TAX-{obj.kind}-{obj.pk}', description=label, lines=lines,
                      user=user, source=obj)


def eta_documents_by_type(period_end):
    """eta_documents_vat per tax: (log ids, {tax type id: (the documents' amount, Σ rounding diff)}), signed (a credit
    note negative) — from each accepted, unsettled log's tax_breakdown. Locks the rows."""
    from apps.tenant.einvoicing.models import EInvoiceLog
    from apps.tenant.invoicing.models import Invoice
    rows = list(EInvoiceLog.objects.select_for_update(of=('self',)).filter(
        status__in=EInvoiceLog.ACCEPTED_STATES, settlement__isnull=True, invoice__status=Invoice.POSTED,
        invoice__date__lte=period_end, eta_tax_total__isnull=False,
        simulated=False,                       # a simulated document is not at the ETA: its difference is not settled
    ).order_by('pk').values_list('pk', 'invoice__invoice_type', 'tax_breakdown'))
    out = {}
    for _pk, invoice_type, breakdown in rows:
        sign = -1 if invoice_type in Invoice.CREDIT_NOTE_TYPES else 1
        for type_id, b in (breakdown or {}).items():
            eta, diff = out.get(int(type_id), (ZERO, ZERO))
            out[int(type_id)] = (eta + sign * Decimal(b['eta']), diff + sign * Decimal(b['diff']))
    return [r[0] for r in rows], out


def close_vat(period_end, user=None):
    """Move the balances of each «تُضاف» tax up to ``period_end`` into 2135 (payable) — tax by tax (taxes sharing
    the same accounts are one balance in the ledger, closed together).

    For each: its output (its sales account) is declared as the accepted ETA documents say (official 5-place
    formulas), not as the invoices' own 2-place figures: declared = money(books − Σ rounding diff of its accepted
    documents not settled yet); the difference goes to the rounding account in the same entry; its input (its
    purchase account) is set off up to the declared output, the rest carried:
        Dr sales account (the whole balance)  Cr purchase account / 2135 (declared)  Cr|Dr rounding (the difference)"""
    from collections import OrderedDict
    from apps.tenant.accounting.models import TaxType, ensure_open_period
    from apps.tenant.core.money import money
    from apps.tenant.services.journal_service import _get_system_account
    ensure_open_period(period_end)
    with transaction.atomic():
        log_ids, by_type = eta_documents_by_type(period_end)
        groups = OrderedDict()
        for t in TaxType.objects.filter(kind=TaxType.ADD).order_by('sequence', 'id'):
            groups.setdefault((t.sales_account_code, t.purchase_account_code), []).append(t)
        label = f'إقفال ضريبة القيمة المضافة حتى {period_end}'
        lines, breakdown = [], []
        totals = {'out': ZERO, 'in': ZERO, 'declared': ZERO, 'payable': ZERO, 'eta': ZERO, 'adjustment': ZERO}
        for (sales_code, purchase_code), types in groups.items():
            out_vat, out_acc = _balance(sales_code, period_end)
            in_vat, in_acc = _balance(purchase_code, period_end, credit_side=False)
            if out_vat <= 0:
                continue                                  # nothing to declare: its input stays carried
            eta = sum((by_type.get(t.pk, (ZERO, ZERO))[0] for t in types), ZERO)
            diff = sum((by_type.get(t.pk, (ZERO, ZERO))[1] for t in types), ZERO)
            declared = money(out_vat - diff)
            adjustment = out_vat - declared
            settled_input = max(min(in_vat, declared), ZERO)
            payable = max(declared - in_vat, ZERO)
            names = '، '.join(t.name for t in types)
            lines.append((out_acc, out_vat, ZERO, f'{label} - {names} (المبيعات)'))
            if settled_input > 0:
                lines.append((in_acc, ZERO, settled_input, f'{label} - {names} (المشتريات المخصومة)'))
            if payable > 0:
                lines.append((_get_system_account(VAT_PAYABLE), ZERO, payable, f'{label} - {names} (المستحق)'))
            if adjustment:
                lines.append((_get_system_account(ROUNDING), ZERO if adjustment > 0 else -adjustment,
                              adjustment if adjustment > 0 else ZERO, f'{label} - {names} (فروق تقريب)'))
            breakdown.append({'taxes': [t.pk for t in types], 'names': names, 'output': str(out_vat),
                              'input': str(in_vat), 'declared': str(declared), 'payable': str(payable),
                              'eta': str(eta), 'adjustment': str(adjustment)})
            for k, v in (('out', out_vat), ('in', in_vat), ('declared', declared), ('payable', payable),
                         ('eta', eta), ('adjustment', adjustment)):
                totals[k] += v
        if not breakdown:
            raise ValidationError('مفيش ضريبة مبيعات تتقفل لحد التاريخ ده (ضريبة المشتريات بتفضل رصيد مرحّل).')
        obj = TaxSettlement.objects.create(kind=TaxSettlement.VAT_CLOSE, date=period_end, period_end=period_end,
                                           output_vat=totals['declared'], input_vat=totals['in'],
                                           amount=totals['payable'], eta_output_vat=totals['eta'],
                                           rounding_adjustment=totals['adjustment'], breakdown=breakdown,
                                           created_by=user)
        obj.journal_entry = _post(obj, label, lines, user)
        obj.save(update_fields=['journal_entry'])
        if log_ids:                                  # these documents' differences are settled — never again
            from apps.tenant.einvoicing.models import EInvoiceLog
            EInvoiceLog.objects.filter(pk__in=log_ids).update(settlement=obj)
    return obj


def pay(kind, amount, treasury, bank, user=None, date=None):
    """Pay the VAT payable (2135) or the withholding tax collected from suppliers (2120)."""
    from apps.tenant.hr.payroll_payments import _source_account
    from apps.tenant.services.journal_service import _get_system_account
    date = date or timezone.localdate()
    code = VAT_PAYABLE if kind == TaxSettlement.VAT_PAY else WHT_PAYABLE
    amount = money(Decimal(amount or 0))
    with transaction.atomic():
        due, acc = _balance(code, date)
        if amount <= 0 or amount > due:
            raise ValidationError(f'المبلغ لازم يكون أكبر من صفر ومش أكبر من المستحق ({due}).')
        src = _source_account(treasury, bank, amount)
        obj = TaxSettlement.objects.create(kind=kind, date=date, period_end=date, amount=amount, treasury=treasury,
                                           bank_account=bank, created_by=user)
        label = f'{obj.get_kind_display()} — {date}'
        obj.journal_entry = _post(obj, label, [(acc, amount, ZERO, label), (src, ZERO, amount, label)], user)
        obj.save(update_fields=['journal_entry'])
    return obj
