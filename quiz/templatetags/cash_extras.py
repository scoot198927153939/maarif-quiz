from django import template

register = template.Library()


@register.filter
def money(value):
    """1234567 ← «1 234 567»، وفارغ يبقى فارغاً."""
    if value in (None, ""):
        return ""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return value
    return f"{n:,}".replace(",", "\u202f")
