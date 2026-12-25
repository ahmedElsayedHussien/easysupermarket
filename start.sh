#!/bin/sh
set -eu

python manage.py collectstatic --noinput

if [ "${RUN_MIGRATIONS_ON_START:-True}" = "True" ]; then
    python manage.py migrate_schemas --shared --noinput
    python manage.py migrate_schemas --noinput
    python manage.py bootstrap_public_tenant
fi

exec gunicorn config.wsgi:application \
    --bind "0.0.0.0:${PORT:-8000}" \
    --workers "${WEB_CONCURRENCY:-2}" \
    --threads "${WEB_THREADS:-2}" \
    --timeout 120
