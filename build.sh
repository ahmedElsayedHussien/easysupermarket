#!/bin/sh
set -eu

pip install --upgrade pip
pip install -r requirements.txt
python manage.py collectstatic --noinput
python manage.py migrate_schemas --shared --noinput
python manage.py migrate_schemas --noinput
python manage.py bootstrap_public_tenant
