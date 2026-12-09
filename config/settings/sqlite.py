"""SQLite (one local company, no django-tenants) — shared by the development and production settings.

    if DB_ENGINE is SQLite:  globals().update(sqlite_settings(BASE_DIR, INSTALLED_APPS, MIDDLEWARE))
"""
import django
from django.db.backends.signals import connection_created

PG_NAMES = ('postgresql', 'postgres', 'pgsql', 'pg')


def is_postgres(db_engine):
    return db_engine.strip().lower() in PG_NAMES


def sqlite_settings(base_dir, installed_apps, middleware):
    options = {'timeout': 30}
    # select_for_update() is a silent no-op on SQLite, so row locks used by the stock / sequence / journal code do not
    # protect against lost updates. From Django 5.1, transaction_mode='IMMEDIATE' makes every atomic() block take
    # SQLite's write lock at BEGIN, serialising writers (readers are unaffected in WAL mode). The 30s timeout /
    # busy_timeout make writers wait instead of failing with "database is locked".
    if django.VERSION >= (5, 1):
        options['transaction_mode'] = 'IMMEDIATE'
    connection_created.connect(_tune_sqlite, dispatch_uid='masar_tune_sqlite')
    return {
        'DATABASES': {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': base_dir / 'db.sqlite3',
                                  'OPTIONS': options}},
        # no schemas on SQLite: drop django_tenants and its middleware / router
        'INSTALLED_APPS': [app for app in installed_apps if app != 'django_tenants'],
        'MIDDLEWARE': [m for m in middleware if 'django_tenants' not in m],
        'DATABASE_ROUTERS': [],
        'ROOT_URLCONF': 'config.urls',
    }


_tuned = False


def _tune_sqlite(sender, connection, **kwargs):
    """WAL mode + 30s busy timeout + a few lookup indexes, once per process."""
    global _tuned
    if connection.vendor != 'sqlite' or _tuned:
        return
    _tuned = True
    with connection.cursor() as cursor:
        cursor.execute('PRAGMA journal_mode=WAL;')
        cursor.execute('PRAGMA synchronous=NORMAL;')
        cursor.execute('PRAGMA busy_timeout=30000;')
        try:
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_prod_name_fast ON inventory_product(name);')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_prod_active_fast ON inventory_product(is_active);')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_batch_fast '
                           'ON inventory_inventorybatch(quantity_remaining, created_at);')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_batch_prod_qty_fast '
                           'ON inventory_inventorybatch(product_id, quantity_remaining);')
        except Exception:  # the tables don't exist yet (before the first migrate)
            pass
