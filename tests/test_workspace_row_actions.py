"""Phase 41: Actions ▾ on a saved workspace. Tick rows of its table or of its Errors & flags
(current version only) → the host's page opens with ?pick=…; the pick is a copy (no badges)."""

import pytest
from django.contrib.auth import get_user_model

from findata.actions import RowActionError, read_pick, record_result
from findata.models import RowPick, Workspace
from findata.transform.state import registry
from tests.test_workspace_versions import started
from tests.test_workspaces import browser, page, store, upload

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def workspaces_on(settings, tmp_path):
    """Workspaces on (as in test_workspaces), with a folder for the files."""
    settings.TRANSFORM_DATA = {
        **settings.TRANSFORM_DATA,
        "SCOPE": "findata.transform_company.scope",
        "HEADER_TEMPLATE": "findata/partials/company_tabs.html",
        "COMPANY_DATA": "findata.transform_company",
        "WORKSPACES": "findata.transform_workspaces",
        "SOURCES": ("company", "file", "sql", "api"),
    }
    settings.FINDATA = {**settings.FINDATA, "WORKSPACE_DIR": tmp_path}
    registry.discard_all()
    yield tmp_path
    registry.discard_all()


@pytest.fixture
def alice():
    return browser("alice")


@pytest.fixture
def bob():
    return browser("bob")


NOTE = {"key": "note", "label": "Make a note", "url": "/demo/note/", "tip": "A note"}
asked = []


def ws_actions(request, workspace, screen):
    asked.append((workspace.name, screen))
    return [NOTE]


@pytest.fixture
def hook(settings):
    asked.clear()
    settings.FINDATA = {**settings.FINDATA, "WORKSPACE_ROW_ACTIONS": ws_actions}


class Asking:
    """The host page's request: the signed-in user, the company in the session."""

    def __init__(self, client):
        self.session = client.session
        self.user = get_user_model().objects.get(pk=client.session["_auth_user_id"])


def field(shown: str, name: str) -> str:
    return shown.split(f'name="{name}" value="', 1)[1].split('"', 1)[0]


def rules_panel(client, space, view="all", rule="") -> str:
    url = f"/transform/rules/?view={view}&rule={rule}&space={space}"
    return client.get(url).content.decode()


def send(client, space, shown, **form):
    data = {"action": "note", "stamp": field(shown, "stamp"), **form}
    return client.post(f"/transform/rows/send/?space={space}", data)


def pick_of(response) -> str:
    assert response.status_code == 302, response.content.decode()[:500]
    return response.url.split("pick=")[1]


# ---------- the menu ----------


def test_no_hook_no_tick_boxes(alice, workspaces_on):
    space, _ = started(alice, workspaces_on)
    assert "Actions ▾" not in page(alice, space) and 'name="row_tick"' not in page(alice, space)


def test_the_hook_gets_the_workspace_and_screen(alice, workspaces_on, hook):
    space, _ = started(alice, workspaces_on)
    shown = page(alice, space)
    assert "Actions ▾" in shown and 'name="row_tick" value="1"' in shown
    assert ("Bank recon", "ws_table") in asked
    found = rules_panel(alice, space)
    assert "Actions ▾" in found and ("Bank recon", "ws_findings") in asked
    assert "Actions ▾" not in rules_panel(alice, space, view="rules")


def test_an_older_version_has_no_menu(alice, workspaces_on, hook):
    space, workspace = started(alice, workspaces_on)
    alice.post(f"/findata/workspaces/{workspace.pk}/versions/new/", {"name": "April"})
    assert "Actions ▾" not in page(alice, f"{space}v1")


# ---------- the table ----------


def test_ticked_rows_are_copied_with_their_values(alice, workspaces_on, hook):
    space, workspace = started(alice, workspaces_on)
    shown = page(alice, space)
    table = field(shown, "table")
    response = send(alice, space, shown, screen="ws_table", table=table, rows=["1", "3", "99"])
    pick = read_pick(Asking(alice), pick_of(response))
    assert (pick.source, pick.dataset, pick.workspace_id) == ("workspace", "", workspace.pk)
    assert (pick.workspace_name, pick.version_name, pick.table) == (
        "Bank recon",
        "Version 1",
        table,
    )
    assert [row["label"] for row in pick.rows] == ["1", "3"]  # row 99 isn't on screen
    assert pick.rows[0]["values"]["Invoice"] == "INV-1" and pick.rows[0]["finding"] is None
    assert "Cost" not in pick.rows[0]["values"]  # the step dropped it: what was on screen
    assert ["Invoice", "Invoice"] in pick.columns
    assert f"space=w{workspace.pk}r" in pick.source_url  # opens it to view only
    assert pick.screen_label == "Workspace table"


def test_all_rows_that_match_the_filter(alice, workspaces_on, hook):
    space, _ = started(alice, workspaces_on)
    shown = page(alice, space)
    response = send(
        alice,
        space,
        shown,
        screen="ws_table",
        table=field(shown, "table"),
        all="1",
        filters="q=North",
    )
    pick = read_pick(Asking(alice), pick_of(response))
    assert {row["values"]["Region"] for row in pick.rows} == {"North"}
    assert len(pick.rows) == 3


