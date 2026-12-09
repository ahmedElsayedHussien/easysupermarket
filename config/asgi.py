"""
EasySupermarket - ASGI Configuration
Exposes the ASGI callable as a module-level variable named ``application``.
"""
import os

from django.core.asgi import get_asgi_application

from config.profile import settings_module  # noqa: E402

os.environ.setdefault('DJANGO_SETTINGS_MODULE', settings_module())  # SETTINGS_PROFILE in .env

application = get_asgi_application()
