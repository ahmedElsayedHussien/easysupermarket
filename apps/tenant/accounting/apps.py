from django.apps import AppConfig
from django.db.models.signals import post_migrate


def auto_populate_chart_of_accounts(sender, **kwargs):
    """
    Automatically ensures the standard Chart of Accounts exists
    whenever migrations are applied, so no new installation or machine
    is ever left with an empty chart of accounts.
    """
    import logging
    from django.db import connection
    log = logging.getLogger(__name__)
    if getattr(connection, 'schema_name', None) == 'public':
        return                      # the chart of accounts lives in each tenant schema, never in public
    schema = getattr(connection, 'schema_name', '?')
    try:
        from apps.tenant.core.management.commands.setup_chart_of_accounts import setup_chart_of_accounts_data
        setup_chart_of_accounts_data()
    except Exception:
        log.exception('setup_chart_of_accounts failed after migrate (schema %s) — the chart may be incomplete; '
                      'run: python manage.py setup_chart_of_accounts', schema)
    # the financial statements' lines of the main accounts: a step of its own, so nothing before it can stop it
    try:
        from apps.tenant.accounting.statement_lines import apply_defaults
        apply_defaults()
    except Exception:
        log.exception('apply_statement_lines failed after migrate (schema %s) — run: '
                      'python manage.py apply_statement_lines --schema %s', schema, schema)
    # the damaged goods from before «بضاعة تالفة تحت التصرف» (1141): moved to it once (a step of its own)
    try:
        from apps.tenant.inventory.inventory_account import reclassify_damaged_stock
        reclassify_damaged_stock()
    except Exception:
        log.exception('reclassify_damaged_stock failed after migrate (schema %s) — run: '
                      'python manage.py reclassify_damaged_stock --schema %s', schema, schema)
    # then every cash box / bank / wallet gets its sub-account (warns, never stops the migrate)
    try:
        import logging
        from apps.tenant.accounting.management.commands.fill_money_accounts import fill_money_accounts
        _, warnings = fill_money_accounts()
        for w in warnings:
            logging.getLogger(__name__).warning(w)
    except Exception:
        import logging
        logging.getLogger(__name__).warning('fill_money_accounts skipped after migrate', exc_info=True)


class AccountingConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.tenant.accounting'
    label = 'accounting'
    verbose_name = 'المحاسبة'

    def ready(self):
        post_migrate.connect(auto_populate_chart_of_accounts, sender=self)
