"""core.reports_views is a package split by topic. These keep the split honest: every import in it — the ones inside
the report functions too — resolves to a module that exists (a relative import left pointing at core would only
break when that report is opened), every old name is still re-exported, and every report URL opens without a 500."""
import ast
import glob
import importlib
import importlib.util
import os

from django.test import TestCase
from django.urls import URLPattern, URLResolver, get_resolver, reverse

from apps.tenant.core.tests.factories import build_world, login

PACKAGE = 'apps.tenant.core.reports_views'
PACKAGE_DIR = os.path.dirname(importlib.import_module(PACKAGE).__file__)

# every name of the old single module core/reports_views.py (re-exported by the package for urls.py and old imports)
OLD_NAMES = [
    'EXPORT_MAX_ROWS', '_date_param', '_scope_treasuries', 'BranchRestrictedDenyMixin', 'CsvExportMixin',
    'ProductSalesReportView', 'PeriodSalesReportView', 'DetailedSalesReportView', 'CustomerBalancesReportView',
    'ItemProfitabilityReportView', 'UserSalesReportView', 'CustomerDebtsReportView', 'SalesReturnsReportView',
    'ProductPurchasesReportView', 'DetailedPurchasesReportView', 'PeriodPurchasesReportView',
    'PurchasePriceVariationReportView', 'SupplierBalancesReportView', 'PartnersReportView', 'SupplierDebtsReportView',
    'UserPurchasesReportView', 'PurchaseReturnsReportView', 'LowStockReportView', 'OverstockReportView',
    'ProductExpiryReportView', 'InventoryValuationReportView', 'WarehouseStockReportView', 'ItemMovementReportView',
    'SlowMovingReportView', '_get_operating_expense_account_ids', 'IncomeStatementReportView',
    'SalesAnalysisReportView', 'BalanceSheetReportView', 'ExpenseReportView', 'TreasuryStatementReportView', 'LiquidityPositionReportView',
    'CashVouchersReportView', 'InternalTransfersReportView', 'get_pos_session_details', 'ShiftReportView',
    'ShiftDetailView', 'shift_detail_api', 'TrialBalanceReportView', '_ledger_quick_ranges', 'GeneralLedgerReportView',
    'TaxReportView', 'EInvoicingReportView', 'export_shift_detail_excel', 'FixedAssetReportView', 'LoanReportView',
    'CashFlowReportView',
]


def _imports(path):
    """(module, names) of every import statement in ``path``, nested ones included, relative ones resolved."""
    package = PACKAGE
    for node in ast.walk(ast.parse(open(path, encoding='utf-8').read())):
        if isinstance(node, ast.Import):
            for a in node.names:
                yield node.lineno, a.name, []
        elif isinstance(node, ast.ImportFrom):
            name = ('.' * node.level + (node.module or '')) if node.level else node.module
            resolved = importlib.util.resolve_name(name, package) if node.level else name
            yield node.lineno, resolved, [a.name for a in node.names]


class ReportsPackageImportsTests(TestCase):

    def test_every_import_in_the_package_resolves_even_inside_functions(self):
        problems = []
        for path in sorted(glob.glob(os.path.join(PACKAGE_DIR, '*.py'))):
            for lineno, module, names in _imports(path):
                where = f'{os.path.basename(path)}:{lineno}'
                if importlib.util.find_spec(module) is None:
                    problems.append(f'{where}: no module {module}')
                    continue
                mod = importlib.import_module(module)
                for n in names:
                    if n != '*' and not hasattr(mod, n) and importlib.util.find_spec(f'{module}.{n}') is None:
                        problems.append(f'{where}: {module} has no {n}')
        self.assertEqual(problems, [])

    def test_every_old_name_is_still_re_exported(self):
        package = importlib.import_module(PACKAGE)
        self.assertEqual([n for n in OLD_NAMES if not hasattr(package, n)], [])
        self.assertEqual(sorted(package.__all__), sorted(OLD_NAMES))


REDIRECTS = {'core:report_customer_balances', 'core:report_supplier_balances'}


class ReportsOpenTests(TestCase):
    """Every report URL (a view of core.reports_views) opens for the admin without an error — empty data is fine."""

    @classmethod
    def setUpTestData(cls):
        from apps.tenant.invoicing.models import POSSession
        cls.w = build_world()
        cls.session = POSSession.objects.create(branch=cls.w.branch, treasury=cls.w.treasury, user=cls.w.admin)

    def report_urls(self):
        out = []

        def walk(patterns, ns=''):
            for p in patterns:
                if isinstance(p, URLResolver):
                    walk(p.url_patterns, (f'{ns}:' if ns else '') + p.namespace if p.namespace else ns)
                elif isinstance(p, URLPattern) and p.name:
                    view = getattr(p.callback, 'view_class', None) or p.callback
                    while hasattr(view, '__wrapped__'):
                        view = view.__wrapped__
                    if view.__module__.startswith(PACKAGE):
                        out.append(((f'{ns}:' if ns else '') + p.name, list(p.pattern.converters)))
        walk(get_resolver().url_patterns)
        return out

    def test_every_report_opens_without_an_error(self):
        login(self.client, self.w.admin)
        urls = self.report_urls()
        self.assertGreaterEqual(len(urls), 42)
        failures = []
        for name, args in urls:
            url = reverse(name, kwargs={a: self.session.pk for a in args})
            status = self.client.get(url).status_code
            # a redirect would not run the report's code — only these two are redirects by design (to «الشركاء»)
            expected = 302 if name in REDIRECTS else 200
            if status != expected:
                failures.append(f'{name}: {status}')
        self.assertEqual(failures, [])
