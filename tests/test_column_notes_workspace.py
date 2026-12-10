"""Phase 22 step 1: column descriptions in saved workspaces (kept, copied by + New version,
kept through Update data / Undo, read-only refused) and filled from company data."""

import pytest

from findata.models import Workspace
from findata.transform.state import registry
from tests.conftest import col, define, sql
from tests.test_workspaces import HX, browser, new_workspace, store, upload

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


@pytest.fixture
def bob():
    return browser("bob")


def describe(client, space, column="Invoice", note="Invoice number", table="sales"):
    return client.post(
        f"/transform/columns/note/?space={space}",
        {"table": table, "column": column, "note": note},
        **HX,
    )


def test_a_description_is_saved_with_the_workspace(alice):
    space = new_workspace(alice)
    upload(alice, space)
    assert "Saved ✓" in describe(alice, space).content.decode()
    version = Workspace.objects.get().current
    assert version.state["recipe"]["column_notes"] == {"sales": {"Invoice": "Invoice number"}}
    registry.discard_all()  # the server forgot it: open again from the saved copy
    page = alice.get(f"/transform/?space={space}&tab=columns&table=sales").content.decode()
    assert "Invoice number</textarea>" in page


def test_a_new_version_keeps_the_descriptions(alice):
    space = new_workspace(alice)
    upload(alice, space)
    describe(alice, space)
    workspace = Workspace.objects.get()
    response = alice.post(f"/findata/workspaces/{workspace.pk}/versions/new/", {"name": "April"})
    assert response.status_code == 302, response.content
    newest = Workspace.objects.get().current
    assert newest.name == "April"
    assert newest.state["recipe"]["column_notes"] == {"sales": {"Invoice": "Invoice number"}}


def test_a_read_only_user_cannot_change_a_description(alice, bob):
    space = new_workspace(alice)
    upload(alice, space)
    describe(alice, space)
    page = bob.get(f"/transform/?space={space}&tab=columns&table=sales").content.decode()
    assert "Invoice number</textarea>" in page and "disabled" in page
    describe(bob, space, note="Changed by Bob")
    saved = Workspace.objects.get().current.state["recipe"]["column_notes"]
    assert saved == {"sales": {"Invoice": "Invoice number"}}


# ---------- company data fills the empty boxes ----------


@pytest.fixture
def customers_dataset(db):
    dataset = define(
        "acme",
        {
            "name": "Customers",
            "kind": "master",
            "description": "",
            "columns": [
                col("Customer ID", is_key=True, help_text="Our code for the customer"),
                col("City"),
            ],
        },
    )
    sql("INSERT INTO co_acme.customers (customer_id, city) VALUES ('C1','Pune')")
    return dataset


def test_company_data_fills_its_descriptions(alice, customers_dataset):
    space = new_workspace(alice)
    alice.post(f"/transform/source/company/load/?space={space}", {"datasets": ["Customers"]})
    work = store(alice, space)
    assert work.column_notes == {"Customers": {"Customer ID": "Our code for the customer"}}
    saved = Workspace.objects.get().current.state["recipe"]["column_notes"]
    assert saved == {"Customers": {"Customer ID": "Our code for the customer"}}


def test_company_data_never_overwrites_typed_text(alice, customers_dataset):
    space = new_workspace(alice)
    alice.post(f"/transform/source/company/load/?space={space}", {"datasets": ["Customers"]})
    describe(alice, space, column="Customer ID", note="Typed by me", table="Customers")
    alice.post(f"/transform/source/company/load/?space={space}", {"datasets": ["Customers"]})
    assert store(alice, space).column_notes["Customers"]["Customer ID"] == "Typed by me"
