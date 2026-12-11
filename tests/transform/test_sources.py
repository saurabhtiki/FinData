"""Adding data from a database (SQLite file or live server) and from a web API."""

import contextlib
import json
import sqlite3

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from findata.core.api_fetch import ApiFailed
from findata.core.databases import Table
from findata.transform import state
from findata.transform.state import PENDING_MINUTES

from .conftest import SALES, csv_file, store_of

pytestmark = pytest.mark.django_db

HX = {"HTTP_HX_REQUEST": "true"}
PASSWORD = "s3cret-Pa55"


@pytest.fixture
def shop_db(tmp_path) -> bytes:
    """A small SQLite database: orders (3 rows) and customers (2 rows)."""
    path = tmp_path / "shop.sqlite"
    with contextlib.closing(sqlite3.connect(path)) as connection:
        connection.executescript(
            """
            CREATE TABLE customers (id TEXT PRIMARY KEY, name TEXT, city TEXT);
            INSERT INTO customers VALUES ('C1', 'Asha', 'Pune'), ('C2', 'Ravi', 'Chennai');
            CREATE TABLE orders (invoice TEXT, customer_id TEXT, sales REAL, year INTEGER);
            INSERT INTO orders VALUES ('A', 'C1', 100, 2025), ('B', 'C2', 250, 2025),
                                      ('C', 'C1', 75, 2024);
            """
        )
        connection.commit()
    return path.read_bytes()


def sqlite_upload(data: bytes, name: str = "shop.sqlite") -> SimpleUploadedFile:
    return SimpleUploadedFile(name, data, content_type="application/octet-stream")


def connect_sqlite(client, data: bytes):
    return client.post(
        "/transform/source/db/connect/",
        {"mode": "sqlite", "file": sqlite_upload(data)},
        **HX,
    )


def load(client, tables=(), query="", source_id=None):
    if source_id is None:
        pending = store_of(client).pending
        source_id = pending.source_id if pending else ""
    form = {"tables": list(tables), "query": query, "source_id": source_id}
    return client.post("/transform/source/db/load/", form, **HX)


# ---------- SQLite file ----------


def test_sqlite_lists_tables_with_row_counts(client, shop_db):
    page = connect_sqlite(client, shop_db).content.decode()
    assert "Connected to shop.sqlite" in page
    assert 'value="orders"' in page and 'value="customers"' in page
    assert "3 rows" in page and "2 rows" in page


def test_sqlite_ticked_tables_load(client, shop_db):
    connect_sqlite(client, shop_db)
    response = load(client, ["orders", "customers"])
    assert response.status_code == 204
    assert response["HX-Redirect"].endswith("?table=customers")
    store = store_of(client)
    assert set(store.uploads) == {"orders", "customers"}
    assert store.uploads["orders"].frame["sales"].tolist() == [100, 250, 75]
    assert store.uploads["orders"].source_label == "sql: shop.sqlite - orders"
    assert store.pending is None  # the file is dropped once loaded
    page = client.get("/transform/").content.decode()
    assert "shop.sqlite: loaded as orders, customers (5 rows)." in page
    assert "🗄️" in page


def test_sqlite_query_loads_as_a_table_called_query(client, shop_db):
    connect_sqlite(client, shop_db)
    load(client, query="SELECT invoice, sales FROM orders WHERE year = 2025")
    frame = store_of(client).uploads["query"].frame
    assert frame["invoice"].tolist() == ["A", "B"]


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("DELETE FROM orders", "SELECT"),
        ("SELECT 1; SELECT 2", "one query only"),
    ],
)
def test_sqlite_unsafe_query_is_refused_and_connection_kept(client, shop_db, query, message):
    connect_sqlite(client, shop_db)
    page = load(client, query=query).content.decode()
    assert message in page
    assert store_of(client).pending is not None  # fix the query and press Load again
    assert not store_of(client).uploads


