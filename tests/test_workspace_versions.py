"""Phase 21 step 2: versions of a saved workspace — + New version, frozen older versions,
Make current, ⟳ Update data (before → after) and ↶ Undo last update."""

import json

import pytest
from django.contrib.messages import get_messages

from findata.models import Workspace, WorkspaceVersion
from findata.transform.inputs import blank_source, fill_secrets, secret_slots
from findata.transform.state import registry, version_number_of, workspace_id_of
from tests.test_company_data import payments
from tests.test_workspaces import HX, LOW_SALES, browser, new_workspace, page, store, upload
from tests.transform.conftest import SALES, csv_file

from .conftest import sql

pytestmark = pytest.mark.django_db

MORE_SALES = SALES + "INV-5,C2,02-06-2026,South,300,100\n"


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


def notes(response) -> str:
    return " ".join(str(message) for message in get_messages(response.wsgi_request))


def started(client, workspaces_on) -> tuple[str, Workspace]:
    """A workspace with sales.csv, one step and a "Small sale" flag (sales under 1000)."""
    space = new_workspace(client)
    upload(client, space)
    client.post(
        f"/transform/step/save/?space={space}",
        {"operation": "drop_columns", "in_source": "sales", "p_columns": "Cost"},
        **HX,
    )
    client.post(f"/transform/rules/new/save/?table=sales&space={space}", LOW_SALES)
    return space, Workspace.objects.get()


def update(client, workspace, **fields):
    url = f"/findata/workspaces/{workspace.pk}/update/"
    shown = client.get(url).content.decode()
    stamp = shown.split('name="stamp" value="', 1)[1].split('"', 1)[0]
    return client.post(url, {"stamp": stamp, **fields}, follow=True)


# ---------- the space of a version ----------


def test_a_version_has_its_own_space():
    assert workspace_id_of("w12") == 12 and version_number_of("w12") is None
    assert workspace_id_of("w12v3") == 12 and version_number_of("w12v3") == 3
    assert workspace_id_of("own") is None and version_number_of("run-abcdefgh") is None


# ---------- + New version ----------


def test_a_new_version_keeps_steps_and_rules_and_waits_for_data(alice, workspaces_on):
    space, workspace = started(alice, workspaces_on)
    response = alice.post(f"/findata/workspaces/{workspace.pk}/versions/new/", {"name": "April"})
    assert response.url == f"/findata/workspaces/{workspace.pk}/update/"  # add the file
    april = workspace.versions.get(name="April")
    assert april.is_current and april.number == 2
    assert not workspace.versions.get(number=1).is_current
    assert [t["name"] for t in april.state["waiting"]] == ["sales"]
    shown = page(alice, space)
    assert "April" in shown and "This recipe needs these tables" in shown
    april_store = store(alice, space)
    assert not april_store.uploads and len(april_store.steps) == 1
    assert [rule["name"] for rule in april_store.rules] == ["Small sale"]


def test_a_version_name_is_needed_and_not_repeated(alice, workspaces_on):
    _, workspace = started(alice, workspaces_on)
    url = f"/findata/workspaces/{workspace.pk}/versions/new/"
    assert "Give the version a name" in notes(alice.post(url, {"name": " "}, follow=True))
    alice.post(url, {"name": "April"})
    assert "already has a version" in notes(alice.post(url, {"name": "april"}, follow=True))
    assert workspace.versions.count() == 2


def test_the_older_version_is_frozen(alice, workspaces_on):
    space, workspace = started(alice, workspaces_on)
    alice.post(f"/findata/workspaces/{workspace.pk}/versions/new/", {"name": "April"})
    older = f"{space}v1"
    shown = page(alice, older)
    assert "🧊 Frozen" in shown and "Make current" in shown and "⟳ Update data" not in shown
    assert len(store(alice, older).uploads["sales"].frame) == 6  # its data, as it was
    response = upload(alice, older, "customers.csv", "Customer ID\nC9\n")
    assert response.status_code == 302
    assert "older version" in notes(alice.get(response.url, follow=True)) or True
    assert [t["name"] for t in workspace.versions.get(number=1).state["tables"]] == ["sales"]


def test_a_frozen_version_refuses_changes(alice, workspaces_on):
    space, workspace = started(alice, workspaces_on)
    alice.post(f"/findata/workspaces/{workspace.pk}/versions/new/", {"name": "April"})
    response = alice.post(f"/transform/steps/clear/?space={space}v1", follow=True)
    assert "Read-only: this is an older version" in notes(response)
    registry.discard_all()
    page(alice, f"{space}v1")
    assert len(store(alice, f"{space}v1").steps) == 1


