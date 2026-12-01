"""Phase 8: new datasets from a database (a SQLite file or a saved server), with their links."""

import html
import json
import sqlite3

import pytest
from django.conf import settings as django_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection as django_connection

from findata import db_define
from findata.models import Dataset, DbConnection

from .conftest import sql

pytestmark = pytest.mark.django_db

FINDB = """
CREATE TABLE parties (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE items (code TEXT PRIMARY KEY, title TEXT);
CREATE TABLE sales (no TEXT PRIMARY KEY, party_id INTEGER REFERENCES parties (id),
                    day TEXT, region_id INTEGER REFERENCES regions (id));
CREATE TABLE sales_lines (sale_no TEXT REFERENCES sales (no), line INTEGER,
                          item_code TEXT REFERENCES items (code), amount REAL,
                          PRIMARY KEY (sale_no, line));
CREATE TABLE accounts (code TEXT PRIMARY KEY, parent TEXT REFERENCES accounts (code));
CREATE TABLE regions (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE notes (body TEXT);
INSERT INTO parties VALUES (1, 'Asha Traders'), (2, 'Bharat Stores');
INSERT INTO items VALUES ('I-01', 'Rice'), ('I-02', 'Dal');
INSERT INTO sales VALUES ('S1', 1, '2026-04-01', NULL), ('S2', 2, '2026-04-02', NULL);
INSERT INTO sales_lines VALUES ('S1', 1, 'I-01', 100.5), ('S1', 2, 'I-02', 20), ('S2', 1, 'I-01', 7);
INSERT INTO accounts VALUES ('A', NULL), ('A1', 'A');
INSERT INTO notes VALUES ('hello'), ('hello');
"""
EVERYTHING = ["parties", "items", "sales", "sales_lines", "accounts"]


@pytest.fixture(autouse=True)
def upload_folder(settings, tmp_path):
    settings.FINDATA = {
        **settings.FINDATA,
        "UPLOAD_DIR": str(tmp_path / "uploads"),
        "ALLOW_DB_CONNECT": True,
        "DB_ALLOWED_HOSTS": [],
    }


def findb(tmp_path) -> bytes:
    path = tmp_path / "findb.db"
    connection = sqlite3.connect(path)
    connection.executescript(FINDB)
    connection.close()
    return path.read_bytes()


def page_text(response) -> str:
    return html.unescape(response.content.decode())


def send_file(client, tmp_path):
    return client.post(
        "/findata/new/database/file/", {"file": SimpleUploadedFile("findb.db", findb(tmp_path))}
    )


def review(client, tables, follow=False, **form):
    data = {"source": "file", "tables": tables} | form
    return client.post("/findata/new/database/review/", data, follow=follow)


def create(client, guesses, **form):
    token = (client.session.get("findata_new_db_file") or {}).get("token", "")
    data = {"source": "file", "file_token": token, "guesses": json.dumps(guesses)} | form
    return client.post("/findata/new/database/create/", data)


def by_source(response) -> dict:
    return {guess["source"]: guess for guess in response.context["guesses_json"]}


def column(guess, name) -> dict:
    return next(item for item in guess["columns"] if item["name"] == name)


# ---------- SQLite file ----------


