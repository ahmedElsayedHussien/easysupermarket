"""
EasySupermarket - URL Configuration
Root URL dispatcher for the tenant-aware Django project.
"""
from django.urls import path, include, re_path
from django.conf import settings
from django.conf.urls.static import static
from django.contrib.auth import views as auth_views
from django.views.generic.base import RedirectView
from apps.tenant.core.forms import TenantAuthenticationForm

urlpatterns = [
    # Favicon and Logo Direct / Relative Fallback Handlers
    re_path(r'^(?:.*/)?favicon\.ico$', RedirectView.as_view(url='/static/img/favicon.ico', permanent=False)),
    re_path(r'^(?:.*/)?logo\.(?:png|jpg)$', RedirectView.as_view(url='/static/img/logo.png', permanent=False)),

    # Core / Dashboard
    path('', include('apps.tenant.core.urls')),

    # Invoicing (POS + Purchases)
    path('invoicing/', include('apps.tenant.invoicing.urls')),

    # Inventory management
    path('inventory/', include('apps.tenant.inventory.urls')),

    # Partners (suppliers & customers)
    path('partners/', include('apps.tenant.partners.urls')),

    # Advanced reports (the reports engine: datasets, dimensions, measures)
    path('advanced-reports/', include('apps.tenant.advanced_reports.urls')),

    # Pricing (price lists & customer sectors)
    path('pricing/', include('apps.tenant.pricing.urls')),

    # Accounting (journal, CoA, reports)
    path('accounting/', include('apps.tenant.accounting.urls')),

    # E-Invoicing
    path('einvoicing/', include('apps.tenant.einvoicing.urls')),

    # Rentals
    path('rentals/', include('apps.tenant.rentals.urls')),

    # Maintenance
    path('maintenance/', include('apps.tenant.maintenance.urls')),

    # HR
    path('hr/', include('apps.tenant.hr.urls')),

    # Auth
    path('login/', auth_views.LoginView.as_view(
        template_name='auth/login.html',
        authentication_form=TenantAuthenticationForm,
        redirect_authenticated_user=False,
    ), name='login'),
    path('logout/', auth_views.LogoutView.as_view(next_page='/login/'), name='logout'),
    
    # i18n
    path('i18n/', include('django.conf.urls.i18n')),
]

# Uploaded files: always through the checked view (login + the company's own folder + the folder's permission).
from apps.tenant.core.media import serve_media  # noqa: E402
# Always routed (harmless when nginx / IIS serves /media/ itself — SERVE_MEDIA=False — but then that server
# must not expose MEDIA_ROOT publicly).
urlpatterns += [re_path(r'^%s(?P<path>.*)$' % settings.MEDIA_URL.lstrip('/'), serve_media, name='media')]

# Static files in development (production: WhiteNoise)
if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
