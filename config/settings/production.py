"""
EasySupermarket - Production Django Settings (what runs at the client: SETTINGS_PROFILE=production in .env)

DEBUG is always False. The database follows DB_ENGINE like the development settings (PostgreSQL + django-tenants, or
SQLite for one local company). The HTTPS settings are read from .env: behind HTTPS they stay on (the defaults); on a
local LAN install served over plain HTTP by Waitress, setup_database.bat writes them off (SECURE_SSL_REDIRECT=False,
SESSION_COOKIE_SECURE=False, CSRF_COOKIE_SECURE=False, SECURE_HSTS_SECONDS=0) and the matching deploy-check warnings
are silenced, so `manage.py check --deploy --settings=config.settings.production` passes in both.
"""
import sys

from config.profile import config
from django.core.exceptions import ImproperlyConfigured
from django.core.management.utils import get_random_secret_key

from .base import *  # noqa: F401,F403
from .sqlite import is_postgres, sqlite_settings

DEBUG = False

_IS_MGMT_CHECK = len(sys.argv) >= 2 and sys.argv[1] in ('check', 'test', 'collectstatic')

_raw_secret = config('SECRET_KEY', default='').strip()
if not _raw_secret:
    if _IS_MGMT_CHECK:
        _raw_secret = get_random_secret_key()
    else:
        raise ImproperlyConfigured('SECRET_KEY must be set in the environment for production.')
if _raw_secret == 'change-me':  # the placeholder in .env.example
    raise ImproperlyConfigured('SECRET_KEY is still the .env.example placeholder — set a random one in .env.')
SECRET_KEY = _raw_secret

ALLOWED_HOSTS = [
    host.strip()
    for host in config('ALLOWED_HOSTS', default='localhost,127.0.0.1').split(',')
    if host.strip()
]
for _platform_host in (
    config('KOYEB_PUBLIC_DOMAIN', default='').strip(),
    config('RENDER_EXTERNAL_HOSTNAME', default='').strip(),
):
    if _platform_host and _platform_host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(_platform_host)

DB_ENGINE = config('DB_ENGINE', default='postgresql').strip().lower()

if is_postgres(DB_ENGINE):
    _raw_db_password = config('DB_PASSWORD', default='').strip()
    if not _raw_db_password and not _IS_MGMT_CHECK:
        raise ImproperlyConfigured('DB_PASSWORD must be set in the environment for production.')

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
            'PASSWORD': _raw_db_password,
            'HOST': _db_host,
            'PORT': config('DB_PORT', default='5432').strip(),
            'CONN_MAX_AGE': config('DB_CONN_MAX_AGE', default=(0 if _is_supabase else 60), cast=int),
            'CONN_HEALTH_CHECKS': True,
            'OPTIONS': _db_options,
        }
    }
else:
    # SQLite (one local company) — see config/settings/sqlite.py
    globals().update(sqlite_settings(BASE_DIR, INSTALLED_APPS, MIDDLEWARE))

CORS_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in config('CORS_ALLOWED_ORIGINS', default='').split(',')
    if origin.strip()
]

CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in config('CSRF_TRUSTED_ORIGINS', default='').split(',')
    if origin.strip()
]
for _platform_host in (
    config('KOYEB_PUBLIC_DOMAIN', default='').strip(),
    config('RENDER_EXTERNAL_HOSTNAME', default='').strip(),
):
    _https_origin = f'https://{_platform_host}' if _platform_host else ''
    if _https_origin and _https_origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(_https_origin)

# HTTPS: on by default; a local LAN install over plain HTTP turns these off in .env (setup_database.bat writes them)
SECURE_SSL_REDIRECT = config('SECURE_SSL_REDIRECT', default=True, cast=bool)
SESSION_COOKIE_SECURE = config('SESSION_COOKIE_SECURE', default=True, cast=bool)
CSRF_COOKIE_SECURE = config('CSRF_COOKIE_SECURE', default=True, cast=bool)
SECURE_HSTS_SECONDS = config('SECURE_HSTS_SECONDS', default=31536000, cast=int)
SECURE_HSTS_INCLUDE_SUBDOMAINS = SECURE_HSTS_SECONDS > 0
SECURE_HSTS_PRELOAD = SECURE_HSTS_SECONDS > 0
# the deploy-check warnings for exactly the HTTPS settings .env turned off (on purpose, for plain HTTP on the LAN)
SILENCED_SYSTEM_CHECKS = [check for check, on in (
    ('security.W004', SECURE_HSTS_SECONDS > 0),
    ('security.W008', SECURE_SSL_REDIRECT),
    ('security.W012', SESSION_COOKIE_SECURE),
    ('security.W016', CSRF_COOKIE_SECURE),
) if not on]
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
SECURE_REFERRER_POLICY = 'same-origin'
# Behind a reverse proxy that ends the HTTPS and always sets X-Forwarded-Proto itself: BEHIND_PROXY=True. Without one the
# header comes from the browser — anybody could claim his plain-HTTP request is secure — so it is not read.
BEHIND_PROXY = config('BEHIND_PROXY', default=False, cast=bool)
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https') if BEHIND_PROXY else None

# The uploads are always served by the application's checked view (core.media.serve_media: login + the company's
# own folder + permissions). Kept for old .env files; a web server in front must NOT serve MEDIA_ROOT itself.
SERVE_MEDIA = config('SERVE_MEDIA', default=True, cast=bool)

# `manage.py reset_demo` never runs with DEBUG = False; kept explicit here.
ALLOW_DEMO_RESET = False
