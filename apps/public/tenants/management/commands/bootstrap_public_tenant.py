"""
Idempotent bootstrap for the public schema tenant and optional initial superuser.

Safe to run repeatedly during PaaS deploys (Koyeb / Render) where no interactive
shell is available on the free tier.

Environment variables (all optional):
    PUBLIC_DOMAIN               Comma-separated domain(s) for the public schema
                                (e.g. "app.yourdomain.com,yourdomain.com").
                                KOYEB_PUBLIC_DOMAIN and RENDER_EXTERNAL_HOSTNAME
                                are also picked up automatically.
    DJANGO_SUPERUSER_USERNAME   Creates a platform superuser if it does not exist.
    DJANGO_SUPERUSER_EMAIL      Email for the superuser (default: admin@example.com).
    DJANGO_SUPERUSER_PASSWORD   Password for the superuser (required with username).
"""
import os

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import transaction
from django_tenants.utils import get_public_schema_name, schema_context

from apps.public.tenants.models import Domain, Tenant


class Command(BaseCommand):
    help = 'Ensure the public tenant, its domains, and optional platform superuser exist.'

    def handle(self, *args, **options):
        public_schema = get_public_schema_name()
        owner_email = os.environ.get('DJANGO_SUPERUSER_EMAIL', '').strip() or 'admin@example.com'

        with schema_context(public_schema):
            with transaction.atomic():
                tenant, created = Tenant.objects.get_or_create(
                    schema_name=public_schema,
                    defaults={
                        'name': 'EasySupermarket SaaS',
                        'owner_name': 'Platform Admin',
                        'owner_email': owner_email,
                    },
                )
                if created:
                    self.stdout.write(self.style.SUCCESS(f'Created public tenant ({public_schema}).'))
                else:
                    self.stdout.write(f'Public tenant ({public_schema}) already exists.')

                raw_domains = [
                    d.strip().lower()
                    for d in os.environ.get('PUBLIC_DOMAIN', '').split(',')
                    if d.strip()
                ]
                for env_key in ('KOYEB_PUBLIC_DOMAIN', 'RENDER_EXTERNAL_HOSTNAME'):
                    val = os.environ.get(env_key, '').strip().lower()
                    if val and val not in raw_domains:
                        raw_domains.append(val)

                if not raw_domains and not Domain.objects.filter(tenant=tenant).exists():
                    raw_domains.append('localhost')

                has_primary = Domain.objects.filter(tenant=tenant, is_primary=True).exists()
                for domain_name in raw_domains:
                    domain_obj, dom_created = Domain.objects.get_or_create(
                        domain=domain_name,
                        defaults={
                            'tenant': tenant,
                            'is_primary': not has_primary,
                        },
                    )
                    if dom_created:
                        has_primary = True
                        self.stdout.write(self.style.SUCCESS(f'Attached public domain: {domain_name}'))
                    elif domain_obj.tenant_id != tenant.id:
                        self.stdout.write(
                            self.style.WARNING(
                                f'Domain {domain_name} already belongs to schema "{domain_obj.tenant.schema_name}"; skipped.'
                            )
                        )

                su_username = os.environ.get('DJANGO_SUPERUSER_USERNAME', '').strip()
                su_password = os.environ.get('DJANGO_SUPERUSER_PASSWORD', '').strip()
                if su_username and su_password:
                    User = get_user_model()
                    if not User.objects.filter(username=su_username).exists():
                        User.objects.create_superuser(
                            username=su_username,
                            email=owner_email,
                            password=su_password,
                        )
                        self.stdout.write(self.style.SUCCESS(f'Created platform superuser: {su_username}'))
                    else:
                        self.stdout.write(f'Platform superuser "{su_username}" already exists.')
