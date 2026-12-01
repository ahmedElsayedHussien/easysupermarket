from django import template
from django.utils.html import format_html

from apps.tenant.core.idempotency import new_form_key

register = template.Library()


@register.simple_tag(takes_context=True)
def idempotency_input(context):
    """<input type="hidden" name="idempotency_key"> for a form guarded by @idempotent_post: the key just posted
    when the page is shown again after an error (a re-submit stays the same operation), else a fresh one."""
    request = context.get('request')
    return format_html('<input type="hidden" name="idempotency_key" value="{}">', new_form_key(request))
