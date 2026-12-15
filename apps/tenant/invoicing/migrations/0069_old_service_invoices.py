"""Every delivered ticket and every posted rental contract has its service invoice now, whatever its customer: the old
ones that have none get theirs — dated the day they happened, with the figures their entries booked. Papers only: no
entry, no stock, and nothing is put in the e-invoice queue (EInvoiceLog is never touched here)."""
import re
from decimal import Decimal

from django.db import migrations
from django.db.models import Max, Sum
from django.utils import timezone

from apps.tenant.core.money import money
from apps.tenant.partners.terms import compute_due_date

ZERO = Decimal('0')
PRODUCTS = {'LABOR': ('SRV-MAINT-LABOR', 'مصنعية صيانة'), 'RENT': ('SRV-RENT', 'إيجار معدات'),
            'PENALTY': ('SRV-RENT-PENALTY', 'غرامة إيجار معدات')}


class Writer:
    def __init__(self, apps):
        self.apps = apps
        self.Invoice = apps.get_model('invoicing', 'Invoice')
        self.Line = apps.get_model('invoicing', 'InvoiceLine')
        self.LineTax = apps.get_model('invoicing', 'InvoiceLineTax')
        TaxType = apps.get_model('accounting', 'TaxType')
        self.vat = (TaxType.objects.filter(code='VAT').first()
                    or TaxType.objects.filter(kind='ADD').order_by('id').first())
        self.products = {}

    def product(self, key):
        if key not in self.products:
            Product = self.apps.get_model('inventory', 'Product')
            Category = self.apps.get_model('inventory', 'Category')
            sku, name = PRODUCTS[key]
            found = Product.objects.filter(sku=sku).first()
            if found is None:
                cat = Category.objects.filter(name='خدمات', parent=None).first()
                if cat is None:                  # a root of its own tree (the tree fields, by hand)
                    tree = (Category.objects.aggregate(m=Max('tree_id'))['m'] or 0) + 1
                    cat = Category.objects.create(name='خدمات', lft=1, rght=2, level=0, tree_id=tree)
                found = Product.objects.create(sku=sku, name=name, category=cat, product_type='SERVICE',
                                               sale_price=ZERO, is_taxable=True)
            self.products[key] = found
        return self.products[key]

    def number(self, prefix):
        Sequence = self.apps.get_model('core', 'DocumentSequence')
        seq = Sequence.objects.select_for_update().filter(key=f'INVOICE:{prefix}').first()
        if seq is None:
            used = [int(m.group(1)) for m in (re.match(re.escape(prefix) + r'(\d+)$', n) for n in
                    self.Invoice.objects.filter(invoice_number__startswith=prefix)
                    .values_list('invoice_number', flat=True)) if m]
            seq = Sequence.objects.create(key=f'INVOICE:{prefix}', last_value=max(used, default=0))
        seq.last_value += 1
        seq.save(update_fields=['last_value'])
        return f'{prefix}{seq.last_value:05d}'

    def warehouse(self, branch_id):
        Warehouse = self.apps.get_model('inventory', 'Warehouse')
        return (Warehouse.objects.filter(branch_id=branch_id).order_by('id').first()
                or Warehouse.objects.order_by('id').first())

    def write(self, *, kind, partner, branch_id, warehouse, date, lines, vat, notes, payment_type, legs=None,
              parent=None):
        """lines: [(product, quantity, unit price)]; ``vat``: what the entry booked."""
        lines = [(p, Decimal(q), Decimal(u), money(Decimal(q) * Decimal(u))) for p, q, u in lines if Decimal(q) > 0]
        net = sum((x[3] for x in lines), ZERO)
        vat = max(money(vat or ZERO), ZERO)
        if net <= 0 or warehouse is None or branch_id is None or (vat and self.vat is None):
            return None
        legs = legs or {}
        total = net + vat
        credit = (total if payment_type == 'CREDIT' else legs.get('paid_credit', ZERO) if payment_type == 'SPLIT'
                  else ZERO)
        sale = kind == 'SERVICE'
        inv = self.Invoice.objects.create(
            invoice_number=self.number(f'{"SRV" if sale else "RSRV"}-{date.year}-'), invoice_type=kind,
            partner=partner, branch_id=branch_id, warehouse=warehouse, date=date, payment_type=payment_type,
            parent_invoice=parent, notes=notes, source='OFFICE', status='POSTED', subtotal=net, tax_amount=vat,
            total_amount=total, closed_on_parent=self.closed(parent, partner, credit),
            due_date=compute_due_date(date, partner.payment_terms_days, partner.payment_terms_basis)
            if sale and credit > 0 else None, **legs)
        original = parent.lines.order_by('id').first() if parent is not None else None
        rate, left = money(vat * 100 / net), vat
        for n, (product, qty, price, sub) in enumerate(lines, 1):
            tax = left if n == len(lines) else money(vat * sub / net)
            left -= tax
            line = self.Line.objects.create(invoice=inv, product=product, quantity=qty, unit_price=price,
                                            conversion_factor=1, subtotal=sub, tax_amount=tax, total_amount=sub + tax,
                                            original_line=original)
            if tax:
                self.LineTax.objects.create(
                    line=line, tax_type=self.vat, kind='ADD', rate=rate, base=sub, amount=tax,
                    account_code=self.vat.sales_account_code, eta_type=self.vat.eta_type or '',
                    eta_subtype=self.vat.eta_subtype or '')
        return inv

    def closed(self, parent, partner, credit):
        """What a refund closes on its contract's invoice: up to what is left on it after the refunds and the
        settlements it already has."""
        if parent is None or parent.partner_id != partner.pk or parent.status != 'POSTED':
            return ZERO
        Allocation = self.apps.get_model('accounting', 'DocumentAllocation')
        owed = (parent.total_amount if parent.payment_type == 'CREDIT' else
                parent.paid_credit if parent.payment_type == 'SPLIT' else ZERO)
        owed -= (self.Invoice.objects.filter(parent_invoice=parent, status='POSTED')
                 .aggregate(s=Sum('closed_on_parent'))['s'] or ZERO)
        owed -= Allocation.objects.filter(invoice=parent).aggregate(s=Sum('amount'))['s'] or ZERO
        return max(min(credit, owed), ZERO)