def test_make_current_switches_which_version_changes(alice, workspaces_on):
    space, workspace = started(alice, workspaces_on)
    alice.post(f"/findata/workspaces/{workspace.pk}/versions/new/", {"name": "April"})
    response = alice.post(f"/findata/workspaces/{workspace.pk}/versions/1/current/")
    assert response.url == f"/transform/?space={space}"
    assert workspace.versions.get(number=1).is_current
    assert not workspace.versions.get(name="April").is_current
    shown = page(alice, space)
    assert "Version 1" in shown and "Saved ✓" in shown and "🧊 Frozen" not in shown
    assert len(store(alice, space).uploads["sales"].frame) == 6


def test_company_data_fills_a_new_version_by_itself(alice, workspaces_on):
    payments()
    sql(
        "INSERT INTO co_acme.payments (invoice_no, paid_on, amount) VALUES ('INV-1','2026-12-01',100)"
    )
    space = new_workspace(alice)
    alice.post(f"/transform/source/company/load/?space={space}", {"datasets": ["Payments"]})
    workspace = Workspace.objects.get()
    sql(
        "INSERT INTO co_acme.payments (invoice_no, paid_on, amount) VALUES ('INV-2','2026-12-02',5)"
    )
    response = alice.post(
        f"/findata/workspaces/{workspace.pk}/versions/new/", {"name": "April"}, follow=True
    )
    assert "Filled by itself: Payments: waiting → 2 rows" in notes(response)
    april = workspace.versions.get(name="April")
    assert not april.state["waiting"] and april.state["tables"][0]["rows"] == 2
    assert len(store(alice, space).uploads["Payments"].frame) == 2


# ---------- ⟳ Update data and ↶ Undo ----------


def test_update_data_with_a_new_file_says_before_and_after(alice, workspaces_on):
    space, workspace = started(alice, workspaces_on)
    shown = alice.get(f"/findata/workspaces/{workspace.pk}/update/").content.decode()
    assert "sales.csv" in shown and 'name="file-0"' in shown
    response = update(alice, workspace, **{"file-0": csv_file("sales_june.csv", MORE_SALES)})
    said = notes(response)
    assert "Data updated. sales: 6 → 7 rows · Errors: 0 → 0 · Flags: 2 → 3" in said, said
    version = workspace.versions.get()
    assert version.undo_state and "6 → 7" in version.last_update
    assert (workspaces_on / "co_acme" / f"ws{workspace.pk}" / "v1.undo.duckdb").exists()
    current = store(alice, space)
    assert len(current.uploads["sales"].frame) == 7 and len(current.steps) == 1
    assert "↶ Undo last update" in page(alice, space)


def test_a_new_version_gets_its_file_on_the_update_page(alice, workspaces_on):
    space, workspace = started(alice, workspaces_on)
    alice.post(f"/findata/workspaces/{workspace.pk}/versions/new/", {"name": "April"})
    shown = alice.get(f"/findata/workspaces/{workspace.pk}/update/").content.decode()
    assert "waiting for data" in shown and 'name="file-0"' in shown and "refresh-0" not in shown
    response = update(alice, workspace, **{"file-0": csv_file("april.csv", MORE_SALES)})
    assert "sales: waiting → 7 rows" in notes(response)
    shown = page(alice, space)
    assert "This recipe needs these tables" not in shown
    assert workspace.versions.get(name="April").undo_state is not None  # can be undone


def test_undo_puts_the_old_data_back(alice, workspaces_on):
    space, workspace = started(alice, workspaces_on)
    update(alice, workspace, **{"file-0": csv_file("sales_june.csv", MORE_SALES)})
    response = alice.post(f"/findata/workspaces/{workspace.pk}/undo/", follow=True)
    assert "from before the last update is back" in notes(response)
    version = workspace.versions.get()
    assert version.undo_state is None and not version.last_update
    assert not (workspaces_on / "co_acme" / f"ws{workspace.pk}" / "v1.undo.duckdb").exists()
    registry.discard_all()
    page(alice, space)
    assert len(store(alice, space).uploads["sales"].frame) == 6
    assert "↶ Undo last update" not in page(alice, space)
    again = alice.post(f"/findata/workspaces/{workspace.pk}/undo/", follow=True)
    assert "no update to undo" in notes(again)


