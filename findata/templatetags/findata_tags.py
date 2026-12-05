"""Template helpers for tables whose columns are only known at run time (uploaded rows)."""

import django_datatable
from django import template

from ..upload import display

register = template.Library()


@register.filter
def cell(row: dict, name: str) -> str:
    """A row's value for a column, written as the user would type it (01-04-2026, Yes)."""
    value = row.get(name)
    return "" if value is None or value == "" else display(value)


@register.simple_tag
def datatable_version() -> str:
    """The installed django-datatable version, put on its CSS / JS links (datatable.js?v=0.8.0)
    so browsers fetch the new files after an upgrade instead of an old cached copy."""
    return django_datatable.__version__