def _ticket(w, Ticket, t):
    lines = [(w.product('LABOR'), 1, t.labor_cost)] if t.labor_cost > 0 else []
    parts = list(t.parts.select_related('product', 'warehouse').order_by('id'))
    lines += [(p.product, p.quantity, p.selling_price) for p in parts]
    paid, rest = money(t.paid_amount or ZERO), money(t.remaining_amount or ZERO)
    legs = None
    if t.payment_method == 'CREDIT':
        payment = 'CREDIT'
    elif t.payment_method == 'SPLIT' and rest > 0:
        payment = 'SPLIT' if paid > 0 else 'CREDIT'
        leg = ('paid_cash' if t.treasury_id else 'paid_bank' if t.bank_account_id
               else 'paid_ewallet' if t.ewallet_id else 'paid_cash')
        legs = {leg: paid, 'paid_credit': rest} if payment == 'SPLIT' else None
    else:
        payment = 'CASH'
    inv = w.write(kind='SERVICE', partner=t.customer, branch_id=t.branch_id,
                  warehouse=parts[0].warehouse if parts else w.warehouse(t.branch_id), date=_day(t), lines=lines,
                  vat=t.vat_amount, notes=f'تذكرة صيانة #{t.pk}', payment_type=payment, legs=legs)
    if inv is not None:
        Ticket.objects.filter(pk=t.pk).update(service_invoice=inv)


def _day(t):
    return timezone.localtime(t.delivered_at).date() if t.delivered_at else t.journal_entry.date


def _gross(entry):
    """What an entry of a refund / a penalty moved on the customer: all its debits (the net and its VAT)."""
    return entry.items.aggregate(s=Sum('debit'))['s'] or ZERO


def _rental(w, Rental, r, first_branch):
    branch_id = r.treasury.branch_id if r.treasury_id else first_branch
    place = {'partner': r.customer, 'branch_id': branch_id, 'warehouse': w.warehouse(branch_id)}
    found = {}
    contract = r.service_invoice
    if contract is None:
        contract = found['service_invoice'] = w.write(
            kind='SERVICE', date=r.start_date, lines=[(w.product('RENT'), r.days_rented, r.daily_rate)],
            vat=r.vat_amount, notes=f'عقد إيجار #{r.pk} — {r.equipment.name}',
            payment_type='CASH' if r.payment_method == 'CASH' else 'CREDIT', **place)
    paid = 'CASH' if r.settlement_journal_entry_id else 'CREDIT'
    if contract is not None and r.refund_journal_entry_id and not r.refund_invoice_id and r.refund_amount > 0:
        e = r.refund_journal_entry
        found['refund_invoice'] = w.write(
            kind='RETURN_SERVICE', date=e.date, lines=[(w.product('RENT'), 1, r.refund_amount)],
            vat=_gross(e) - r.refund_amount, notes=f'مرتجع عقد إيجار #{r.pk}', payment_type=paid, parent=contract,
            **place)
    if r.penalty_journal_entry_id and not r.penalty_invoice_id and r.penalty_amount > 0:
        e = r.penalty_journal_entry
        found['penalty_invoice'] = w.write(
            kind='SERVICE', date=e.date, lines=[(w.product('PENALTY'), 1, r.penalty_amount)],
            vat=_gross(e) - r.penalty_amount, notes=f'غرامة عقد إيجار #{r.pk}', payment_type=paid, **place)
    found = {k: v for k, v in found.items() if v is not None}
    if found:
        Rental.objects.filter(pk=r.pk).update(**found)


def fill(apps, schema_editor):
    Ticket = apps.get_model('maintenance', 'MaintenanceTicket')
    Rental = apps.get_model('rentals', 'Rental')
    w = Writer(apps)
    first = apps.get_model('core', 'Branch').objects.order_by('id').values_list('pk', flat=True).first()
    # only what is on the ledger: a delivery / a contract with its entry
    jobs = [(_day(t), t.pk, lambda t=t: _ticket(w, Ticket, t)) for t in
            Ticket.objects.filter(status='DELIVERED', service_invoice__isnull=True, journal_entry__isnull=False)
            .select_related('customer', 'journal_entry')]
    jobs += [(r.start_date, r.pk, lambda r=r: _rental(w, Rental, r, first)) for r in
             Rental.objects.filter(accrual_journal_entry__isnull=False)
             .select_related('customer', 'treasury', 'equipment', 'service_invoice', 'refund_journal_entry',
                             'penalty_journal_entry')]
    for _d, _pk, job in sorted(jobs, key=lambda j: j[:2]):           # numbered in the order of their dates
        job()


class Migration(migrations.Migration):

    dependencies = [
        ('invoicing', '0068_settle_service_invoices'),
        ('accounting', '0065_bankaccount_branch'),
        ('inventory', '0039_stockadjustmentline_reason_code_stockmovement_reason'),
        ('core', '0053_remove_systemsetting_credit_overdue_block_days'),
    ]

    operations = [migrations.RunPython(fill, migrations.RunPython.noop)]