def test_bad_query_loads_nothing(client, shop_db):
    """All or nothing: a ticked table isn't kept when the query after it fails."""
    connect_sqlite(client, shop_db)
    page = load(client, ["orders"], query="SELECT * FROM no_such_table").content.decode()
    assert "alert-error" in page
    assert not store_of(client).uploads


def test_nothing_ticked_says_so(client, shop_db):
    connect_sqlite(client, shop_db)
    assert "Tick at least one table" in load(client).content.decode()


def test_not_a_sqlite_file_is_refused(client):
    page = connect_sqlite(client, b"Invoice,Sales\nA,1\n").content.decode()
    assert "not a SQLite database file" in page
    assert store_of(client).pending is None


def test_load_without_connecting_says_connect_again(client, shop_db):
    connect_sqlite(client, shop_db)
    store_of(client).forget_pending()
    assert "Connect again" in load(client, ["orders"]).content.decode()


def test_connection_expires(client, shop_db, monkeypatch):
    connect_sqlite(client, shop_db)
    pending = store_of(client).pending
    monkeypatch.setattr(pending, "made_at", pending.made_at - PENDING_MINUTES * 60 - 1)
    assert store_of(client).pending is None


# ---------- live servers (mocked: no real server in tests) ----------

ORDERS = Table(
    name="sales.orders", kind="table", row_count=2, columns=["id", "amount"],
    select='SELECT * FROM "sales"."orders"',
)  # fmt: skip


class FakeReader:
    def rows(self, select):
        assert select == ORDERS.select
        return ["id", "amount"], iter([(1, 10), (2, 20)])


def server_form(**changes):
    form = {"mode": "server", "kind": "postgres", "host": "erp.local", "port": "",
            "database": "erp", "user": "report", "password": PASSWORD}  # fmt: skip
    return {**form, **changes}


@pytest.fixture
def fake_server(monkeypatch, settings):
    settings.TRANSFORM_DATA = {"DB_BLOCK_INTERNAL": False}  # erp.local isn't a real host
    seen = {}

    def fake_list(server, limits):
        seen["server"] = server
        return [ORDERS]

    @contextlib.contextmanager
    def fake_reading(server, limits):
        yield FakeReader()

    monkeypatch.setattr(state, "list_tables", fake_list)
    monkeypatch.setattr(state, "reading", fake_reading)
    return seen


def test_server_connect_and_load(client, fake_server, caplog):
    page = client.post("/transform/source/db/connect/", server_form(), **HX).content.decode()
    assert "Connected to erp on erp.local" in page
    assert fake_server["server"].port == 5432  # blank port = the usual one
    assert PASSWORD not in page
    response = load(client, ["sales.orders"])
    assert response.status_code == 204
    store = store_of(client)
    assert store.uploads["orders"].frame["amount"].tolist() == [10, 20]
    assert store.uploads["orders"].source_label == "sql: erp on erp.local - sales.orders"
    assert store.pending is None  # the password is forgotten once loaded
    assert PASSWORD not in caplog.text


def test_servers_switched_off(client, fake_server, settings):
    settings.TRANSFORM_DATA = {"DB_ALLOW_SERVERS": False}
    page = client.post("/transform/source/db/connect/", server_form(), **HX).content.decode()
    assert "switched off" in page
    assert "server" not in fake_server


def test_host_not_allowed(client, fake_server, settings):
    settings.TRANSFORM_DATA = {"DB_ALLOWED_HOSTS": ("192.168.1.20",)}
    page = client.post("/transform/source/db/connect/", server_form(), **HX).content.decode()
    assert "alert-error" in page
    assert "server" not in fake_server


def test_port_must_be_a_number(client, fake_server):
    page = client.post(
        "/transform/source/db/connect/", server_form(port="abc"), **HX
    ).content.decode()
    assert "port must be a number" in page


# ---------- web API ----------

USERS = json.dumps({"data": {"items": [{"id": 1, "name": "Asha"}, {"id": 2, "name": "Ravi"}]}})


