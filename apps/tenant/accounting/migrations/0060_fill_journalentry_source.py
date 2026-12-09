"""Fills JournalEntry.source_type / branch of the entries posted before the fields existed — the same rules as
accounting.entry_source.resolve_source (an entry posted from now on gets them in post()), written here as grouped
UPDATEs on the historical models (the rules are frozen in this file: the advanced reports' former per-line lookup,
used this once). The trigger guards the posted LINES only: the entry header takes the update."""
from django.db import migrations
from django.db.models import CharField, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce, Concat

# (app, model, type — a key or ('field', 'PREFIX_'), branch paths on the document)
DOCUMENTS = [
    ('invoicing', 'invoice', ('invoice_type', 'INV_'), ['branch_id']),
    ('accounting', 'voucher', ('voucher_type', 'VCH_'), ['branch_id', 'treasury__branch_id', 'pos_session__branch_id']),
    ('accounting', 'cheque', 'CHEQUE', ['treasury__branch_id']),
    ('invoicing', 'repcashhandover', 'HANDOVER', ['treasury__branch_id', 'rep__employee__branch_id']),
    ('accounting', 'internaltransfer', 'TRANSFER', ['from_treasury__branch_id', 'to_treasury__branch_id']),
    ('accounting', 'expense', 'EXPENSE', ['branch_id']),
    ('hr', 'payroll', 'PAYROLL', ['employee__branch_id']),
    ('hr', 'payrollpayment', 'PAYROLL', ['treasury__branch_id']),
    ('hr', 'endofservice', 'PAYROLL', ['employee__branch_id']),
    ('hr', 'employeeloan', 'EMPLOYEE_LOAN', ['employee__branch_id']),
    ('inventory', 'stockadjustment', 'STOCK_ADJ', ['warehouse__branch_id']),
    ('inventory', 'product', 'OPENING', []),
    ('partners', 'partner', 'OPENING', []),
    ('accounting', 'treasury', 'OPENING', ['branch_id']),
    ('accounting', 'bankaccount', 'OPENING', []),
    ('accounting', 'ewallet', 'OPENING', []),
    ('accounting', 'fixedasset', 'ASSET', ['branch_id']),
    ('accounting', 'assetdepreciationlog', 'ASSET', ['asset__branch_id']),
    ('accounting', 'loan', 'LOAN', ['branch_id']),
    ('accounting', 'loaninstallment', 'LOAN', ['loan__branch_id']),
    ('accounting', 'custody', 'CUSTODY', ['treasury__branch_id', 'employee__branch_id']),
    ('accounting', 'taxsettlement', 'TAX', ['treasury__branch_id']),
    ('accounting', 'intermediarysettlement', 'INTERMEDIARY', []),
    ('accounting', 'eservicetransaction', 'ESERVICE', ['treasury__branch_id', 'pos_session__branch_id']),
    ('invoicing', 'possession', 'SHIFT', ['branch_id']),
    ('invoicing', 'closedshiftpaymentcorrection', 'SHIFT', ['session__branch_id']),
    ('maintenance', 'maintenanceticket', 'MAINTENANCE', ['branch_id']),
    ('maintenance', 'ticketpart', 'MAINTENANCE', ['ticket__branch_id']),
    ('rentals', 'rental', 'RENTAL', ['treasury__branch_id', 'pos_session__branch_id']),
    ('rentals', 'equipment', 'RENTAL', []),
]
# documents pointing at their entry: (app, model, the entry field, type as in DOCUMENTS, branch paths)
POINTERS = [
    ('accounting', 'voucher', 'journal_entry', ('voucher_type', 'VCH_'),
     ['branch_id', 'treasury__branch_id', 'pos_session__branch_id']),
    *[('accounting', 'cheque', f, 'CHEQUE', ['treasury__branch_id'])
      for f in ('entry_receive_issue', 'entry_deposit', 'entry_clearance', 'entry_bounce', 'entry_endorse',
                'entry_represent')],
    ('invoicing', 'repcashhandover', 'journal_entry', 'HANDOVER', ['treasury__branch_id', 'rep__employee__branch_id']),
    ('accounting', 'expense', 'journal_entry', 'EXPENSE', ['branch_id']),
    ('accounting', 'internaltransfer', 'journal_entry', 'TRANSFER', ['from_treasury__branch_id']),
    ('accounting', 'internaltransfer', 'send_entry', 'TRANSFER', ['from_treasury__branch_id']),
    ('accounting', 'eservicetransaction', 'journal_entry', 'ESERVICE', ['treasury__branch_id']),
    ('accounting', 'fixedasset', 'purchase_entry', 'ASSET', ['branch_id']),
    ('accounting', 'fixedasset', 'disposal_entry', 'ASSET', ['branch_id']),
    ('accounting', 'assetdepreciationlog', 'entry', 'ASSET', ['asset__branch_id']),
    ('accounting', 'loan', 'disbursement_entry', 'LOAN', ['branch_id']),
    ('accounting', 'loaninstallment', 'payment_entry', 'LOAN', ['loan__branch_id']),
    ('accounting', 'custody', 'payout_entry', 'CUSTODY', ['treasury__branch_id', 'employee__branch_id']),
    ('accounting', 'custody', 'settlement_entry', 'CUSTODY', ['treasury__branch_id', 'employee__branch_id']),
    ('accounting', 'taxsettlement', 'journal_entry', 'TAX', ['treasury__branch_id']),
    ('accounting', 'intermediarysettlement', 'journal_entry', 'INTERMEDIARY', []),
    ('accounting', 'fiscalyearclose', 'closing_entry', 'CLOSING', []),
    ('hr', 'payroll', 'journal_entry', 'PAYROLL', ['employee__branch_id']),
    ('hr', 'employeeloan', 'journal_entry', 'EMPLOYEE_LOAN', ['employee__branch_id']),
    ('hr', 'payrollpayment', 'journal_entry', 'PAYROLL', ['treasury__branch_id']),
    ('hr', 'endofservice', 'journal_entry', 'PAYROLL', ['employee__branch_id']),
    ('invoicing', 'possession', 'variance_entry', 'SHIFT', ['branch_id']),
    ('invoicing', 'invoice', 'journal_entry', ('invoice_type', 'INV_'), ['branch_id']),
    ('invoicing', 'closedshiftpaymentcorrection', 'journal_entry', 'SHIFT', ['session__branch_id']),
    ('maintenance', 'maintenanceticket', 'journal_entry', 'MAINTENANCE', ['branch_id']),
    ('maintenance', 'ticketpart', 'wip_entry', 'MAINTENANCE', ['ticket__branch_id']),
    ('rentals', 'equipment', 'opening_journal_entry', 'RENTAL', []),
    *[('rentals', 'rental', f, 'RENTAL', ['treasury__branch_id', 'pos_session__branch_id'])
      for f in ('accrual_journal_entry', 'payment_journal_entry', 'penalty_journal_entry', 'refund_journal_entry',
                'settlement_journal_entry')],
]


