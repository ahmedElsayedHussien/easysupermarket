#!/usr/bin/env bash
# The guard suite: run before EVERY push, with the tests of the section being changed.
#   bash scripts/guard_tests.sh [more test labels …]
# e.g. bash scripts/guard_tests.sh apps.tenant.accounting apps.tenant.core.tests.test_reports_units
# PostgreSQL only, --keepdb. Exits non-zero when any test fails, so `bash scripts/guard_tests.sh … && git push`.
set -euo pipefail
cd "$(dirname "$0")/.."

GUARDS=(
  apps.tenant.core.tests.test_tax_engine_guards            # taxes computed / written only by the tax engine
  apps.tenant.accounting.tests.test_tax_engine             # the engine itself
  apps.tenant.accounting.tests.test_ledger_rules           # posting through post() only, posted entries fixed
  apps.tenant.accounting.tests.test_financial_statements   # income statement = year summary, balance sheet balances
  apps.tenant.inventory.tests.test_inventory_ledger_check  # batches = ledger 1140 (assertInventoryMatchesLedger)
  apps.tenant.invoicing.tests.test_invoice_integrity       # a posted invoice is fixed, the unit factor is kept
  apps.tenant.inventory.tests.test_stock_value_ledger      # movements = the subsidiary ledger of 1140 on any date; every type classified
  apps.tenant.inventory.tests.test_damaged_goods           # 1140 = the sound warehouses, 1141 = the damaged ones; no written '1140' outside inventory_account_for
  apps.tenant.core.tests.test_demo_data                    # a whole company through the real services: the 5 checks pass
  apps.tenant.accounting.tests.test_settlement_guards      # settlements only via allocation_services; open − on account + other = balance
  apps.tenant.core.tests.test_modules                      # every url belongs to a module; a switched-off one is refused everywhere, its data and the books untouched
  apps.tenant.core.tests.test_tenant_isolation             # one company never reaches another's users, sessions, rows, files, backups
  apps.tenant.core.tests.test_branch_guards                # a branch user never reaches another branch's document, every URL with an id
  apps.tenant.accounting.tests.test_cheque_branches        # cheques by branch on every screen; the liquidity dashboard
  apps.tenant.core.tests.test_company_level_records        # a bank / wallet / asset / loan of no branch: a branch user sees it, the admin acts on it
  apps.tenant.accounting.tests.test_money_access           # whose treasury / bank; out of the company's bank = the admin, in post() itself
)

python manage.py test "${GUARDS[@]}" "$@" --settings=config.settings.test_pg --keepdb --noinput
