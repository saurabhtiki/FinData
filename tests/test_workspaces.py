"""Phase 21 step 1: saved Transform workspaces — the list, open and auto-save, one space per
browser tab, the edit lock and read-only."""

import json
from datetime import timedelta

import pandas as pd
import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, RequestFactory
from django.utils import timezone

from demo.hooks import SESSION_KEY as COMPANY_KEY
from findata.models import Workspace
from findata.transform.engine.workspace import NamedFrame
from findata.transform.host import open_for_host
from findata.transform.state import TransformStore, registry
from findata.transform.workspaces import save_tables, state_of
from tests.transform.conftest import CUSTOMERS, SALES, csv_file

pytestmark = pytest.mark.django_db

HX = {"HTTP_HX_REQUEST": "true"}
LOW_SALES = {
    "source": "check",
    "check_kind": "limit",
    "check_form": json.dumps({"column": "Sales", "test": "below", "limit": "1000", "filters": []}),
    "name": "Small sale",
    "kind": "flag",
}


@pytest.fixture(autouse=True)
def workspaces_on(settings, tmp_path):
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


def browser(username: str, company: str = "acme") -> Client:
    """A logged-in browser working on `company`."""
    user, _ = get_user_model().objects.get_or_create(username=username)
    client = Client()
    client.force_login(user)
    session = client.session
    session[COMPANY_KEY] = company
    session.save()
    return client


@pytest.fixture
def alice():
    return browser("alice")


@pytest.fixture
def bob():
    return browser("bob")


def new_workspace(client, name="Bank recon") -> str:
    """Make a workspace; returns its space, e.g. "w3"."""
    response = client.post("/findata/workspaces/new/", {"name": name})
    assert response.status_code == 302, response.content
    client.get(response.url)  # opened right away: the maker holds the edit lock
    return response.url.split("space=")[1]


def upload(client, space, name="sales.csv", text=SALES):
    return client.post(f"/transform/upload/?space={space}", {"files": [csv_file(name, text)]})


def store(client, space):
    request = RequestFactory().get("/", {"space": space})
    request.session = client.session
    found, _ = registry.for_request(request)
    return found


def page(client, space) -> str:
    return client.get(f"/transform/?space={space}").content.decode()


# ---------- the list ----------


def test_the_tab_opens_the_workspace_list(alice):
    listing = alice.get("/findata/").content.decode()
    assert 'href="/findata/workspaces/"' in listing
    response = alice.get("/transform/?space=own")
    assert response.status_code == 302 and response.url == "/findata/workspaces/"
    shown = alice.get("/findata/workspaces/").content.decode()
    assert "No workspaces yet" in shown and "+ New workspace" in shown
    tab = shown.split('href="/findata/workspaces/"', 1)[1].split(">", 1)[0]
    assert "tab-active" in tab


def test_a_new_workspace_needs_a_name_of_its_own(alice):
    assert alice.post("/findata/workspaces/new/", {"name": "  "}).url == "/findata/workspaces/"
    assert not Workspace.objects.exists()
    space = new_workspace(alice, "Bank recon")
    assert space.startswith("w")
    alice.post("/findata/workspaces/new/", {"name": "bank  RECON"})
    assert Workspace.objects.count() == 1
    shown = alice.get("/findata/workspaces/", follow=True).content.decode()
    assert "already has a workspace called" in shown


def test_the_list_shows_name_version_and_who(alice):
    new_workspace(alice, "GST check")
    shown = alice.get("/findata/workspaces/").content.decode()
    assert "GST check" in shown and "Version 1" in shown and "alice" in shown


def test_each_company_has_its_own_list(alice):
    space = new_workspace(alice)
    other = browser("alice2", company="globex")
    assert "space=w" not in other.get("/findata/workspaces/").content.decode()
    response = other.get(f"/transform/?space={space}")
    assert response.url == "/findata/workspaces/"  # ACME's workspace is not in Globex


# ---------- saved and opened again ----------


def test_work_is_saved_and_comes_back_after_the_server_forgets(alice, workspaces_on):
    space = new_workspace(alice)
    upload(alice, space)
    alice.post(
        f"/transform/step/save/?space={space}",
        {"operation": "drop_columns", "in_source": "sales", "p_columns": "Cost"},
        **HX,
    )
    alice.post(f"/transform/rules/new/save/?table=sales&space={space}", LOW_SALES)
    workspace = Workspace.objects.get()
    assert (workspaces_on / "co_acme" / f"ws{workspace.pk}" / "v1.duckdb").exists()
    registry.discard_all()  # e.g. the server restarted
    shown = page(alice, space)
    assert "Saved ✓" in shown and "Bank recon" in shown
    reopened = store(alice, space)
    assert list(reopened.uploads) == ["sales"]
    assert len(reopened.uploads["sales"].frame) == 6
    assert len(reopened.steps) == 1 and "Cost" not in reopened.result["sales"].frame.columns
    assert [rule["name"] for rule in reopened.rules] == ["Small sale"]
    assert reopened.uploads["sales"].input_source["file_name"] == "sales.csv"


