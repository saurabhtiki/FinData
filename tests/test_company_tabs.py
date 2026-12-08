"""Phase 20 step 1: [ Datasets ] [ Transform Data ] tabs under the company, one set of Transform
tables per company, and a dataset's recipe run in its own space."""

import pandas as pd
import pytest
from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore
from django.test import RequestFactory, override_settings

from demo.hooks import SESSION_KEY as COMPANY_KEY
from findata.transform.host import open_for_host
from findata.transform.state import SPACE_KEY, registry
from tests.transform.conftest import CUSTOMERS, SALES, csv_file, store_of

pytestmark = pytest.mark.django_db

COMPANY_TRANSFORM = override_settings(
    TRANSFORM_DATA={
        **settings.TRANSFORM_DATA,
        "SCOPE": "findata.transform_company.scope",
        "HEADER_TEMPLATE": "findata/partials/company_tabs.html",
    }
)


@pytest.fixture(autouse=True)
def empty_registry():
    registry.discard_all()
    yield
    registry.discard_all()


def pick(client, key):
    session = client.session
    if key:
        session[COMPANY_KEY] = key
    else:
        session.pop(COMPANY_KEY, None)
    session.save()


def upload(client, name="sales.csv", text=SALES):
    client.post("/transform/upload/", {"files": [csv_file(name, text)]})


def table_names(client) -> list[str]:
    store = store_of(client)
    return list(store.result) if store else []


def open_run(client):
    """What a dataset's "Run recipe" does: open Transform with the host's tables."""
    session = client.session
    request = RequestFactory().get("/")
    request.session = session
    open_for_host(
        request,
        {"Bank": pd.DataFrame({"Amount": [1, 2]})},
        None,
        host_name="FinData",
        context={},
        cancel_url="/findata/",
    )
    session.save()


# ---------- the tabs ----------


def test_datasets_page_has_both_tabs(acme):
    page = acme.get("/findata/").content.decode()
    assert 'role="tablist"' in page
    assert "ACME Ltd" in page and "co_acme" in page
    assert 'href="/transform/?space=own"' in page
    assert 'class="tab tab-active"' in page and ">Datasets</a>" in page


@COMPANY_TRANSFORM
def test_transform_page_shows_the_tabs_with_its_own_tab_open(acme):
    page = acme.get("/transform/").content.decode()
    assert 'role="tablist"' in page and "ACME Ltd" in page
    tab = page.split('href="/transform/?space=own"', 1)[1].split(">", 1)[0]
    assert "tab-active" in tab


def test_transform_without_hooks_is_unchanged(client):
    page = client.get("/transform/").content.decode()
    assert 'role="tablist"' not in page and "Pick a company" not in page
    upload(client)
    assert table_names(client) == ["sales"]
    assert list(client.session.keys()).count("transform_data_store") == 1  # no scope in the key


# ---------- one set of tables per company ----------


@COMPANY_TRANSFORM
def test_no_company_asks_to_pick_one(client):
    page = client.get("/transform/").content.decode()
    assert "Pick a company first" in page
    assert "Add data" not in page


@COMPANY_TRANSFORM
def test_each_company_has_its_own_tables(acme):
    upload(acme)
    assert table_names(acme) == ["sales"]
    pick(acme, "globex")
    assert table_names(acme) == []
    assert "Globex Pvt Ltd" in acme.get("/transform/").content.decode()
    upload(acme, "customers.csv", CUSTOMERS)
    assert table_names(acme) == ["customers"]
    pick(acme, "acme")  # back to ACME: its tables are still there
    assert table_names(acme) == ["sales"]


@COMPANY_TRANSFORM
def test_start_over_clears_only_this_company(acme):
    upload(acme)
    pick(acme, "globex")
    upload(acme, "customers.csv", CUSTOMERS)
    acme.post("/transform/start-over/")
    assert table_names(acme) == []
    pick(acme, "acme")
    assert table_names(acme) == ["sales"]


# ---------- a dataset's recipe run gets its own space ----------


@COMPANY_TRANSFORM
def test_a_recipe_run_leaves_the_tab_tables_alone(acme):
    upload(acme)
    open_run(acme)
    page = acme.get("/transform/").content.decode()
    assert "Opened from FinData" in page
    assert table_names(acme) == ["Bank"]
    # the Transform tab goes back to the user's own work; the run waits on its own
    page = acme.get("/transform/?space=own").content.decode()
    assert "Opened from FinData" not in page
    assert table_names(acme) == ["sales"]


@COMPANY_TRANSFORM
def test_cancelling_a_run_shows_the_own_tables_again(acme):
    upload(acme)
    open_run(acme)
    response = acme.post("/transform/host/cancel/")
    assert response.url == "/findata/"
    assert SPACE_KEY not in acme.session
    assert table_names(acme) == ["sales"]


@COMPANY_TRANSFORM
def test_a_second_cancel_leaves_the_own_tables_alone(acme):
    upload(acme)
    open_run(acme)
    acme.post("/transform/host/cancel/")
    acme.post("/transform/host/cancel/")  # double click, or an old tab
    assert table_names(acme) == ["sales"]


@COMPANY_TRANSFORM
def test_the_ai_setup_is_one_for_every_company(acme):
    from findata.transform.ai.providers import AiSettings

    upload(acme)
    store_of(acme).ai_settings = AiSettings(provider="anthropic", api_key="k", model="m")
    pick(acme, "globex")
    request = RequestFactory().get("/")
    request.session = acme.session
    assert registry.ai_settings_for(request).model == "m"  # Globex has no tables yet
    upload(acme, "customers.csv", CUSTOMERS)
    store_of(acme).forget_ai()
    pick(acme, "acme")
    assert store_of(acme).ai_settings is None  # forgotten everywhere


def test_a_run_without_scope_also_keeps_the_own_tables(client):
    upload(client)
    open_run(client)
    assert table_names(client) == ["Bank"]
    client.post("/transform/host/cancel/")
    assert table_names(client) == ["sales"]


@COMPANY_TRANSFORM
def test_logging_out_clears_every_space(acme):
    upload(acme)
    pick(acme, "globex")
    upload(acme, "customers.csv", CUSTOMERS)
    open_run(acme)
    session = SessionStore(session_key=acme.session.session_key)
    request = RequestFactory().get("/")
    request.session = session
    before = len(registry)
    registry.forget_on_logout(None, request, None)
    assert len(registry) == before - 3
    keys = list(session.keys())  # a session has no __iter__
    assert not [key for key in keys if key.startswith("transform_data_store")]
