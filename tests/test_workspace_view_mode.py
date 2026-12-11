"""Phase 28 part 1: open a workspace with 👁 View (read-only, no edit lock) or ✏️ Edit."""

import pytest

from findata.models import Workspace
from tests.test_workspaces import (  # noqa: F401 (workspaces_on: an autouse fixture)
    browser,
    new_workspace,
    page,
    store,
    upload,
    workspaces_on,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def alice():
    return browser("alice")


@pytest.fixture
def bob():
    return browser("bob")


def free(client, space):
    client.post(f"/findata/workspaces/{space[1:]}/done/")


def test_view_takes_no_lock_and_shows_the_view_bar(alice, bob):
    space = new_workspace(alice)
    upload(alice, space)
    free(alice, space)
    shown = page(bob, f"{space}r")
    assert "👁 View only" in shown and "You opened it to view" in shown
    assert "✏️ Switch to edit" in shown and "Done editing" not in shown
    assert not Workspace.objects.get().lock_session  # nobody is locked out
    assert "Done editing" in page(alice, space)  # alice can still edit


def test_view_shares_the_tables_and_refuses_changes(alice):
    space = new_workspace(alice)
    upload(alice, space)
    free(alice, space)
    assert "sales" in page(alice, f"{space}r")
    assert store(alice, f"{space}r") is store(alice, space)  # one copy in memory
    upload(alice, f"{space}r", "customers.csv")
    assert list(store(alice, space).uploads) == ["sales"]
    assert not Workspace.objects.get().lock_session


def test_view_while_someone_edits_says_view_not_locked(alice, bob):
    space = new_workspace(alice)  # alice holds the lock
    shown = page(bob, f"{space}r")
    assert "👁 View only" in shown and "🔒 Read-only" not in shown
    assert Workspace.objects.get().lock_by == "alice"


def test_switch_to_edit_takes_the_lock(alice, bob):
    space = new_workspace(alice)
    free(alice, space)
    page(bob, f"{space}r")
    shown = page(bob, space)  # what ✏️ Switch to edit opens
    assert "Done editing" in shown
    assert Workspace.objects.get().lock_by == "bob"


def test_done_editing_goes_to_view(alice):
    space = new_workspace(alice)
    response = alice.post(f"/findata/workspaces/{space[1:]}/done/", follow=True)
    shown = response.content.decode()
    assert "👁 View only" in shown and "✏️ Switch to edit" in shown


def test_list_has_view_and_edit(alice):
    space = new_workspace(alice)
    listing = alice.get("/findata/workspaces/").content.decode()
    assert f"space={space}r" in listing and "👁 View" in listing and "✏️ Edit" in listing


def test_a_viewer_gets_only_view(alice, settings):
    space = new_workspace(alice)
    free(alice, space)
    settings.FINDATA = {**settings.FINDATA, "CAN_UPLOAD": "tests.test_workspaces.nobody"}
    viewer = browser("vera")
    listing = viewer.get("/findata/workspaces/").content.decode()
    assert "👁 View" in listing and "✏️ Edit" not in listing
    shown = page(viewer, f"{space}r")
    assert "👁 View only" in shown and "✏️ Switch to edit" not in shown


def rules_panel(client, space, query="?view=rules"):
    return client.get(f"/transform/rules/{query}", HTTP_X_TRANSFORM_SPACE=space).content.decode()


def test_view_only_has_no_remove(alice):
    space = new_workspace(alice)
    upload(alice, space)
    alice.post(f"/transform/rules/new/save/?table=sales&space={space}", {
        "source": "check", "check_kind": "limit", "name": "Small sale", "kind": "flag",
        "check_form": '{"column": "Sales", "test": "below", "limit": "1000", "filters": []}',
    })  # fmt: skip
    assert "/transform/rules/remove/" in rules_panel(alice, space)
    alice.post(f"/findata/workspaces/{space[1:]}/done/")
    shown = rules_panel(alice, f"{space}r")
    assert "Small sale" in shown and "/transform/rules/remove/" not in shown
