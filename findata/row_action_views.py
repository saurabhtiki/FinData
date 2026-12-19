"""Actions ▾ on Browse, Follow-ups and rule Findings (Phase 38): save the ticked rows as a pick
and send the person, in a new tab, to the host app's page (findata/actions.py)."""

import logging

from django.http import QueryDict
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from . import actions, browse, edits, follow_ups
from .browse_views import data_table
from .follow_up_views import _report, _rows_table
from .models import RowPick
from .views import _own_dataset, _page, company_required

logger = logging.getLogger(__name__)

CARRIED = (
    "screen",
    "action",
    "keys",
    "all",
    "filters",
    "rule",
    "findings",
)  # re-sent on "Send anyway"


def _problem(request, text: str, status: int = 400):
    return _page(
        request,
        "findata/row_action_message.html",
        {"title": "Can't send these rows", "text": text},
        status=status,
    )


def _limit(rows) -> list:
    found = list(rows[: actions.MAX_ROWS + 1])
    if len(found) > actions.MAX_ROWS:
        raise actions.RowActionError(
            f"More than {actions.MAX_ROWS:,} rows match. Narrow the filter and try again."
        )
    return found


def _ticked_rows(request, dataset) -> list:
    keys = [browse.read_key(dataset, text) for text in request.POST.getlist("keys")]
    found = [edits.saved_row(dataset, key) for key in keys if key is not None]
    return _limit([row for row in found if row is not None])


def _entries(request, dataset, screen: str) -> list[dict]:
    """The ticked rows (or every row matching the page's filters) as the pick keeps them."""
    every = request.POST.get("all") == "1"
    filters = QueryDict(request.POST.get("filters", ""))
    if screen == RowPick.FINDINGS:
        try:
            rule_id = int(request.POST.get("rule", ""))
            finding_ids = [int(value) for value in request.POST.getlist("findings")]
        except ValueError as error:
            raise actions.RowActionError(
                "Some ticked rows were not understood. Reload the page and tick again."
            ) from error
        findings = actions.findings_of(dataset, rule_id, finding_ids)
        return actions.finding_entries(dataset, _limit(findings))
    if screen == RowPick.FOLLOW_UPS:
        _report(request, dataset.pk)  # a periodic report with follow-ups
        if every:
            table = _rows_table(request, filters, dataset)[0]
            return actions.row_entries(dataset, _limit(table.ordered))
        # ticked: a person who fills in only their own rows may send only those
        person, edit_all = follow_ups.me(request), follow_ups.edits_all(request, dataset)
        rows = _ticked_rows(request, dataset)
        allowed = [row for row in rows if follow_ups.can_edit_row(row, person, edit_all)]
        if len(allowed) < len(rows):
            logger.warning(
                "%s ticked %s follow-up rows of %s not allotted to them",
                request.user,
                len(rows) - len(allowed),
                dataset.name,
            )
        return actions.row_entries(dataset, allowed)
    elif every:
        columns = browse.with_row_id(dataset, dataset.columns.select_related("references"))
        path = reverse("findata:data", args=[dataset.id])
        table = data_table(filters, dataset, columns, path)[0]
        return actions.row_entries(dataset, _limit(table.ordered))
    return actions.row_entries(dataset, _ticked_rows(request, dataset))


@require_POST
@company_required()
def send(request, pk: int):
    """POST from the Actions menu (opens in a new tab). Asks first if some rows already have
    this action's badge, then goes to the host's page with ?pick=…"""
    dataset = _own_dataset(request, pk)
    screen = request.POST.get("screen", "")
    if screen not in (RowPick.BROWSE, RowPick.FOLLOW_UPS, RowPick.FINDINGS):
        screen = RowPick.BROWSE
    wanted = request.POST.get("action", "")
    action = next(
        (item for item in actions.available(request, dataset, screen) if item.key == wanted), None
    )
    if action is None:
        logger.warning("%s asked for row action %r on %s", request.user, wanted, dataset.name)
        return _problem(request, "That action isn't available to you on this dataset.", 403)
    try:
        entries = _entries(request, dataset, screen)
        if not entries:
            raise actions.RowActionError("No rows were ticked. Tick at least one row first.")
        if request.POST.get("confirmed") != "1":
            count, refs = actions.repeats(dataset, action, [row["label"] for row in entries])
            if count:
                return _page(
                    request,
                    "findata/row_action_confirm.html",
                    {
                        "dataset": dataset,
                        "action": action,
                        "count": count,
                        "total": len(entries),
                        "refs": refs[:5],
                        "more_refs": max(len(refs) - 5, 0),
                        "fields": [
                            (name, value)
                            for name in CARRIED
                            for value in request.POST.getlist(name)
                        ],
                    },
                )
        pick = actions.make_pick(request, dataset, action, screen, entries)
    except actions.RowActionError as problem:
        return _problem(request, str(problem))
    return redirect(actions.host_url(action, pick))
