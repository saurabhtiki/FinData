"""Phase 21 /code-review fixes: workspaces (Start over, the lock after a new login, delete,
a busy or full server, saving changed tables) and Phase 20 leftovers (company-data column
names, memory, a host run that fails to open)."""

import gc
from types import SimpleNamespace

import duckdb
import pandas as pd
import pytest
from django.contrib.messages import get_messages
from django.test import RequestFactory

from findata import transform_company
from findata import transform_workspaces as saved
from findata.core.loading import UploadRejected
from findata.core.store import ServerBusy
from findata.models import Workspace
from findata.transform.engine.workspace import NamedFrame
from findata.transform.state import SPACE_KEY, TransformStore, registry
from findata.transform.workspaces import save_tables
from tests.test_workspaces import browser, new_workspace, page, store, upload

pytestmark = pytest.mark.django_db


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


@pytest.fixture
def alice():
    return browser("alice")


def told(response) -> str:
    return " ".join(str(message) for message in get_messages(response.wsgi_request))


# ---------- workspaces ----------


def test_start_over_goes_back_to_the_page_not_a_request_dump(alice):
    space = new_workspace(alice)
    upload(alice, space)
    response = alice.post(f"/transform/start-over/?space={space}")
    assert response.url == f"/transform/?space={space}"


def test_start_over_also_clears_the_notes_for_ai(alice):
    space = new_workspace(alice)
    store(alice, space).rule_notes = {"sales": "Amounts are in lakh"}
    upload(alice, space)  # saved, with the notes
    assert Workspace.objects.get().current.state["rule_notes"]
    alice.post(f"/transform/start-over/?space={space}")
    assert Workspace.objects.get().current.state["rule_notes"] == {}


def test_the_same_user_after_a_new_login_still_edits(alice):
    space = new_workspace(alice)
    again = browser("alice")  # a new login: a new session key
    assert "🔒 Read-only" not in page(again, space)
    workspace = Workspace.objects.get()
    again.post(f"/findata/workspaces/{workspace.pk}/done/")
    workspace.refresh_from_db()
    assert workspace.lock_session == ""
    assert "🔒 Read-only" not in page(browser("bob"), space)  # free: bob may take it now


def test_someone_else_is_still_read_only(alice):
    space = new_workspace(alice)
    assert "🔒 Read-only" in page(browser("bob"), space)


def test_delete_works_without_the_folder_setting(alice, settings):
    new_workspace(alice)
    workspace = Workspace.objects.get()
    settings.FINDATA = {**settings.FINDATA, "WORKSPACE_DIR": None}
    response = alice.post(f"/findata/workspaces/{workspace.pk}/delete/", {"confirm": "Bank recon"})
    assert response.status_code == 302 and not Workspace.objects.exists()


def test_delete_lets_go_of_every_versions_store(alice):
    space = new_workspace(alice)
    upload(alice, space)
    alice.post(f"/findata/workspaces/{space[1:]}/versions/new/", {"name": "April"})
    page(alice, f"{space}v1")  # the frozen version gets a store of its own
    assert any(key.endswith(f":{space}v1") for key in alice.session.keys())  # noqa: SIM118 (a session has no __iter__)
    alice.post(f"/findata/workspaces/{space[1:]}/delete/", {"confirm": "Bank recon"})
    assert not [key for key in alice.session.keys() if f":{space}" in key]  # noqa: SIM118


def test_a_busy_saved_copy_says_so(alice, monkeypatch):
    space = new_workspace(alice)
    upload(alice, space)
    registry.discard_all()

    def busy(*args, **kwargs):
        raise duckdb.IOException("Could not set lock on file")

    monkeypatch.setattr(saved, "load_tables", busy)
    response = alice.get(f"/transform/?space={space}")
    assert response.status_code == 302 and response.url == "/findata/workspaces/"
    assert "busy" in told(response)


def test_a_full_server_does_not_open_a_workspace(alice, monkeypatch):
    space = new_workspace(alice)
    registry.discard_all()

    def full():
        raise ServerBusy("The server is busy (its memory is full).")

    monkeypatch.setattr(registry, "check_capacity", full)
    response = alice.get(f"/transform/?space={space}")
    assert response.url == "/findata/workspaces/" and "memory is full" in told(response)


def test_a_table_whose_frame_changed_is_written_again(tmp_path):
    work = TransformStore()
    work.uploads = {"a": NamedFrame(name="a", frame=pd.DataFrame({"x": [1]}))}
    written = {}
    save_tables(tmp_path / "v1.duckdb", work, written)
    work.uploads["a"] = NamedFrame(name="a", frame=pd.DataFrame({"x": [1, 2, 3]}))
    gc.collect()  # the old frame is gone: its address may be used again
    save_tables(tmp_path / "v1.duckdb", work, written)
    with duckdb.connect(str(tmp_path / "v1.duckdb"), read_only=True) as duck:
        assert duck.execute("SELECT count(*) FROM t1").fetchone()[0] == 3
    work.close()


# ---------- Phase 20 leftovers ----------


def test_company_column_names_are_never_the_same(monkeypatch):
    dataset = SimpleNamespace(
        columns=SimpleNamespace(
            all=lambda: [
                SimpleNamespace(name="amount", label="Total"),
                SimpleNamespace(name="total", label="Total"),
            ]
        )
    )
    monkeypatch.setattr(
        transform_company.sources,
        "own_columns",
        lambda _: [("amount", "decimal"), ("total", "decimal")],
    )
    assert transform_company._labels(dataset) == {"amount": "Total", "total": "total_2"}


def test_company_data_too_big_for_the_user_is_refused():
    work = TransformStore()
    work.memory_limit_bytes = 100
    frame = pd.DataFrame({"x": range(1000)})
    with pytest.raises(UploadRejected, match="allowed per user"):
        work.add_company([("Payments", {"type": "company"}, frame)])
    assert work.uploads == {}
    work.close()


def test_a_host_run_that_fails_to_open_leaves_no_empty_run(client, monkeypatch):
    from findata.transform.host import open_for_host

    def broken(*args, **kwargs):
        raise ValueError("bad table")

    monkeypatch.setattr(TransformStore, "start_for_host", broken)
    session = client.session
    request = RequestFactory().get("/")
    request.session = session
    with pytest.raises(ValueError):
        open_for_host(
            request,
            {"Sales": pd.DataFrame({"x": [1]})},
            None,
            host_name="FinData",
            context={},
            cancel_url="/back/",
        )
    assert SPACE_KEY not in request.session
