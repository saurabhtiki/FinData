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


@register.simple_tag(takes_context=True)
def company_tabs(context) -> dict:
    """What the company tabs show: the company, the two tab links, and the open tab.
    The Transform tab is left out when the host has not mounted Transform's URLs."""
    from django.urls import NoReverseMatch, reverse

    from .. import company as companies
    from ..transform import workspaces
    from ..transform.state import in_run_space

    request = context.get("request")
    company = context.get("company") or (companies.current_company(request) if request else None)
    try:
        transform_url = reverse("transform_data:home") + "?space=own"
    except NoReverseMatch:
        transform_url = ""
    if transform_url and workspaces.provider() is not None:
        transform_url = reverse("findata:workspaces")  # saved workspaces: the list comes first
    match = getattr(request, "resolver_match", None)
    namespace, url_name = getattr(match, "namespace", ""), getattr(match, "url_name", "")
    if namespace == "transform_data":
        active = "" if in_run_space(request) else "transform"
    elif namespace == "findata" and url_name.startswith("workspace"):
        active = "transform"
    else:
        active = "datasets"
    return {
        "company": company,
        "datasets_url": reverse("findata:datasets"),
        "transform_url": transform_url,
        "active": active,
        "saved": workspaces.provider() is not None,
    }


@register.filter
def mark_groups(marks) -> list[dict]:
    """A row's badges grouped by action, in first-made order (Phase 43), e.g.
    [{"icon": "📌", "label": "Send for approval", "marks": [Approval #12]},
     {"icon": "📋", "label": "Create task", "marks": [TSK-0045, TSK-0046]}].
    The icon comes from FINDATA["ACTION_ICONS"] ({"task": "📋"}); 📌 when not set."""
    from .. import conf

    icons = conf.get("ACTION_ICONS") or {}
    groups: dict[str, dict] = {}
    for mark in marks:
        group = groups.setdefault(
            mark.action,
            {
                "icon": icons.get(mark.action, "📌"),
                "label": mark.action_label,
                "pop_id": f"row-marks-{mark.pk}",  # the list's id: unique on the page
                "marks": [],
            },
        )
        group["marks"].append(mark)
    return list(groups.values())


@register.simple_tag(takes_context=True)
def item_actions(context, kind: str, item=None) -> list:
    """The host's buttons for a dataset, or for the open workspace (item left out)."""
    from ..actions import item_available

    request = context.get("request")
    if request is None:
        return []
    if kind == "workspace" and item is None:
        from ..models import Workspace
        from ..transform.workspaces import opened

        found = opened(request)
        item = Workspace.objects.filter(pk=found.id).first() if found else None
    return item_available(request, kind, item)