def _model(apps, app, model):
    try:
        return apps.get_model(app, model)
    except LookupError:
        return None


def _type_expr(docs, kind):
    if isinstance(kind, str):
        return Value(kind)
    field, prefix = kind
    return Concat(Value(prefix), Subquery(docs.values(field)[:1]), output_field=CharField())


def _branch_expr(docs, paths):
    subs = [Subquery(docs.values(p)[:1]) for p in paths]
    if not subs:
        return Value(None)
    return subs[0] if len(subs) == 1 else Coalesce(*subs)


def fill(apps, schema_editor):
    JE = apps.get_model('accounting', 'JournalEntry')
    CT = apps.get_model('contenttypes', 'ContentType')
    todo = JE.objects.filter(status='POSTED', source_type='')

    # 1. the generic link (content_type / object_id)
    for app, name, kind, paths in DOCUMENTS:
        Model = _model(apps, app, name)
        ct = CT.objects.filter(app_label=app, model=name).values_list('pk', flat=True).first()
        if Model is None or ct is None:
            continue
        docs = Model.objects.filter(pk=OuterRef('object_id'))
        todo.filter(content_type_id=ct).update(source_type=_type_expr(docs, kind),
                                               branch_id=_branch_expr(docs, paths))

    # 2. a document pointing at the entry
    for app, name, fk, kind, paths in POINTERS:
        Model = _model(apps, app, name)
        if Model is None:
            continue
        docs = Model.objects.filter(**{f'{fk}_id': OuterRef('pk')})
        todo.filter(pk__in=Model.objects.exclude(**{f'{fk}_id': None}).values(f'{fk}_id')) \
            .update(source_type=_type_expr(docs, kind), branch_id=_branch_expr(docs, paths))

    # 3. by reference: a transfer, an opening balance, a manual entry (its maker's branch when held to one)
    IT = apps.get_model('accounting', 'InternalTransfer')
    todo.filter(reference__startswith='TRF-').update(
        source_type=Value('TRANSFER'),
        branch_id=Subquery(IT.objects.filter(transfer_number=OuterRef('reference'))
                           .values('from_treasury__branch_id')[:1]))
    todo.filter(reference__startswith='OPN').update(source_type=Value('OPENING'))
    todo.filter(reference__startswith='OPENING').update(source_type=Value('OPENING'))
    Employee = apps.get_model('core', 'Employee')
    todo.filter(reference__startswith='JE-MANUAL').update(
        source_type=Value('MANUAL'),
        branch_id=Subquery(Employee.objects.filter(user_id=OuterRef('created_by_id')).exclude(role='ADMIN')
                           .values('branch_id')[:1]))

    # 4. said outright now (post_entry kind=…): a cost difference, a closed shift's payment correction, a closing
    posted = JE.objects.filter(status='POSTED')
    posted.filter(reference__startswith='ADJ-DEF-').update(source_type=Value('STOCK_COST'))
    posted.filter(reference__startswith='CSP-').update(source_type=Value('SHIFT'))
    FYC = apps.get_model('accounting', 'FiscalYearClose')
    posted.filter(pk__in=FYC.objects.exclude(closing_entry_id=None).values('closing_entry_id')) \
        .update(source_type=Value('CLOSING'), branch_id=None)

    # 5. a reversal: its original's (twice: a reversal of a reversal)
    for _ in range(2):
        originals = JE.objects.filter(pk=OuterRef('reversal_of_id'))
        posted.exclude(reversal_of_id=None).update(source_type=Subquery(originals.values('source_type')[:1]),
                                                   branch_id=Subquery(originals.values('branch_id')[:1]))

    # 6. an expense paid from a treasury and saved with no branch: the treasury's
    Treasury = apps.get_model('accounting', 'Treasury')
    Expense = apps.get_model('accounting', 'Expense')
    expense_box = Treasury.objects.filter(
        account_id=Subquery(Expense.objects.filter(journal_entry_id=OuterRef(OuterRef('pk')))
                            .values('payment_account_id')[:1]))
    posted.filter(source_type='EXPENSE', branch_id=None).update(branch_id=Subquery(expense_box.values('branch_id')[:1]))

    posted.filter(source_type='').update(source_type=Value('OTHER'))


class Migration(migrations.Migration):

    dependencies = [
        ('accounting', '0059_journalentry_source'),
        ('contenttypes', '0002_remove_content_type_name'),
        ('core', '0046_alter_systemsetting_options'),
        ('hr', '0017_tax_overpaid_carry'),
        ('inventory', '0037_product_expense_account'),
        ('invoicing', '0061_tax_engine_phase5'),
        ('maintenance', '0009_drop_vat_rate'),
        ('partners', '0016_tax_engine_phase5'),
        ('rentals', '0012_drop_vat_rate'),
    ]

    operations = [migrations.RunPython(fill, migrations.RunPython.noop)]