def test_sqlite_file_to_linked_datasets(acme, tmp_path):
    response = send_file(acme, tmp_path)
    assert response.url == "/findata/new/database/pick/"
    page = acme.get(response.url)
    ticks = {item["name"]: item for item in page.context["tables"]}
    assert ticks["sales"]["links_to"] == ["parties", "regions"]
    assert ticks["sales_lines"]["key"] == "sale_no + line"

    response = review(acme, EVERYTHING)
    assert response.status_code == 200, response
    guesses = by_source(response)
    sales, lines = guesses["sales"], guesses["sales_lines"]
    assert column(sales, "party_id")["link_to"] == "parties"
    assert column(sales, "party_id")["data_type"] == "integer"
    assert column(sales, "no")["is_key"]
    assert "primary key" in sales["key_note"]
    assert not column(sales, "region_id").get("link_to")
    assert any("regions, which wasn't ticked" in note for note in sales["notes"])
    assert column(lines, "sale_no")["link_to"] == "sales"
    assert column(lines, "item_code")["link_to"] == "items"
    assert [item["name"] for item in lines["columns"] if item["is_key"]] == ["sale_no", "line"]
    assert any("same dataset" in note for note in guesses["accounts"]["notes"])
    kinds = {source: guess["kind"] for source, guess in guesses.items()}
    assert kinds == {
        "parties": "master",
        "items": "master",
        "sales": "transaction",
        "sales_lines": "transaction",  # no date, but the lines of a sale
        "accounts": "master",
    }

    response = create(acme, list(guesses.values()))
    assert response.url == "/findata/"
    created = {d.table_name: d for d in Dataset.objects.filter(company_key="acme")}
    assert set(created) == {"parties", "items", "sales", "sales_lines", "accounts"}
    party = created["sales"].columns.get(name="party_id")
    assert party.references_id == created["parties"].id
    # real database links, and no rows copied
    links = sql(
        "SELECT conrelid::regclass::text, confrelid::regclass::text FROM pg_constraint "
        "WHERE contype = 'f' AND connamespace = 'co_acme'::regnamespace ORDER BY 1, 2"
    )
    assert links == [
        ("co_acme.sales", "co_acme.parties"),
        ("co_acme.sales_lines", "co_acme.items"),
        ("co_acme.sales_lines", "co_acme.sales"),
    ]
    assert sql("SELECT count(*) FROM co_acme.parties") == [(0,)]
    assert created["sales"].remembered_source == {
        "kind": "sqlite",
        "connection": None,
        "table": "sales",
        "select": "",
    }
    assert "findb.db" in created["sales"].description
    assert "new_db_file" not in acme.session  # the file is gone after Create
    assert not list((tmp_path / "uploads").glob("new_*.db"))


def test_review_names_and_kinds_can_be_changed(acme, tmp_path):
    send_file(acme, tmp_path)
    guesses = by_source(review(acme, ["parties", "sales"]))
    guesses["parties"]["name"] = "Customers"
    guesses["sales"]["kind"] = "master"
    create(acme, list(guesses.values()))
    customers = Dataset.objects.get(company_key="acme", name="Customers")
    sales = Dataset.objects.get(company_key="acme", name="Sales")
    assert sales.kind == "master"
    assert sales.columns.get(name="party_id").references_id == customers.id


def test_a_name_clash_creates_nothing(acme, chart, tmp_path):
    send_file(acme, tmp_path)
    guesses = by_source(review(acme, ["parties", "sales"]))
    guesses["sales"]["name"] = "Chart of Accounts"
    response = create(acme, list(guesses.values()))
    assert response.status_code == 400
    assert any("already has a dataset called" in text for text in response.context["problems"])
    assert set(Dataset.objects.values_list("name", flat=True)) == {"Chart of Accounts"}


def test_two_tables_with_one_name(acme, tmp_path):
    send_file(acme, tmp_path)
    guesses = by_source(review(acme, ["parties", "items"]))
    guesses["items"]["name"] = "Parties"
    response = create(acme, list(guesses.values()))
    assert any("same name as Parties" in text for text in response.context["problems"])
    assert not Dataset.objects.exists()


def test_no_primary_key_gets_a_suggested_one_and_empty_table_is_text(acme, tmp_path):
    send_file(acme, tmp_path)
    guesses = by_source(review(acme, ["notes", "regions"]))
    notes = guesses["notes"]
    assert "No column" in notes["key_note"]  # 'hello' twice: nothing unique
    regions = guesses["regions"]  # no rows
    assert regions["row_count"] == 0
    assert [item["data_type"] for item in regions["columns"]] == ["text", "text"]
    assert column(regions, "id")["is_key"]
    assert any("no rows" in note for note in regions["notes"])


def test_nothing_ticked(acme, tmp_path):
    send_file(acme, tmp_path)
    response = review(acme, [], follow=True)
    assert "Tick at least one table." in page_text(response)


def test_not_a_sqlite_file(acme):
    response = acme.post(
        "/findata/new/database/file/", {"file": SimpleUploadedFile("findb.db", b"a,b\n1,2\n")}
    )
    response = acme.get(response.url, follow=True)
    assert "not a SQLite database" in page_text(response)


def test_a_keyless_table_is_created_once_a_key_is_ticked(acme, tmp_path):
    send_file(acme, tmp_path)
    notes = by_source(review(acme, ["notes"]))["notes"]
    response = create(acme, [notes])
    assert response.status_code == 400  # no key yet: the review page says so
    assert any("Tick Key" in text for text in response.context["problems"])
    column(notes, "body")["is_key"] = True
    assert create(acme, [notes]).url == "/findata/"
    assert Dataset.objects.get(name="Notes").key_columns()[0].name == "body"


