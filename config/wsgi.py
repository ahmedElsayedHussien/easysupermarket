"""
EasySupermarket - WSGI Configuration
Exposes the WSGI callable as a module-level variable named ``application``.
"""
import os

from django.core.wsgi import get_wsgi_application

from config.profile import settings_module  # noqa: E402

os.environ.setdefault('DJANGO_SETTINGS_MODULE', settings_module())  # SETTINGS_PROFILE in .env

application = get_wsgi_application()
