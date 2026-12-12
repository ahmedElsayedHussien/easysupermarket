from django.urls import path
from django.views.generic import RedirectView
from . import intermediary_views
from . import stock_value_alert_views
from . import views
from . import liquidity_views
from . import accounting_dashboard_views
from . import eservice_dashboard_views

from . import custody_views
from . import bank_rec_views
from . import allocation_views

app_name = 'accounting'
urlpatterns = [
    # Journal Entries
    path('journals/', views.JournalEntryListView.as_view(), name='journal_list'),
    path('journals/create/', views.ManualJournalEntryCreateView.as_view(), name='journal_create'),
    path('journals/<int:pk>/', views.JournalEntryDetailView.as_view(), name='journal_detail'),
    path('journals/<int:pk>/reverse/', views.journal_reverse, name='journal_reverse'),
    path('journals/<int:pk>/delete-draft/', views.journal_delete_draft, name='journal_delete_draft'),
    
    # Reports & Chart of Accounts
    path('chart-of-accounts/', views.chart_of_accounts, name='chart_of_accounts'),
    path('accounts/create/', views.AccountCreateView.as_view(), name='account_create'),
    path('accounts/<int:pk>/update/', views.AccountUpdateView.as_view(), name='account_update'),
    path('setup-default-accounts/', views.setup_default_accounts, name='setup_default_accounts'),
    # one screen per statement: the reports' (accounting.statements), the date filter kept
    path('trial-balance/', RedirectView.as_view(pattern_name='core:report_trial_balance', query_string=True),
         name='trial_balance'),
    path('income-statement/', RedirectView.as_view(pattern_name='core:report_income_statement', query_string=True),
         name='income_statement'),
    path('balance-sheet/', RedirectView.as_view(pattern_name='core:report_balance_sheet', query_string=True),
         name='balance_sheet'),
    

    # Payment Methods
    path('payment-methods/', views.PaymentMethodListView.as_view(), name='payment_method_list'),
    path('payment-methods/create/', views.PaymentMethodCreateView.as_view(), name='payment_method_create'),
    path('payment-methods/<int:pk>/update/', views.PaymentMethodUpdateView.as_view(), name='payment_method_update'),
    
    # Treasuries
    path('dashboard/', accounting_dashboard_views.accounting_dashboard, name='accounting_dashboard'),
    path('dashboard/reactivated-seen/', accounting_dashboard_views.account_reactivations_seen,
         name='account_reactivations_seen'),
    path('liquidity/', liquidity_views.liquidity_dashboard, name='liquidity_dashboard'),
    path('treasuries/', views.TreasuryListView.as_view(), name='treasury_list'),
    path('treasuries/create/', views.TreasuryCreateView.as_view(), name='treasury_create'),
    path('treasuries/<int:pk>/update/', views.TreasuryUpdateView.as_view(), name='treasury_update'),
    path('money-boxes/<str:kind>/<int:pk>/adjust-opening/', views.money_box_adjust_opening, name='money_box_adjust_opening'),
    path('treasuries/<int:pk>/delete/', views.TreasuryDeleteView.as_view(), name='treasury_delete'),

    # Bank Accounts
    path('bank-accounts/', views.BankAccountListView.as_view(), name='bank_list'),
    path('bank-accounts/create/', views.BankAccountCreateView.as_view(), name='bank_create'),
    path('bank-accounts/<int:pk>/update/', views.BankAccountUpdateView.as_view(), name='bank_update'),
    path('bank-accounts/<int:pk>/delete/', views.BankAccountDeleteView.as_view(), name='bank_delete'),

    # E-Wallets
    path('ewallets/', views.EWalletListView.as_view(), name='ewallet_list'),
    path('ewallets/create/', views.EWalletCreateView.as_view(), name='ewallet_create'),
    path('ewallets/<int:pk>/update/', views.EWalletUpdateView.as_view(), name='ewallet_update'),
    path('ewallets/<int:pk>/delete/', views.EWalletDeleteView.as_view(), name='ewallet_delete'),

    # Expenses
    path('expenses/', views.ExpenseListView.as_view(), name='expense_list'),
    path('expenses/create/', views.ExpenseCreateView.as_view(), name='expense_create'),
    path('expenses/<int:pk>/', views.ExpenseDetailView.as_view(), name='expense_detail'),
    path('expenses/<int:pk>/confirm/', views.ExpenseConfirmView.as_view(), name='expense_confirm'),
    path('expenses/<int:pk>/delete/', views.ExpenseDeleteView.as_view(), name='expense_delete'),
    
    # Receipts (سندات القبض)
    path('receipts/', views.ReceiptListView.as_view(), name='receipt_list'),
    path('receipts/create/', views.VoucherCreateView.as_view(), name='receipt_create'),
    
    # Payments (سندات الصرف)
    path('payments/', views.PaymentListView.as_view(), name='payment_list'),
    path('payments/create/', views.VoucherCreateView.as_view(), name='payment_create'),
    
    # Common Voucher endpoints
    path('vouchers/<int:pk>/', views.VoucherDetailView.as_view(), name='voucher_detail'),
    path('vouchers/<int:pk>/update/', views.VoucherUpdateView.as_view(), name='voucher_update'),
    path('vouchers/<int:pk>/confirm/', views.VoucherConfirmView.as_view(), name='voucher_confirm'),
    path('vouchers/<int:pk>/unlink-shift/', views.VoucherUnlinkShiftView.as_view(), name='voucher_unlink_shift'),
    path('tax-types/', views.tax_types, name='tax_types'),
    path('vouchers/<int:pk>/cancel/', views.VoucherCancelView.as_view(), name='voucher_cancel'),

    # POS Machines (ماكينات الدفع الإلكتروني)
    path('pos-machines/', views.pos_machine_list, name='pos_machine_list'),
    path('pos-machines/create/', views.pos_machine_create, name='pos_machine_create'),
    path('pos-machines/<int:pk>/', views.pos_machine_detail, name='pos_machine_detail'),
    path('pos-machines/<int:pk>/edit/', views.pos_machine_update, name='pos_machine_update'),

    # E-Service Center (مركز خدمات الدفع)
    path('eservice/', views.eservice_center, name='eservice_center'),
    path('eservice/history/', views.eservice_history, name='eservice_history'),
    path('eservice/dashboard/', eservice_dashboard_views.eservice_dashboard, name='eservice_dashboard'),
    path('eservice/<int:pk>/', views.eservice_detail, name='eservice_detail'),
    path('eservice/<int:pk>/post/', views.eservice_post, name='eservice_post'),
    path('eservice/<int:pk>/cancel/', views.eservice_cancel, name='eservice_cancel'),
    path('eservice/commission/', views.eservice_commission, name='eservice_commission'),
    path('eservice/rules/', views.eservice_rule_list, name='eservice_rule_list'),
    path('eservice/rules/create/', views.eservice_rule_create, name='eservice_rule_create'),
    path('eservice/rules/<int:pk>/edit/', views.eservice_rule_update, name='eservice_rule_update'),
    path('eservice/rules/<int:pk>/delete/', views.eservice_rule_delete, name='eservice_rule_delete'),

    # Internal Transfers (تحويل الأموال بين الحسابات)
    path('api/partner-open-invoices/', views.partner_open_invoices, name='partner_open_invoices'),
    # «التسويات»: settle / undo / change a link between a voucher or a return without an invoice and an invoice
    path('settle/pending/', allocation_views.pending_settlements, name='pending_settlements'),
    path('settle/<str:source_type>/<int:source_id>/', allocation_views.settle, name='settle'),
    path('settle/<str:source_type>/<int:source_id>/<int:invoice_id>/undo/', allocation_views.unsettle,
         name='unsettle'),
    path('settle/<str:source_type>/<int:source_id>/<int:invoice_id>/change/', allocation_views.change_settlement,
         name='change_settlement'),
    path('bank-reconciliation/', bank_rec_views.bank_reconciliation_list, name='bank_reconciliation_list'),
    path('bank-reconciliation/<int:pk>/', bank_rec_views.bank_reconciliation_detail, name='bank_reconciliation_detail'),
    path('tax-settlement/', custody_views.tax_settlement_view, name='tax_settlement'),
    path('intermediaries/', intermediary_views.intermediaries, name='intermediaries'),
    path('account-mapping/', intermediary_views.account_mapping_view, name='account_mapping'),
    path('stock-value-alerts/', stock_value_alert_views.stock_value_alerts, name='stock_value_alerts'),
    path('stock-value-alerts/<int:pk>/review/', stock_value_alert_views.stock_value_alert_review,
         name='stock_value_alert_review'),
    path('fiscal-years/', custody_views.fiscal_years_view, name='fiscal_years'),
    path('custody/', custody_views.custody_list, name='custody_list'),
    path('custody/<int:pk>/', custody_views.custody_detail, name='custody_detail'),
    path('transfers/', views.InternalTransferListView.as_view(), name='transfer_list'),
    path('transfers/create/', views.InternalTransferCreateView.as_view(), name='transfer_create'),
    path('transfers/<int:pk>/', views.InternalTransferDetailView.as_view(), name='transfer_detail'),
    path('transfers/<int:pk>/confirm/', views.InternalTransferConfirmView.as_view(), name='transfer_confirm'),
    path('transfers/<int:pk>/cancel/', views.InternalTransferCancelView.as_view(), name='transfer_cancel'),
    path('transfers/<int:pk>/receive/', views.InternalTransferReceiveView.as_view(), name='transfer_receive'),
    path('transfers/<int:pk>/reject/', views.InternalTransferRejectView.as_view(), name='transfer_reject'),

    # Cheques Management (إدارة الشيكات: أوراق القبض وأوراق الدفع)
    path('cheques/', views.ChequeListView.as_view(), name='cheque_list'),
    path('cheques/receivable/create/', views.ReceivableChequeCreateView.as_view(), name='cheque_receivable_create'),
    path('cheques/payable/create/', views.PayableChequeCreateView.as_view(), name='cheque_payable_create'),
    path('cheques/<int:pk>/', views.ChequeDetailView.as_view(), name='cheque_detail'),
    path('cheques/<int:pk>/collect/', views.ChequeCollectActionView.as_view(), name='cheque_collect'),
    path('cheques/<int:pk>/bounce/', views.ChequeBounceActionView.as_view(), name='cheque_bounce'),
    path('cheques/<int:pk>/clear-payable/', views.ChequeClearPayableActionView.as_view(), name='cheque_clear_payable'),
    path('cheques/<int:pk>/cancel-payable/', views.ChequeCancelPayableActionView.as_view(), name='cheque_cancel_payable'),
    path('cheques/<int:pk>/revert/', views.ChequeRevertActionView.as_view(), name='cheque_revert'),
    path('fixed-assets/<int:pk>/revert-depreciation/', views.fixed_asset_revert_depreciation, name='fixed_asset_revert_depreciation'),
    path('fixed-assets/<int:pk>/revert-disposal/', views.fixed_asset_revert_disposal, name='fixed_asset_revert_disposal'),
    path('fixed-assets/register-vs-ledger/', views.fixed_asset_register_vs_ledger, name='fixed_asset_register_vs_ledger'),
    path('loans/<int:pk>/revert-installment/', views.loan_revert_installment, name='loan_revert_installment'),
    path('cheques/<int:pk>/cancel-receivable/', views.ChequeCancelReceivableActionView.as_view(), name='cheque_cancel_receivable'),
    path('cheques/<int:pk>/represent/', views.ChequeRepresentActionView.as_view(), name='cheque_represent'),

    # Cheque Books (دفاتر الشيكات)
    path('cheque-books/', views.ChequeBookListView.as_view(), name='cheque_book_list'),
    path('cheque-books/create/', views.ChequeBookCreateView.as_view(), name='cheque_book_create'),

    # Fixed Assets & Depreciation (الأصول الثابتة والإهلاك)
    path('fixed-assets/', views.FixedAssetListView.as_view(), name='fixed_asset_list'),
    path('fixed-assets/create/', views.FixedAssetCreateView.as_view(), name='fixed_asset_create'),
    path('fixed-assets/<int:pk>/', views.FixedAssetDetailView.as_view(), name='fixed_asset_detail'),
    path('fixed-assets/<int:pk>/update/', views.FixedAssetUpdateView.as_view(), name='fixed_asset_update'),
    path('fixed-assets/<int:pk>/dispose/', views.FixedAssetDisposalView.as_view(), name='fixed_asset_dispose'),
    path('fixed-assets/depreciation/run/', views.FixedAssetDepreciationRunView.as_view(), name='fixed_asset_depreciation_run'),

    # Loans & Financing (القروض والتسهيلات وسداد الأقساط)
    path('loans/', views.LoanListView.as_view(), name='loan_list'),
    path('loans/create/', views.LoanCreateView.as_view(), name='loan_create'),
    path('loans/<int:pk>/', views.LoanDetailView.as_view(), name='loan_detail'),
    path('loans/installments/<int:pk>/pay/', views.LoanInstallmentPayView.as_view(), name='loan_installment_pay'),
]