def test_removing_a_table_is_saved(alice):
    space = new_workspace(alice)
    upload(alice, space)
    upload(alice, space, "customers.csv", CUSTOMERS)
    alice.post(f"/transform/table/remove/?space={space}", {"name": "sales"})
    registry.discard_all()
    page(alice, space)
    assert list(store(alice, space).uploads) == ["customers"]


def test_secrets_are_never_saved(tmp_path):
    work = TransformStore()
    secret = {"type": "database", "kind": "postgresql", "host": "db", "password": "hunter2"}
    work.uploads = {
        "orders": NamedFrame(name="orders", frame=pd.DataFrame({"x": [1]}), input_source=secret)
    }
    tables = save_tables(tmp_path / "v1.duckdb", work, {})
    saved = json.dumps(state_of(work, tables))
    assert "hunter2" not in saved and tables[0]["input_source"]["password"] == ""
    assert work.uploads["orders"].input_source["password"] == "hunter2"  # memory keeps it
    work.close()


def test_only_changed_tables_are_written_again(tmp_path):
    work = TransformStore()
    work.uploads = {"a": NamedFrame(name="a", frame=pd.DataFrame({"x": [1, 2]}))}
    written = {}
    save_tables(tmp_path / "v1.duckdb", work, written)
    first = dict(written)
    save_tables(tmp_path / "v1.duckdb", work, written)
    assert written["t1"] is first["t1"]  # not written again
    work.uploads["b"] = NamedFrame(name="b", frame=pd.DataFrame({"y": ["p"]}))
    tables = save_tables(tmp_path / "v1.duckdb", work, written)
    assert [t["name"] for t in tables] == ["a", "b"] and written["t1"] is first["t1"]
    work.close()


def test_mixed_columns_are_saved_as_text(tmp_path):
    from findata.transform.workspaces import load_tables

    work = TransformStore()
    mixed = pd.DataFrame({"Days": pd.Series([1, "absent", None], dtype=object)})
    work.uploads = {"a": NamedFrame(name="a", frame=mixed)}
    tables = save_tables(tmp_path / "v1.duckdb", work, {})
    back = load_tables(tmp_path / "v1.duckdb", {"tables": tables})["t1"]
    assert list(back["Days"].fillna("")) == ["1", "absent", ""]
    work.close()


# ---------- one space per browser tab ----------


def test_two_tabs_with_two_workspaces_never_mix(alice):
    recon = new_workspace(alice, "Bank recon")
    gst = new_workspace(alice, "GST check")
    upload(alice, recon)
    upload(alice, gst, "customers.csv", CUSTOMERS)
    assert list(store(alice, recon).uploads) == ["sales"]
    assert list(store(alice, gst).uploads) == ["customers"]
    shown = page(alice, recon)
    assert "Bank recon" in shown and "customers" not in shown.split("Your tables", 1)[1][:2000]


def test_the_space_also_travels_as_a_header(alice):
    recon = new_workspace(alice)
    alice.post(
        "/transform/upload/",
        {"files": [csv_file("sales.csv", SALES)]},
        HTTP_X_TRANSFORM_SPACE=recon,
    )
    assert list(store(alice, recon).uploads) == ["sales"]


def test_a_recipe_run_has_its_own_tab_space(alice):
    recon = new_workspace(alice)
    upload(alice, recon)
    session = alice.session
    request = RequestFactory().get("/")
    request.session = session
    url = open_for_host(
        request,
        {"Bank": pd.DataFrame({"Amount": [1, 2]})},
        None,
        host_name="FinData",
        context={},
        cancel_url="/findata/",
    )
    session.save()
    run = url.split("space=")[1].split("&")[0]
    assert run.startswith("run-")
    assert list(store(alice, run).uploads) == ["Bank"]
    # the workspace's tab still works on its own tables, before and after the run is open
    upload(alice, recon, "customers.csv", CUSTOMERS)
    assert list(store(alice, recon).uploads) == ["sales", "customers"]
    assert list(store(alice, run).uploads) == ["Bank"]
    assert "Opened from FinData" in page(alice, run)
    assert "Opened from FinData" not in page(alice, recon)


def test_the_page_sends_its_space_with_every_click(alice):
    recon = new_workspace(alice)
    shown = page(alice, recon)
    assert f'const space = "{recon}";' in shown
    assert "X-Transform-Space" in shown


# ---------- the edit lock, read-only ----------


def test_a_second_person_only_reads_while_someone_edits(alice, bob):
    space = new_workspace(alice)
    upload(alice, space)
    shown = page(bob, space)
    assert "🔒 Read-only" in shown and "Alice is editing it" in shown
    assert "+ Add a step" not in shown and "Add more data" not in shown
    assert "sales" in shown  # bob sees the saved tables
    response = upload(bob, space, "customers.csv", CUSTOMERS)
    assert response.status_code == 302
    assert list(store(bob, space).uploads) == ["sales"]
    assert list(store(alice, space).uploads) == ["sales"]
    shown = bob.get(response.url).content.decode()
    assert "Read-only: alice is editing it" in shown and "Nothing was changed" in shown