def test_broken_posted_tables_are_explained_not_crashed(acme, tmp_path):
    send_file(acme, tmp_path)
    no_source = [{"name": "X", "kind": "master", "columns": [{"label": "A", "is_key": True}]}]
    for guesses in (no_source, [{"source": "x", "columns": "oops"}], "not json"):
        data = guesses if isinstance(guesses, str) else json.dumps(guesses)
        response = acme.post(
            "/findata/new/database/create/",
            {
                "source": "file",
                "guesses": data,
                "file_token": acme.session["findata_new_db_file"]["token"],
            },
        )
        assert response.status_code == 400
        assert "Tick at least one table." in response.context["problems"]
    assert not Dataset.objects.exists()


def test_a_newer_file_in_another_tab_is_not_mixed_up(acme, tmp_path):
    send_file(acme, tmp_path)
    page = review(acme, ["parties"])
    old_token = page.context["file_token"]
    (tmp_path / "tab2").mkdir()
    send_file(acme, tmp_path / "tab2")  # tab 2: another upload
    response = create(acme, page.context["guesses_json"], file_token=old_token)
    assert response.status_code == 302
    assert not Dataset.objects.exists()


def test_create_from_a_server_needs_servers_switched_on(acme, settings):
    settings.FINDATA = {**settings.FINDATA, "ALLOW_DB_CONNECT": False}
    response = acme.post(
        "/findata/new/database/create/", {"source": "server", "connection": "1", "guesses": "[]"}
    )
    assert response.status_code == 403
    assert not Dataset.objects.exists()


def test_links_in_a_circle_are_refused():
    guesses = [
        {"source": "a", "name": "A", "columns": [{"link_to": "b"}]},
        {"source": "b", "name": "B", "columns": [{"link_to": "a"}]},
    ]
    with pytest.raises(db_define.DefineProblems, match="circle"):
        db_define._in_order(guesses)


# ---------- a live server (this test database itself) ----------


@pytest.mark.django_db(transaction=True)
def test_server_tables_to_linked_datasets(acme):
    database = django_settings.DATABASES["default"]
    server = DbConnection.objects.create(
        company_key="acme",
        name="findb",
        host=database["HOST"] or "localhost",
        port=int(database["PORT"] or 5432),
        database=database["NAME"],
        user=database["USER"],
    )
    with django_connection.cursor() as cursor:
        cursor.execute(
            "CREATE SCHEMA findb_src;"
            "CREATE TABLE findb_src.parties (id integer PRIMARY KEY, name text);"
            "CREATE TABLE findb_src.sales (no text PRIMARY KEY, "
            "party_id integer REFERENCES findb_src.parties (id), amount numeric(12, 2));"
            "INSERT INTO findb_src.parties VALUES (1, 'Asha');"
            "INSERT INTO findb_src.sales VALUES ('S1', 1, 10.50);"
        )
    try:
        form = {"connection": server.id, "password": database["PASSWORD"]}
        response = acme.post("/findata/new/database/tables/", form)
        assert "findb_src.sales" in page_text(response)
        assert "links to findb_src.parties" in page_text(response)
        tables = ["findb_src.parties", "findb_src.sales"]
        response = acme.post(
            "/findata/new/database/review/", form | {"source": "server", "tables": tables}
        )
        assert response.status_code == 200, page_text(response)[:2000]
        guesses = by_source(response)
        assert column(guesses["findb_src.sales"], "party_id")["link_to"] == "findb_src.parties"
        assert "password" not in json.dumps(guesses)
        response = create(acme, list(guesses.values()), source="server", connection=server.id)
        assert response.url == "/findata/", response
        sales = Dataset.objects.get(company_key="acme", table_name="sales")
        assert sales.remembered_source == {
            "kind": "server",
            "connection": server.id,
            "table": "findb_src.sales",
            "select": "",
        }
        parties = Dataset.objects.get(company_key="acme", table_name="parties")
        assert sales.columns.get(name="party_id").references_id == parties.id
    finally:
        with django_connection.cursor() as cursor:
            cursor.execute(
                "DROP SCHEMA findb_src CASCADE;"
                "DROP TABLE IF EXISTS co_acme.sales, co_acme.parties CASCADE;"
            )
