"""
EasySupermarket - Development Settings
Reads sensitive config from .env file using python-decouple
"""
from .base import *
from config.profile import config

from .sqlite import is_postgres, sqlite_settings

# =============================================================================
# CORE
# =============================================================================

DEBUG = config('DEBUG', default=True, cast=bool)

SECRET_KEY = config(
    'SECRET_KEY',
    default='dev-secret-key-change-in-production-please-do-not-use-in-production'
)

ALLOWED_HOSTS = config(
    'ALLOWED_HOSTS',
    default='localhost,127.0.0.1'
).split(',')

# =============================================================================
# DATABASE CONFIGURATION (Controlled via .env DB_ENGINE: 'sqlite' or 'postgresql')
# =============================================================================

DB_ENGINE = config('DB_ENGINE', default='sqlite').strip().lower()

if is_postgres(DB_ENGINE):
    # PostgreSQL with django-tenants (Multi-Tenant)
    _db_host = config('DB_HOST', default='localhost').strip()
    _is_supabase = 'supabase.' in _db_host.lower()
    _db_sslmode = config('DB_SSLMODE', default=('require' if _is_supabase else '')).strip()
    _db_options = {'connect_timeout': 10}
    if _db_sslmode:
        _db_options['sslmode'] = _db_sslmode

    DATABASES = {
        'default': {
            'ENGINE': 'django_tenants.postgresql_backend',
            'NAME': config('DB_NAME', default='easysupermarket').strip(),
            'USER': config('DB_USER', default='postgres').strip(),
            'PASSWORD': config('DB_PASSWORD').strip(),
            'HOST': _db_host,
            'PORT': config('DB_PORT', default='5432').strip(),
            'CONN_MAX_AGE': config('DB_CONN_MAX_AGE', default=0, cast=int),
            'CONN_HEALTH_CHECKS': True,
            'OPTIONS': _db_options,
        }
    }
else:
    # SQLite3 (Standalone / Single Instance) — see config/settings/sqlite.py
    globals().update(sqlite_settings(BASE_DIR, INSTALLED_APPS, MIDDLEWARE))

# =============================================================================
# CACHING (simple local-memory for dev)
# =============================================================================

CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'easysupermarket-dev',
    }
}

# =============================================================================
# EMAIL (console output in dev)
# =============================================================================

EMAIL_BACKEND = 'django.core.mail.backends.console.EmailBackend'

# =============================================================================
# DEBUG TOOLBAR (optional, uncomment if installed)
# =============================================================================
# if DEBUG:
#     INSTALLED_APPS += ['debug_toolbar']
#     MIDDLEWARE.insert(1, 'debug_toolbar.middleware.DebugToolbarMiddleware')
#     INTERNAL_IPS = ['127.0.0.1']

# =============================================================================
# CORS - Allow all origins in development
# =============================================================================

CORS_ALLOW_ALL_ORIGINS = True

# =============================================================================
# SECURITY - Relaxed for local dev
# =============================================================================

SECURE_SSL_REDIRECT = False
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False

# `manage.py reset_demo`: wipes a (demo) company and sets up demo data — off unless .env says ALLOW_DEMO_RESET=True
ALLOW_DEMO_RESET = config('ALLOW_DEMO_RESET', default=False, cast=bool)
