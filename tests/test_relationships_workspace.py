"""Phase 22 step 2: relationships in saved workspaces (kept, copied by + New version,
read-only refused) and added from company data's own links."""

import pytest

from findata.models import Workspace
from findata.transform.state import registry
from tests.conftest import col, define, sql
from tests.test_workspaces import browser, new_workspace, store, upload

pytestmark = pytest.mark.django_db

SAME_TABLE = {
    "parent_table": "sales",
    "parent_column": "Invoice",
    "child_table": "sales",
    "child_column": "Customer",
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


@pytest.fixture
def alice():
    return browser("alice")


@pytest.fixture
def bob():
    return browser("bob")


def link(client, space, wanted=None):
    return client.post(f"/transform/relationships/add/?space={space}", wanted or SAME_TABLE)


def saved_links():
    return Workspace.objects.get().current.state["recipe"].get("relationships", [])


def test_a_relationship_is_saved_with_the_workspace_and_comes_back(alice):
    space = new_workspace(alice)
    upload(alice, space)
    columns = list(store(alice, space).table("sales").frame.columns)
    wanted = {**SAME_TABLE, "parent_column": columns[0], "child_column": columns[1]}
    link(alice, space, wanted)
    assert saved_links() == [wanted]
    registry.discard_all()  # the server forgot it: open again from the saved copy
    page = alice.get(f"/transform/?space={space}&tab=links").content.decode()
    assert f'sales.<span class="text-primary">{columns[1]}</span>' in page


def test_a_new_version_keeps_the_relationships(alice):
    space = new_workspace(alice)
    upload(alice, space)
    columns = list(store(alice, space).table("sales").frame.columns)
    wanted = {**SAME_TABLE, "parent_column": columns[0], "child_column": columns[1]}
    link(alice, space, wanted)
    workspace = Workspace.objects.get()
    alice.post(f"/findata/workspaces/{workspace.pk}/versions/new/", {"name": "April"})
    assert Workspace.objects.get().current.name == "April"
    assert saved_links() == [wanted]


def test_a_read_only_user_cannot_add_or_remove(alice, bob):
    space = new_workspace(alice)
    upload(alice, space)
    columns = list(store(alice, space).table("sales").frame.columns)
    wanted = {**SAME_TABLE, "parent_column": columns[0], "child_column": columns[1]}
    link(alice, space, wanted)
    page = bob.get(f"/transform/?space={space}&tab=links").content.decode()
    assert "read-only" in page and "+ Add relationship" not in page and "✕ Remove" not in page
    bob.post(f"/transform/relationships/remove/?space={space}", wanted)
    link(bob, space, {**wanted, "child_column": columns[2]})
    assert saved_links() == [wanted]


# ---------- company data adds its own links ----------


@pytest.fixture
def linked_datasets(db):
    customers = define(
        "acme",
        {
            "name": "Customers",
            "kind": "master",
            "description": "",
            "columns": [col("Customer ID", is_key=True), col("City")],
        },
    )
    define(
        "acme",
        {
            "name": "Orders",
            "kind": "master",
            "description": "",
            "columns": [col("Order No", is_key=True), col("Customer", references=customers.id)],
        },
    )
    sql("INSERT INTO co_acme.customers (customer_id, city) VALUES ('C1','Pune')")
    sql("INSERT INTO co_acme.orders (order_no, customer) VALUES ('O1','C1'), ('O2', NULL)")


COMPANY_LINK = {
    "parent_table": "Customers",
    "parent_column": "Customer ID",
    "child_table": "Orders",
    "child_column": "Customer",
}


def test_company_links_are_added_when_both_tables_are_loaded(alice, linked_datasets):
    space = new_workspace(alice)
    company = f"/transform/source/company/load/?space={space}"
    alice.post(company, {"datasets": ["Orders"]})
    assert store(alice, space).relationships == []  # the parent isn't here yet
    alice.post(company, {"datasets": ["Customers"]})
    assert store(alice, space).relationships == [COMPANY_LINK]
    assert saved_links() == [COMPANY_LINK]
    page = alice.get(f"/transform/?space={space}&tab=links").content.decode()
    assert "✓ Every child row has a parent" in page  # O2 has none: blank is fine


def test_a_removed_company_link_stays_removed(alice, linked_datasets):
    space = new_workspace(alice)
    company = f"/transform/source/company/load/?space={space}"
    alice.post(company, {"datasets": ["Customers", "Orders"]})
    alice.post(f"/transform/relationships/remove/?space={space}", COMPANY_LINK)
    alice.get(f"/transform/?space={space}&tab=links")
    assert store(alice, space).relationships == []
    assert saved_links() == []


def test_a_dataset_loaded_again_under_a_new_name_gets_its_links(alice, linked_datasets):
    space = new_workspace(alice)
    company = f"/transform/source/company/load/?space={space}"
    alice.post(company, {"datasets": ["Customers", "Orders"]})
    alice.post(company, {"datasets": ["Customers"], "as_name": "Customers_2"})
    assert {**COMPANY_LINK, "parent_table": "Customers_2"} in store(alice, space).relationships