@pytest.fixture
def fake_api(monkeypatch):
    seen = {}

    def fake_fetch(request, limits):
        seen["request"], seen["limits"] = request, limits
        return USERS.encode()

    monkeypatch.setattr(state, "fetch_json", fake_fetch)
    return seen


def fetch(client, **form):
    return client.post("/transform/source/api/fetch/", {"method": "GET", **form}, **HX)


def test_api_fetch_loads_a_table(client, fake_api):
    response = fetch(
        client, url="https://api.example.com/v1/users?key=zq9xk7", rows_at="data.items"
    )
    assert response.status_code == 204
    store = store_of(client)
    assert store.uploads["users"].frame["name"].tolist() == ["Asha", "Ravi"]
    # the ?key=… part never reaches the label (it may hold a key)
    assert store.uploads["users"].source_label == "api: api.example.com/v1/users - data.items"
    assert fake_api["limits"].block_internal is True
    page = client.get("/transform/").content.decode()
    assert "🌐" in page and "zq9xk7" not in page


def test_api_failure_is_shown(client, monkeypatch):
    def failing(request, limits):
        raise ApiFailed("The API replied 401 (the key is wrong or missing).")

    monkeypatch.setattr(state, "fetch_json", failing)
    page = fetch(client, url="https://api.example.com/x").content.decode()
    assert "replied 401" in page
    assert not store_of(client).uploads


def test_api_localhost_blocked_by_default(client):
    page = fetch(client, url="http://localhost:8000/secret").content.decode()
    assert "not allowed" in page


@override_settings(TRANSFORM_DATA={"SOURCES": ("file", "sql")})
def test_api_switched_off(client, fake_api):
    page = fetch(client, url="https://api.example.com/x").content.decode()
    assert "switched off" in page
    assert "request" not in fake_api


# ---------- the page and recipes ----------


def test_all_sources_show_as_cards_by_default(client):
    page = client.get("/transform/").content.decode()
    assert "Where is your data? Pick one:" in page
    assert page.count('role="radio"') == 3
    assert ">Database</span>" in page and ">Web API</span>" in page


@override_settings(TRANSFORM_DATA={"SOURCES": ("file",)})
def test_files_only_hides_the_tabs(client):
    page = client.get("/transform/").content.decode()
    assert "Database" not in page and "Web API" not in page
    assert 'name="files"' in page


def test_recipe_on_database_and_api_tables(client, shop_db, fake_api):
    connect_sqlite(client, shop_db)
    load(client, ["orders"])
    fetch(client, url="https://api.example.com/v1/users", rows_at="data.items")
    client.post(
        "/transform/step/save/",
        {"operation": "add_calculated_column", "in_source": "orders", "p_new_column": "Double",
         "p_expression": "[sales] * 2", "p_decimals": "", "output_mode": "in_place"},
    )  # fmt: skip
    recipe = client.post("/transform/recipe/save/", {"name": "R"}).content.decode()

    client.post("/transform/start-over/")
    client.post("/transform/upload/", {"files": [csv_file("other.csv", "x\n1\n")]})
    page = client.post(
        "/transform/recipe/load/", {"recipe": csv_file("R.json", recipe)}, follow=True
    ).content.decode()
    assert "orders (from a database)" in page
    assert "users (from a web API)" in page

    connect_sqlite(client, shop_db)
    load(client, ["orders"])
    client.post("/transform/recipe/load/", {"recipe": csv_file("R.json", recipe)})
    assert store_of(client).result["orders"].frame["Double"].tolist() == [200, 500, 150]


# ---------- review fixes ----------


def test_internal_database_host_blocked_by_default(client, monkeypatch):
    called = []
    monkeypatch.setattr(state, "list_tables", lambda *args: called.append(1) or [ORDERS])
    page = client.post(
        "/transform/source/db/connect/", server_form(host="127.0.0.1"), **HX
    ).content.decode()
    assert "inside the network" in page
    assert not called