def test_a_change_since_the_page_loaded_is_refused(alice, workspaces_on, hook):
    space, _ = started(alice, workspaces_on)
    shown = page(alice, space)
    upload(alice, space, "customers.csv", "Customer ID\nC9\n")  # saved: a new stamp
    response = send(alice, space, shown, screen="ws_table", table=field(shown, "table"), rows=["1"])
    assert response.status_code == 409 and "workspace changed" in response.content.decode()
    assert not RowPick.objects.exists()


def test_a_viewer_may_send_and_the_pick_is_theirs(alice, bob, workspaces_on, hook):
    space, _ = started(alice, workspaces_on)
    shown = page(bob, f"{space}r")  # 👁 View
    response = send(
        bob, f"{space}r", shown, screen="ws_table", table=field(shown, "table"), rows=["2"]
    )
    token = pick_of(response)
    assert read_pick(Asking(bob), token).user_name == "bob"
    with pytest.raises(RowActionError, match="isn't yours"):
        read_pick(Asking(alice), token)


def test_no_badges_for_workspace_rows(alice, workspaces_on, hook):
    space, _ = started(alice, workspaces_on)
    shown = page(alice, space)
    token = pick_of(
        send(alice, space, shown, screen="ws_table", table=field(shown, "table"), rows=["1"])
    )
    with pytest.raises(RowActionError, match="no badges"):
        record_result(Asking(alice), token, ref="Approval #1")


def test_without_the_hook_sending_is_refused(alice, workspaces_on, hook, settings):
    space, _ = started(alice, workspaces_on)
    shown = page(alice, space)
    settings.FINDATA = {**settings.FINDATA, "WORKSPACE_ROW_ACTIONS": None}
    response = send(alice, space, shown, screen="ws_table", table=field(shown, "table"), rows=["1"])
    assert response.status_code == 403 and not RowPick.objects.exists()


# ---------- errors & flags ----------


def test_found_rows_carry_their_rule_and_what_is_wrong(alice, workspaces_on, hook):
    space, _ = started(alice, workspaces_on)
    rule_id = store(alice, space).rules[0]["id"]
    shown = rules_panel(alice, space)
    assert f'name="row_tick" value="{rule_id}:3"' in shown
    response = send(alice, space, shown, screen="ws_findings", rows=[f"{rule_id}:3", "nope:1"])
    pick = read_pick(Asking(alice), pick_of(response))
    assert pick.screen == "ws_findings" and pick.table == "sales"
    (row,) = pick.rows
    assert row["label"] == "3" and row["values"]["Invoice"] == "INV-3"
    assert row["finding"]["rule"] == "Small sale" and row["finding"]["kind"] == "flag"
    assert row["finding"]["id"] == f"{rule_id}:3" and row["finding"]["message"]


def test_all_rows_of_one_rule(alice, workspaces_on, hook):
    space, _ = started(alice, workspaces_on)
    rule_id = store(alice, space).rules[0]["id"]
    shown = rules_panel(alice, space, view="rule", rule=rule_id)
    response = send(
        alice, space, shown, screen="ws_findings", view="rule", rule=rule_id, all="1", filters=""
    )
    pick = read_pick(Asking(alice), pick_of(response))
    assert pick.rows and {row["finding"]["rule"] for row in pick.rows} == {"Small sale"}


def test_a_deleted_workspace_takes_its_picks(alice, workspaces_on, hook):
    space, workspace = started(alice, workspaces_on)
    shown = page(alice, space)
    send(alice, space, shown, screen="ws_table", table=field(shown, "table"), rows=["1"])
    Workspace.objects.filter(pk=workspace.pk).delete()
    assert not RowPick.objects.exists()


def test_a_change_that_was_not_saved_still_counts(alice, workspaces_on, hook):
    space, _ = started(alice, workspaces_on)
    shown = page(alice, space)
    held = store(alice, space)
    held.result = dict(held.result)  # what a step does, even when its save then fails
    response = send(alice, space, shown, screen="ws_table", table=field(shown, "table"), rows=["1"])
    assert response.status_code == 409


def test_all_rows_of_a_rule_that_is_gone_are_refused(alice, workspaces_on, hook):
    space, _ = started(alice, workspaces_on)
    rule_id = store(alice, space).rules[0]["id"]
    shown = rules_panel(alice, space, view="rule", rule=rule_id)
    response = send(
        alice, space, shown, screen="ws_findings", view="rule", rule="gone", all="1", filters=""
    )
    assert "That rule is gone" in response.content.decode() and not RowPick.objects.exists()


def test_infinity_is_kept_as_text():
    from findata.transform.row_actions import _stored

    assert (_stored(float("inf")), _stored(1.5), _stored("x")) == ("inf", 1.5, "x")
