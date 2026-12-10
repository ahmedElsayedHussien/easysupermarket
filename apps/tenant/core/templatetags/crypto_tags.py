from django import template

from apps.tenant.core.crypto import UnreadableValue

register = template.Library()


@register.filter
def is_unreadable(value):
    """An encrypted value the current key does not open (kept as it is — core.crypto.UnreadableValue)."""
    return isinstance(value, UnreadableValue)