def test_internal_database_host_allowed_when_listed(client, monkeypatch, settings):
    settings.TRANSFORM_DATA = {"DB_ALLOWED_HOSTS": ("127.0.0.1",)}
    monkeypatch.setattr(state, "list_tables", lambda *args: [ORDERS])
    page = client.post(
        "/transform/source/db/connect/", server_form(host="127.0.0.1"), **HX
    ).content.decode()
    assert "Connected to erp on 127.0.0.1" in page


def test_list_from_an_older_connection_is_refused(client, shop_db, tmp_path):
    connect_sqlite(client, shop_db)
    old_id = store_of(client).pending.source_id
    connect_sqlite(client, shop_db)  # e.g. a second tab
    page = load(client, ["orders"], source_id=old_id).content.decode()
    assert "Connect again" in page
    assert not store_of(client).uploads


def test_same_table_ticked_twice_loads_once(client, shop_db):
    connect_sqlite(client, shop_db)
    load(client, ["orders", "orders"])
    assert list(store_of(client).uploads) == ["orders"]


def test_unexpected_load_error_is_shown_not_a_crash(client, shop_db, monkeypatch):
    def broken(*args):
        raise ValueError("odd value")

    monkeypatch.setattr(state, "load_rows", broken)
    connect_sqlite(client, shop_db)
    response = load(client, ["orders"])
    assert response.status_code == 200
    assert "could not be read" in response.content.decode()


def test_waiting_sqlite_file_counts_towards_memory(client, shop_db):
    connect_sqlite(client, shop_db)
    store = store_of(client)
    with_file = store.memory_used_bytes
    store.forget_pending()
    assert with_file - store.memory_used_bytes == len(shop_db)


@override_settings(TRANSFORM_DATA={"SOURCES": ("sql", "api")})
def test_without_files_the_first_tab_opens_and_uploads_are_refused(client):
    page = client.get("/transform/").content.decode()
    assert "tab: 'sql'" in page
    assert "Upload CSV" not in page
    page = client.post(
        "/transform/upload/", {"files": [csv_file("a.csv", "x\n1\n")]}, follow=True
    ).content.decode()
    assert "switched off" in page


# ---------- Phase 28: name the tables when loading ----------


def test_database_tables_and_the_query_can_be_named(client, shop_db):
    connect_sqlite(client, shop_db)
    form = {
        "tables": ["orders", "customers"],
        "query": "SELECT * FROM orders WHERE year = 2025",
        "name:orders": "Orders",
        "name:customers": "",  # blank: its own name
        "query_name": "Orders 2025",
        "source_id": store_of(client).pending.source_id,
    }
    assert client.post("/transform/source/db/load/", form, **HX).status_code == 204
    assert list(store_of(client).uploads) == ["Orders", "customers", "Orders 2025"]


def test_a_taken_database_name_loads_nothing(client, shop_db):
    client.post("/transform/upload/", {"files": [csv_file("sales.csv", SALES)]})
    connect_sqlite(client, shop_db)
    form = {
        "tables": ["orders"],
        "name:orders": "Sales",
        "source_id": store_of(client).pending.source_id,
    }
    shown = client.post("/transform/source/db/load/", form, **HX).content.decode()
    assert "already loaded" in shown and list(store_of(client).uploads) == ["sales"]
    assert store_of(client).pending is not None  # still connected


def test_an_api_table_can_be_named(client, fake_api):
    fetch(client, url="https://api.example.com/v1/users", rows_at="data.items", name="People")
    assert list(store_of(client).uploads) == ["People"]


def test_an_unnamed_table_never_takes_a_name_typed_for_another(client, shop_db):
    connect_sqlite(client, shop_db)
    form = {
        "tables": ["orders", "customers"],
        "name:customers": "orders",  # typed for the second; the first keeps its own, made free
        "source_id": store_of(client).pending.source_id,
    }
    assert client.post("/transform/source/db/load/", form, **HX).status_code == 204
    assert list(store_of(client).uploads) == ["orders_2", "orders"]
    assert list(store_of(client).uploads["orders"].frame.columns) == ["id", "name", "city"]
