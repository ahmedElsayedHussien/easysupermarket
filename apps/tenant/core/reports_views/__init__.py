"""التقارير (core.reports_views): a package; every name the old module had is re-exported here, so urls.py and
every old import keep working."""
from ._common import (
    EXPORT_MAX_ROWS,
    _date_param,
    BranchRestrictedDenyMixin,
    CsvExportMixin,
)
from .sales import (
    ProductSalesReportView,
    PeriodSalesReportView,
    DetailedSalesReportView,
    CustomerBalancesReportView,
    ItemProfitabilityReportView,
    UserSalesReportView,
    CustomerDebtsReportView,
    SalesReturnsReportView,
)
from .purchases import (
    ProductPurchasesReportView,
    DetailedPurchasesReportView,
    PeriodPurchasesReportView,
    PurchasePriceVariationReportView,
    SupplierBalancesReportView,
    PartnersReportView,
    SupplierDebtsReportView,
    UserPurchasesReportView,
    PurchaseReturnsReportView,
)
from .inventory import (
    LowStockReportView,
    OverstockReportView,
    ProductExpiryReportView,
    InventoryValuationReportView,
    WarehouseStockReportView,
    ItemMovementReportView,
    SlowMovingReportView,
)
from .income import (
    _get_operating_expense_account_ids,
    SalesAnalysisReportView,
    ExpenseReportView,
)
from .statements import (
    IncomeStatementReportView,
    BalanceSheetReportView,
    TrialBalanceReportView,
)
from .treasury import (
    _scope_treasuries,
    TreasuryStatementReportView,
    LiquidityPositionReportView,
    CashVouchersReportView,
    InternalTransfersReportView,
    CashFlowReportView,
)
from .shifts import (
    get_pos_session_details,
    ShiftReportView,
    ShiftDetailView,
    shift_detail_api,
)
from .shift_export import (
    export_shift_detail_excel,
)
from .ledger import (
    _ledger_quick_ranges,
    GeneralLedgerReportView,
)
from .taxes import (
    TaxReportView,
    EInvoicingReportView,
)
from .assets_loans import (
    FixedAssetReportView,
    LoanReportView,
)

__all__ = [
    'EXPORT_MAX_ROWS',
    '_date_param',
    'BranchRestrictedDenyMixin',
    'CsvExportMixin',
    'ProductSalesReportView',
    'PeriodSalesReportView',
    'DetailedSalesReportView',
    'CustomerBalancesReportView',
    'ItemProfitabilityReportView',
    'UserSalesReportView',
    'CustomerDebtsReportView',
    'SalesReturnsReportView',
    'ProductPurchasesReportView',
    'DetailedPurchasesReportView',
    'PeriodPurchasesReportView',
    'PurchasePriceVariationReportView',
    'SupplierBalancesReportView',
    'PartnersReportView',
    'SupplierDebtsReportView',
    'UserPurchasesReportView',
    'PurchaseReturnsReportView',
    'LowStockReportView',
    'OverstockReportView',
    'ProductExpiryReportView',
    'InventoryValuationReportView',
    'WarehouseStockReportView',
    'ItemMovementReportView',
    'SlowMovingReportView',
    '_get_operating_expense_account_ids',
    'IncomeStatementReportView',
    'BalanceSheetReportView',
    'SalesAnalysisReportView',
    'ExpenseReportView',
    '_scope_treasuries',
    'TreasuryStatementReportView',
    'LiquidityPositionReportView',
    'CashVouchersReportView',
    'InternalTransfersReportView',
    'CashFlowReportView',
    'get_pos_session_details',
    'ShiftReportView',
    'ShiftDetailView',
    'shift_detail_api',
    'export_shift_detail_excel',
    'TrialBalanceReportView',
    '_ledger_quick_ranges',
    'GeneralLedgerReportView',
    'TaxReportView',
    'EInvoicingReportView',
    'FixedAssetReportView',
    'LoanReportView',
]
