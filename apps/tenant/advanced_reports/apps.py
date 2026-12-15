from django.apps import AppConfig


class AdvancedReportsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.tenant.advanced_reports'
    label = 'advanced_reports'
    verbose_name = 'التقارير المتقدمة'

    def ready(self):
        from . import reports  # noqa: F401 — registers the sources and the built reports
        from . import composites  # noqa: F401 — and the composite reports over them
