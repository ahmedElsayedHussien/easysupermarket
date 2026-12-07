from django import template
from django.utils.html import format_html

register = template.Library()


@register.simple_tag
def simulation_banner():
    """The banner of every e-invoice screen while the mode is the simulation."""
    from apps.tenant.einvoicing.models import TaxIntegrationSettings
    s = TaxIntegrationSettings.objects.first()
    if not (s and s.is_simulation):
        return ''
    return format_html(
        '<div class="card p-3 mb-3" role="alert" style="border:2px dashed #a855f7; background:rgba(168,85,247,0.12);'
        ' color:#e9d5ff; font-weight:700;"><i class="fas fa-flask"></i> {}</div>', TaxIntegrationSettings.SIMULATION_BANNER)


@register.simple_tag
def simulated_badge(log):
    if not getattr(log, 'simulated', False):
        return ''
    return format_html('<span class="badge" style="background:#7c3aed;" title="{}">محاكاة</span>',
                       'اتعمل في وضع المحاكاة — مش موجود لدى الضرائب')
