"""Who may see or change each dataset and workspace (Phase 39). FinData owns no users: it asks
the host's FINDATA["ITEM_ACCESS"] hook once per request and kind:

    item_access(request, "dataset")   -> {12: "edit", 15: "view"}   # only these two, 12 changeable
    item_access(request, "workspace") -> None                       # every workspace, Edit (admin)

An id that is missing means no access: the item is left out of lists and its pages say
"not found". No hook means None, so every item is Edit (FinData before Phase 39).
A background job (no request) reads everything.

"Edit" also needs the company-wide upload right (CAN_UPLOAD), so a read-only person stays at View.
"""

import logging

from django.core.exceptions import PermissionDenied
from django.http import Http404

from .company import _hook, can_upload

logger = logging.getLogger(__name__)

DATASET, WORKSPACE = "dataset", "workspace"
VIEW, EDIT = "view", "edit"
_CACHE = "_findata_item_access"
_NAMES = {DATASET: "dataset", WORKSPACE: "workspace"}


def levels(request, kind: str) -> dict[int, str] | None:
    """{item id: "view" | "edit"} the person may open, or None for every item (Edit)."""
    if request is None:
        return None
    cache = getattr(request, _CACHE, None)
    if cache is None:
        cache = {}
        setattr(request, _CACHE, cache)
    if kind not in cache:
        hook = _hook("ITEM_ACCESS")
        found = None if hook is None else hook(request, kind)
        if found is not None:
            found = {int(pk): level for pk, level in found.items() if level in (VIEW, EDIT)}
        cache[kind] = found
    return cache[kind]


def level(request, kind: str, pk) -> str | None:
    """ "edit", "view" or None (no access) for one item."""
    found = levels(request, kind)
    if found is None:
        return EDIT
    return found.get(int(pk))


def can_view(request, kind: str, pk) -> bool:
    return level(request, kind, pk) is not None


def can_change(request, kind: str, pk) -> bool:
    """Edit on this item and the company-wide upload right. Example: Ravi with Edit on Sales
    but a read-only role -> False."""
    if request is None:
        return True
    return level(request, kind, pk) == EDIT and can_upload(request)


def visible(request, kind: str, queryset):
    """Only the items the person may open. Example: visible(request, DATASET, Dataset.objects...)."""
    found = levels(request, kind)
    return queryset if found is None else queryset.filter(pk__in=list(found))


def need(request, kind: str, item, wanted: str = VIEW):
    """Stop the page if the person may not open (404) or change (403) this item."""
    if not can_view(request, kind, item.pk):
        logger.warning("%s has no access to %s %s", getattr(request, "user", None), kind, item.pk)
        raise Http404(f"No {_NAMES[kind]} found.")
    if wanted == EDIT and not can_change(request, kind, item.pk):
        logger.warning("%s may only view %s %s", getattr(request, "user", None), kind, item.pk)
        raise PermissionDenied(
            f"You can view {item.name}, but not change it. Ask your administrator for Edit access."
        )
    return item


def access_url(request, kind: str, pk) -> str:
    """The host's "who can see this" page (FINDATA["ACCESS_URL"]), or "" when not offered to this person."""
    hook = _hook("ACCESS_URL")
    return (hook(request, kind, pk) or "") if hook is not None else ""


def own_workspace(request, pk: int, wanted: str = VIEW):
    """A workspace of the current company that the person may open (View) or change (Edit)."""
    from django.shortcuts import get_object_or_404

    from .models import Workspace

    workspace = get_object_or_404(Workspace, pk=pk, company_key=request.findata_company.key)
    return need(request, WORKSPACE, workspace, wanted)