def test_the_reader_sees_the_editors_new_saves(alice, bob):
    space = new_workspace(alice)
    page(bob, space)
    upload(alice, space)
    assert "sales" in page(bob, space)


def test_the_lock_frees_itself_after_30_minutes(alice, bob):
    space = new_workspace(alice)
    upload(alice, space)
    page(bob, space)
    Workspace.objects.update(lock_at=timezone.now() - timedelta(minutes=31))
    shown = page(bob, space)
    assert "🔒 Read-only" not in shown and "Done editing" in shown
    upload(bob, space, "customers.csv", CUSTOMERS)
    assert list(store(bob, space).uploads) == ["sales", "customers"]
    assert "Bob is editing it" in page(alice, space)  # alice now reads


def test_done_editing_frees_it_at_once(alice, bob):
    space = new_workspace(alice)
    response = alice.post(f"/findata/workspaces/{space[1:]}/done/")
    assert response.url == f"/transform/?space={space}r"  # Phase 28: stays, to view
    assert "🔒 Read-only" not in page(bob, space)


def test_the_list_says_who_is_editing(alice, bob):
    space = new_workspace(alice)
    page(alice, space)
    shown = bob.get("/findata/workspaces/").content.decode()
    assert "🔒 alice" in shown


def test_a_view_only_user_reads_and_cannot_make_one(alice, settings):
    space = new_workspace(alice)
    upload(alice, space)
    alice.post(f"/findata/workspaces/{space[1:]}/done/")
    settings.FINDATA = {**settings.FINDATA, "CAN_UPLOAD": "tests.test_workspaces.nobody"}
    viewer = browser("vera")
    shown = page(viewer, space)
    assert "🔒 Read-only" in shown and "not change it" in shown
    assert viewer.post("/findata/workspaces/new/", {"name": "Mine"}).status_code == 403
    assert (
        "workspace_new_dialog.showModal" not in viewer.get("/findata/workspaces/").content.decode()
    )


def nobody(request):
    return False


# ---------- rename, delete ----------


def test_rename(alice):
    new_workspace(alice, "Bank recon")
    new_workspace(alice, "GST check")
    workspace = Workspace.objects.get(name="Bank recon")
    alice.post(f"/findata/workspaces/{workspace.pk}/rename/", {"name": "GST check"})
    workspace.refresh_from_db()
    assert workspace.name == "Bank recon"  # taken
    alice.post(f"/findata/workspaces/{workspace.pk}/rename/", {"name": "Bank recon FY27"})
    workspace.refresh_from_db()
    assert workspace.name == "Bank recon FY27"


def test_delete_asks_for_the_name_and_removes_the_files(alice, workspaces_on):
    space = new_workspace(alice)
    upload(alice, space)
    workspace = Workspace.objects.get()
    folder = workspaces_on / "co_acme" / f"ws{workspace.pk}"
    assert folder.exists()
    alice.post(f"/findata/workspaces/{workspace.pk}/delete/", {"confirm": "Bank"})
    assert Workspace.objects.exists()
    alice.post(f"/findata/workspaces/{workspace.pk}/delete/", {"confirm": "bank recon"})
    assert not Workspace.objects.exists() and not folder.exists()
    assert page(alice, space) == ""  # redirected to the list


def test_someone_elses_open_workspace_is_not_deleted(alice, bob):
    space = new_workspace(alice)
    page(alice, space)
    bob.post(f"/findata/workspaces/{space[1:]}/delete/", {"confirm": "Bank recon"})
    assert Workspace.objects.exists()


# ---------- not set up ----------


def test_without_a_folder_the_list_says_so(alice, settings):
    settings.FINDATA = {**settings.FINDATA, "WORKSPACE_DIR": None}
    shown = alice.get("/findata/workspaces/").content.decode()
    assert "Workspaces are not set up" in shown and "workspace_new_dialog.showModal" not in shown
    alice.post("/findata/workspaces/new/", {"name": "x"})
    assert not Workspace.objects.exists()


def test_without_the_hook_transform_works_as_before(client):
    session = client.session
    session[COMPANY_KEY] = "acme"
    session.save()
    settings_backup = dict(settings.TRANSFORM_DATA)
    try:
        settings.TRANSFORM_DATA = {
            key: value for key, value in settings_backup.items() if key != "WORKSPACES"
        }
        response = client.get("/transform/?space=own")
        assert response.status_code == 200
        client.post("/transform/upload/", {"files": [csv_file("sales.csv", SALES)]})
        assert list(store(client, "own").uploads) == ["sales"]
    finally:
        settings.TRANSFORM_DATA = settings_backup
