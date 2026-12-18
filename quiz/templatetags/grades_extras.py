from django import template

register = template.Library()


@register.filter
def num(value):
    """14.0 ← 14، و 12.50 ← 12.5، ولا شيء ← فارغ."""
    if value is None or value == "":
        return ""
    return f"{float(value):.2f}".rstrip("0").rstrip(".")
