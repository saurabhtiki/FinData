"""Reading from databases: SQLite files, the safety checks and the plain-words refusals."""

import sqlite3

import pytest

from findata.core import databases
from findata.core.databases import Limits, Server, check_select, check_server, open_sqlite
from findata.core.loading import UploadRejected


@pytest.fixture
def shop(tmp_path):
    path = tmp_path / "shop.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        "CREATE TABLE ledgers (code TEXT, name TEXT, opening REAL);"
        "INSERT INTO ledgers VALUES ('A1', 'Cash', 1500.5), ('A2', 'Bank', NULL);"
        "CREATE VIEW big AS SELECT * FROM ledgers WHERE opening > 1000;"
    )
    connection.commit()
    connection.close()
    return path


def server(**changes) -> Server:
    values = {"kind": "postgres", "host": "erp.local", "port": 5432, "database": "erp"}
    return Server(**({"user": "report", "password": "secret"} | values | changes))


# ---------- SQLite files ----------


def test_sqlite_tables_and_raw_rows(shop):
    with open_sqlite(shop, Limits()) as reader:
        tables = reader.tables()
        assert [(t.name, t.kind, t.row_count) for t in tables] == [
            ("ledgers", "table", 2),
            ("big", "view", 1),
        ]
        assert tables[0].columns == ["code", "name", "opening"]
        headers, rows = reader.rows(tables[0].select)
        assert headers == ["code", "name", "opening"]
        assert list(rows) == [("A1", "Cash", 1500.5), ("A2", "Bank", None)]


def test_sqlite_is_read_only(shop):
    with open_sqlite(shop, Limits()) as reader, pytest.raises(UploadRejected, match="Only reading"):
        reader.rows("DELETE FROM ledgers RETURNING code")


def test_sqlite_row_limit(shop):
    with open_sqlite(shop, Limits(max_rows=1)) as reader:
        _, rows = reader.rows("SELECT * FROM ledgers")
        with pytest.raises(UploadRejected, match="more than 1 rows"):
            list(rows)


def test_sqlite_time_limit(shop):
    endless = (
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT count(*) FROM n"
    )
    with (
        open_sqlite(shop, Limits(query_seconds=0)) as reader,
        pytest.raises(UploadRejected, match="longer than 0 seconds"),
    ):
        _, rows = reader.rows(endless)
        list(rows)


def test_slow_reader_is_not_stopped(shop, monkeypatch):
    """Time spent between fetches (e.g. converting rows) doesn't count as query time."""
    monkeypatch.setattr(databases, "FETCH_ROWS", 1)  # one row per fetch
    with open_sqlite(shop, Limits(query_seconds=1)) as reader:
        _, rows = reader.rows("SELECT * FROM ledgers")
        first = next(rows)
        reader.deadline = 0.0  # as if the caller took long; the next fetch starts a new clock
        assert [first, *rows] == [("A1", "Cash", 1500.5), ("A2", "Bank", None)]


def test_repeated_column_names_refused(shop):
    with open_sqlite(shop, Limits()) as reader, pytest.raises(UploadRejected, match="both called"):
        reader.rows("SELECT code, name AS CODE FROM ledgers")


def test_bad_query_message(shop):
    with open_sqlite(shop, Limits()) as reader, pytest.raises(UploadRejected, match="no such"):
        reader.rows("SELECT * FROM missing")


def test_not_a_sqlite_file(tmp_path):
    path = tmp_path / "fake.db"
    path.write_bytes(b"code,name\nA1,Cash\n")
    with pytest.raises(UploadRejected, match="not a SQLite"), open_sqlite(path, Limits()):
        pass


def test_values_keep_their_type(tmp_path):
    path = tmp_path / "types.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE t (n INTEGER, d TEXT)")
    connection.execute("INSERT INTO t VALUES (12, '2026-04-01')")
    connection.commit()
    connection.close()
    with open_sqlite(path, Limits()) as reader:
        _, rows = reader.rows("SELECT * FROM t")
        assert list(rows) == [(12, "2026-04-01")]


FINDB = """
CREATE TABLE parties (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE sales (no TEXT PRIMARY KEY, party_id INTEGER REFERENCES parties (id), day TEXT,
                    party_again INTEGER REFERENCES parties);
CREATE TABLE lines (sale_no TEXT, line INTEGER, amount REAL, PRIMARY KEY (sale_no, line),
                    FOREIGN KEY (sale_no) REFERENCES sales (no));
CREATE TABLE accounts (code TEXT PRIMARY KEY, parent TEXT REFERENCES accounts (code));
CREATE TABLE notes (body TEXT);
CREATE VIEW party_names AS SELECT name FROM parties;
"""