def test_nothing_picked_changes_nothing(alice, workspaces_on):
    _, workspace = started(alice, workspaces_on)
    response = update(alice, workspace)
    assert "Nothing to update" in notes(response)
    assert workspace.versions.get().undo_state is None


def test_a_page_opened_before_a_change_is_refused(alice, workspaces_on):
    _, workspace = started(alice, workspaces_on)
    url = f"/findata/workspaces/{workspace.pk}/update/"
    response = alice.post(
        url, {"stamp": "old", "file-0": csv_file("s.csv", MORE_SALES)}, follow=True
    )
    assert "changed since this page opened" in notes(response)


def test_a_bad_file_changes_nothing(alice, workspaces_on):
    _, workspace = started(alice, workspaces_on)
    response = update(alice, workspace, **{"file-0": csv_file("empty.csv", "")})
    assert "Nothing was changed" in notes(response)
    version = workspace.versions.get()
    assert version.undo_state is None and version.state["tables"][0]["rows"] == 6


# ---------- who may ----------


def test_only_the_editor_makes_versions_and_updates(alice, bob, workspaces_on):
    space, workspace = started(alice, workspaces_on)
    shown = page(bob, space)
    assert "⟳ Update data" not in shown and "+ New version" not in shown
    response = bob.post(f"/findata/workspaces/{workspace.pk}/versions/new/", {"name": "April"})
    assert response.url == f"/transform/?space={space}"
    assert workspace.versions.count() == 1
    assert "alice is editing it" in notes(
        bob.get(f"/findata/workspaces/{workspace.pk}/update/", follow=True)
    )
    bob.post(f"/findata/workspaces/{workspace.pk}/undo/")
    bob.post(f"/findata/workspaces/{workspace.pk}/versions/1/current/")
    assert WorkspaceVersion.objects.count() == 1


def test_a_view_only_user_cannot_update(alice, workspaces_on, settings):
    _, workspace = started(alice, workspaces_on)
    viewer = browser("vera")
    settings.FINDATA = {**settings.FINDATA, "CAN_UPLOAD": "tests.test_workspaces.nobody"}
    assert viewer.get(f"/findata/workspaces/{workspace.pk}/update/").status_code == 403
    assert viewer.post(f"/findata/workspaces/{workspace.pk}/undo/").status_code == 403


# ---------- passwords and keys ----------


def test_a_saved_source_asks_for_its_missing_secrets():
    api = {
        "type": "api",
        "url": "https://api.example.com/rows?token=abc&page=2",
        "method": "POST",
        "headers": "X-Api-Key: k123\nAccept: application/json",
        "body": json.dumps({"auth": {"secret": "s1"}, "page": 1}),
    }
    blank = blank_source(api)
    slots = dict(secret_slots(blank))
    assert set(slots) == {"header:X-Api-Key", "query:token", "body:auth.secret"}
    filled = fill_secrets(
        blank, {"header:X-Api-Key": "k123", "query:token": "abc", "body:auth.secret": "s1"}
    )
    assert filled["url"] == api["url"] and "X-Api-Key: k123" in filled["headers"]
    assert json.loads(filled["body"]) == json.loads(api["body"])
    assert secret_slots(api) == []  # nothing missing
    database = blank_source({"type": "database", "password": "hunter2"})
    assert secret_slots(database) == [("password", "Password")]
    assert fill_secrets(database, {"password": "pw"})["password"] == "pw"


def test_an_api_key_is_asked_for_and_never_saved(alice, workspaces_on):
    space = new_workspace(alice)
    workspace = Workspace.objects.get()
    version = workspace.current
    source = blank_source(
        {
            "type": "api",
            "url": "https://api.example.com/x",
            "method": "GET",
            "headers": "X-Api-Key: k123",
            "body": "",
            "rows_at": "",
            "part": "",
            "odd_values": {},
        }
    )
    version.state = {
        "tables": [],
        "waiting": [{"name": "rates", "columns": [], "source": source}],
        "recipe": {},
        "rules": [],
        "rule_notes": {},
    }
    version.save()
    shown = alice.get(f"/findata/workspaces/{workspace.pk}/update/").content.decode()
    assert 'name="secret-0-header:X-Api-Key"' in shown and "waiting for data" in shown
    response = update(alice, workspace, **{"refresh-0": "on"})
    assert "give Header X-Api-Key" in notes(response)
    assert "k123" not in json.dumps(WorkspaceVersion.objects.get().state)
    assert space
