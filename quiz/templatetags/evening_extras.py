from django import template

register = template.Library()


@register.filter
def get_item(mapping, key):
    try:
        return (mapping or {}).get(key)
    except AttributeError:
        return None


@register.filter
def half(value):
    try:
        return int(value) // 2
    except (TypeError, ValueError):
        return ""
