from django import template

from findata.core.loading import display_value

register = template.Library()


@register.filter
def cell(row: dict, key: str) -> str:
    """A preview cell as the user should read it (dates dd-mm-yyyy, Yes / No, blanks empty)."""
    return display_value(row.get(key))


@register.filter
def company_filters(source) -> str:
    """A company table's filters in words for its hover: "Only Region is one of North, West"."""
    from findata.transform.company_data import filters_text

    text = filters_text(source if isinstance(source, dict) else None)
    return f"Only {text}" if text else ""


@register.filter
def has(values, item) -> bool:
    """{% if form_values|has:name %} — `item` is in the list (as text)."""
    return str(item) in [str(value) for value in (values or [])]