def test_sqlite_keys_and_links(tmp_path):
    path = tmp_path / "findb.db"
    connection = sqlite3.connect(path)
    connection.executescript(FINDB)
    connection.close()
    with open_sqlite(path, Limits()) as reader:
        tables = {table.name: table for table in reader.tables()}
    assert tables["parties"].primary_key == ["id"]
    assert tables["lines"].primary_key == ["sale_no", "line"]
    assert tables["notes"].primary_key == []
    assert tables["party_names"].primary_key == [] and tables["party_names"].links == []
    links = {tuple(link.columns): link for link in tables["sales"].links}
    assert (links[("party_id",)].target, links[("party_id",)].target_columns) == ("parties", ["id"])
    assert links[("party_again",)].target_columns == []  # no column named: the target's key
    assert [(link.columns, link.target) for link in tables["lines"].links] == [
        (["sale_no"], "sales")
    ]
    assert tables["accounts"].links[0].target == "accounts"  # a link to itself


def test_load_rows_guesses_types(workspace):
    from datetime import date
    from decimal import Decimal

    from findata.core.loading import load_rows

    rows = [("A1", Decimal("10.50"), date(2026, 4, 1), 3), ("A2", None, date(2026, 4, 2), 4)]
    dataset = load_rows(workspace, "sales", "findb › sales", ["no", "amount", "day", "qty"], rows)
    kinds = {column.name: column.kind for column in dataset.columns}
    assert kinds == {"no": "text", "amount": "number", "day": "date", "qty": "integer"}
    assert dataset.row_count == 2
    with pytest.raises(UploadRejected, match="no data rows"):
        load_rows(workspace, "empty", "findb › empty", ["no"], [])


# ---------- queries and servers ----------


@pytest.mark.parametrize(
    "query",
    ["SELECT 1", "  with x AS (SELECT 1) SELECT * FROM x;", "/* note */ (SELECT 1)"],
)
def test_select_allowed(query):
    assert check_select(query)


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("", "Write a query"),
        ("DELETE FROM ledgers", "Only a SELECT"),
        ("SELECT 1; DROP TABLE x", "one query only"),
    ],
)
def test_select_refused(query, message):
    with pytest.raises(UploadRejected, match=message):
        check_select(query)


def test_server_switched_off():
    with pytest.raises(UploadRejected, match="switched off"):
        check_server(server(), Limits(allow_servers=False))


def test_server_not_in_allowed_hosts():
    with pytest.raises(UploadRejected, match="not on this site's list"):
        check_server(server(), Limits(allowed_hosts=("192.168.1.20",)))
    check_server(server(host="ERP.local"), Limits(allowed_hosts=("erp.local",)))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"host": "/var/run/postgresql"}, "host name or IP"),
        ({"host": "a,b"}, "host name or IP"),
        ({"port": 0}, "port must be"),
        ({"database": ""}, "database name"),
        ({"kind": "oracle"}, "PostgreSQL or MySQL"),
    ],
)
def test_server_fields(changes, message):
    with pytest.raises(UploadRejected, match=message):
        check_server(server(**changes), Limits())


def test_password_required_and_hidden():
    assert "secret" not in repr(server())
    with (
        pytest.raises(UploadRejected, match="password"),
        databases.reading(server(password=""), Limits()),
    ):
        pass


def test_driver_missing(monkeypatch):
    def missing(self):
        raise ImportError("No module named pymysql")

    monkeypatch.setattr(databases.MySql, "load", missing)
    with (
        pytest.raises(UploadRejected, match=r"data-core\[mysql\]"),
        databases.reading(server(kind="mysql", port=3306), Limits()),
    ):
        pass


def test_nothing_answers():
    """A closed port: a plain-words message, not a crash (needs psycopg installed)."""
    pytest.importorskip("psycopg")
    with (
        pytest.raises(UploadRejected, match="Nothing answered|did not answer|could not be"),
        databases.reading(server(host="127.0.0.1", port=1), Limits(connect_seconds=2)),
    ):
        pass


def test_postgres_messages():
    psycopg = pytest.importorskip("psycopg")
    dialect = databases.Postgres()
    dialect.load()
    limits = Limits(query_seconds=60)
    assert "60 seconds" in dialect.message(psycopg.errors.QueryCanceled(), server(), limits)
    assert "Only reading" in dialect.message(
        psycopg.errors.ReadOnlySqlTransaction(), server(), limits
    )
    wrong = psycopg.OperationalError('password authentication failed for user "report"')
    assert dialect.message(wrong, server(), limits) == "The user name or password is wrong."


def test_mysql_messages():
    dialect = databases.MySql()
    limits = Limits()
    error = Exception(1045, "Access denied")
    assert dialect.message(error, server(), limits) == "The user name or password is wrong."
    assert "erp" in dialect.message(Exception(1049, "Unknown database"), server(), limits)
