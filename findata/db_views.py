"""Database screens: saved connections (staff), pulling from a server, picking a SQLite table.

The password is only ever in the POST of the request that uses it: never saved, logged or put
in the session (sensitive_post_parameters also hides it from Django's error reports)."""

import logging
import secrets
from dataclasses import replace
from pathlib import Path

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django_datatable.datatable import CHOICE, Column, RowsTable, table_response

from findata.core import conf as core_conf
from findata.core import databases
from findata.core.databases import check_server, open_sqlite
from findata.core.loading import UploadRejected

from . import company as companies
from . import conf, db_define, db_source
from . import upload as uploads
from .models import Dataset, DatasetColumn, DbConnection, Upload
from .upload_views import SQLITE_TYPES, _failed, _own_upload, _straight_to_preview, _user
from .views import _own_dataset, _page, company_required

logger = logging.getLogger(__name__)


def _own_connection(request, connection_id) -> DbConnection:
    return get_object_or_404(
        DbConnection, pk=connection_id, company_key=request.findata_company.key
    )


def _may_not_change(request, connection: DbConnection):
    """403 page unless this person may change / delete this connection (its maker or an admin,
    Phase 43), else None."""
    if companies.can_edit_connection(request, connection):
        return None
    logger.warning("%s may not change connection %s", request.user, connection.pk)
    return _page(
        request,
        "findata/message.html",
        {
            "title": "Not allowed",
            "text": f"Only the person who added “{connection.name}”, or a FinData administrator, "
            "can change or delete it. You can still use it to read data.",
        },
        status=403,
    )


def _switched_off(request):
    return _page(
        request,
        "findata/message.html",
        {
            "title": "Database servers are switched off",
            "text": "Reading from a live PostgreSQL or MySQL server is switched off on this site. "
            "The admin can turn it on with ALLOW_DB_CONNECT. SQLite files can still be uploaded.",
        },
        status=403,
    )


# ---------- saved connections (staff) ----------


@require_GET
@company_required(connections=True)
def connections(request):
    if not db_source.servers_allowed():
        return _switched_off(request)
    rows = [
        {
            "id": item.id,
            "name": item.name,
            "kind": item.kind,
            "place": item.place,
            "user": item.user,
            "used_by": ", ".join(db_source.in_use(item)),
            "can_change": companies.can_edit_connection(request, item),
        }
        for item in DbConnection.objects.filter(company_key=request.findata_company.key)
    ]
    table = RowsTable(
        request,
        rows,
        [
            Column("name", "Name"),
            Column("kind", "Kind", type=CHOICE, choices=dict(DbConnection.KIND_CHOICES)),
            Column("place", "Database"),
            Column("user", "User"),
            Column("used_by", "Used by"),
        ],
        table_id="findata-connections",
        base_url=request.path,
        default_sort=("name",),
        search_fields=("name", "place", "user", "used_by"),
        search_placeholder="Find a connection",
        noun="connections",
    )
    context = {
        "base_template": conf.get("BASE_TEMPLATE"),
        "company": request.findata_company,
        "table": table,
    }
    return table_response(
        request,
        table,
        "findata/connections.html",
        "findata/partials/connections_table.html",
        context,
    )


def _connection_from_form(
    request, existing: DbConnection | None, check_name: bool = True
) -> DbConnection:
    """The form's fields → an unsaved DbConnection. Raises UploadRejected. Test connection
    skips the name checks (the edit form sends its own, already saved name)."""
    data = request.POST
    kind = data.get("kind", DbConnection.POSTGRES)
    if kind not in DbConnection.DEFAULT_PORTS:
        raise UploadRejected("Choose PostgreSQL or MySQL.")
    port_text = data.get("port", "").strip() or str(DbConnection.DEFAULT_PORTS[kind])
    if not port_text.isdigit():
        raise UploadRejected("The port must be a number, e.g. 5432 for PostgreSQL, 3306 for MySQL.")
    connection = existing or DbConnection(company_key=request.findata_company.key)
    connection.name = " ".join(data.get("name", "").split())[:100]
    connection.kind = kind
    connection.host = data.get("host", "").strip()[:255]
    connection.port = int(port_text)
    connection.database = data.get("database", "").strip()[:128]
    connection.user = data.get("user", "").strip()[:128]
    connection.require_ssl = data.get("require_ssl") == "on"
    if check_name and not connection.name:
        raise UploadRejected("Give the connection a name, e.g. Tally server.")
    same_name = DbConnection.objects.filter(
        company_key=connection.company_key, name__iexact=connection.name
    ).exclude(pk=connection.pk)
    if check_name and same_name.exists():
        raise UploadRejected(f"There is already a connection called “{connection.name}”.")
    limits = replace(db_source.limits(), allow_servers=True)
    check_server(db_source.server_for(connection, ""), limits)
    return connection


@sensitive_post_parameters("password")
@require_http_methods(["GET", "POST"])
@company_required(connections=True)
def connection_edit(request, connection_id: int | None = None):
    if not db_source.servers_allowed():
        return _switched_off(request)
    existing = _own_connection(request, connection_id) if connection_id else None
    if existing is not None and (refused := _may_not_change(request, existing)):
        return refused
    connection = existing or DbConnection(company_key=request.findata_company.key)
    error = ""
    if request.method == "POST":
        try:
            connection = _connection_from_form(request, existing)
        except UploadRejected as problem:
            error = str(problem)
            logger.warning("Connection not saved: %s", error)
        else:
            if not connection.pk:
                connection.created_by = request.user.get_username()
            connection.save()
            logger.info("Connection %s saved for %s", connection.name, connection.company_key)
            messages.success(request, f"Saved “{connection.name}”. No password is kept.")
            return redirect("findata:connections")
    context = {
        "company": request.findata_company,
        "connection": connection,
        "kinds": DbConnection.KIND_CHOICES,
        "ports": DbConnection.DEFAULT_PORTS,
        "error": error,
    }
    return _page(request, "findata/connection_form.html", context, status=400 if error else 200)


@sensitive_post_parameters("password")
@require_POST
@company_required(connections=True)
def connection_test(request):
    """htmx: try the form's connection with the typed password; answers in plain words."""
    try:
        if not db_source.servers_allowed():
            raise UploadRejected("Database servers are switched off on this site.")
        connection = _connection_from_form(request, None, check_name=False)
        text = db_source.check_connection(connection, request.POST.get("password", ""))
        ok = True
    except (UploadRejected, uploads.UploadProblems) as problem:
        text = problem.problems[0]["text"] if hasattr(problem, "problems") else str(problem)
        logger.info("Connection test failed: %s", text)
        ok = False
    return render(request, "findata/partials/test_result.html", {"ok": ok, "text": text})


@require_http_methods(["GET", "POST"])
@company_required(connections=True)
def connection_delete(request, connection_id: int):
    connection = _own_connection(request, connection_id)
    if refused := _may_not_change(request, connection):
        return refused
    used_by = db_source.in_use(connection)
    if request.method == "POST" and used_by:
        text = f"“{connection.name}” can't be deleted: {', '.join(used_by)} use it."
        logger.warning(text)
        messages.error(request, text)
        return redirect("findata:connections")
    if request.method == "POST":
        connection.delete()  # not in use (checked above); old uploads keep its name
        logger.info("Connection %s deleted", connection.name)
        messages.success(request, f"Deleted “{connection.name}”.")
        return redirect("findata:connections")
    context = {
        "company": request.findata_company,
        "connection": connection,
        "used_by": used_by,
    }
    return _page(request, "findata/connection_delete.html", context)


# ---------- pulling from a server ----------


def _password_and_connection(request):
    """The picked saved connection and the typed password. Raises UploadProblems."""
    picked = str(request.POST.get("connection", ""))
    connection = None
    if picked.isdigit():
        connection = DbConnection.objects.filter(
            pk=int(picked), company_key=request.findata_company.key
        ).first()
    if connection is None:
        logger.warning("Pull refused: connection %r is not one of this company's", picked[:20])
        raise uploads.UploadProblems([uploads.problem("Pick one of the saved connections.")])
    return connection, request.POST.get("password", "")


@sensitive_post_parameters("password")
@require_POST
@company_required(upload=True)
def server_tables(request, pk: int):
    """htmx: the tables of the picked connection, as a pick list."""
    _own_dataset(request, pk)
    remembered = request.POST.get("table", "")
    try:
        if not db_source.servers_allowed():
            raise uploads.UploadProblems([uploads.problem("Database servers are switched off.")])
        connection, password = _password_and_connection(request)
        tables = db_source.server_tables(connection, password)
        error = ""
    except uploads.UploadProblems as problem:
        tables, error = [], problem.problems[0]["text"]
        logger.info("Listing tables failed: %s", error)
    context = {"tables": tables, "error": error, "chosen": remembered}
    return render(request, "findata/partials/table_pick.html", context)


@sensitive_post_parameters("password")
@require_POST
@company_required(upload=True)
def pull(request, pk: int):
    dataset = _own_dataset(request, pk)
    if not db_source.servers_allowed():
        return _switched_off(request)
    uploads.sweep_stale()
    try:
        as_of = uploads.picked_date(request.POST.get("as_of")) if dataset.is_snapshot else None
        connection, password = _password_and_connection(request)
        upload = db_source.pull(
            dataset,
            connection,
            password,
            request.POST.get("table", "").strip(),
            request.POST.get("own_query", ""),
            _user(request),
        )
    except uploads.UploadProblems as problem:
        text = problem.problems[0]["text"]
        logger.warning("Pull into %s refused: %s", dataset.name, text)
        messages.error(request, text)
        return redirect(reverse("findata:upload", args=[dataset.id]) + "?tab=database")
    if as_of is not None:
        upload.as_of_date = as_of
        upload.save(update_fields=["as_of_date"])
    if request.POST.get("again") == "1":
        return _straight_to_preview(upload)
    return redirect("findata:upload_map", upload.id)


# ---------- an uploaded SQLite file: pick the table ----------


@require_http_methods(["GET", "POST"])
@company_required(upload=True)
def sqlite_pick(request, upload_id: int):
    upload = _own_upload(request, upload_id)
    if upload.source_kind != Upload.SQLITE or upload.status != Upload.MAPPING:
        return redirect("findata:history", upload.dataset_id)
    dataset = upload.dataset
    remembered = (
        dataset.remembered_source if dataset.remembered_source.get("kind") == "sqlite" else {}
    )
    table = request.POST.get("table", upload.source_table or remembered.get("table", ""))
    own_query = request.POST.get("own_query", remembered.get("select", ""))
    error = ""
    try:
        tables = db_source.sqlite_tables(upload)  # an unreadable file: the problems page
    except uploads.UploadProblems as problem:
        return _failed(upload, problem.problems)
    if request.method == "POST":
        try:
            db_source.choose_sqlite_read(upload, table, own_query)
            return redirect("findata:upload_map", upload.id)
        except uploads.UploadProblems as problem:
            error = problem.problems[0]["text"]
            logger.warning("Upload %s: SQLite pick refused: %s", upload.id, error)
    context = {
        "company": request.findata_company,
        "dataset": dataset,
        "upload": upload,
        "tables": tables,
        "chosen": table,
        "own_query": own_query,
        "error": error,
    }
    return _page(request, "findata/sqlite_pick.html", context, status=400 if error else 200)


# ---------- new datasets from a database (a saved connection or a SQLite file) ----------

NEW_FILE_SESSION = "findata_new_db_file"


def _new_file(request):
    """(path, file name) of the SQLite file uploaded for new datasets, or None."""
    saved = request.session.get(NEW_FILE_SESSION) or {}
    token = str(saved.get("token", ""))
    if not token.isalnum():
        return None
    path = uploads.new_dataset_file(token)
    return (path, saved.get("name", "the file")) if path.exists() else None


def _file_token(request) -> str:
    return str((request.session.get(NEW_FILE_SESSION) or {}).get("token", ""))


def _back_to_new(request, text: str):
    logger.warning("New dataset from database refused: %s", text)
    messages.error(request, text)
    return redirect(reverse("findata:new") + "#from-database")


@require_POST
@company_required(create=True)
def new_db_file(request):
    """The SQLite file is kept until Create (or a day); next the tables are ticked."""
    upload_file = request.FILES.get("file")
    max_mb = core_conf.get("MAX_FILE_MB")
    if upload_file is None:
        return _back_to_new(request, "Choose a SQLite file first.")
    if Path(upload_file.name).suffix.lower() not in SQLITE_TYPES:
        return _back_to_new(
            request, f"{upload_file.name}: only SQLite files (.db, .sqlite, .sqlite3) work here."
        )
    if upload_file.size > max_mb * 1024 * 1024:
        return _back_to_new(request, f"{upload_file.name} is larger than the {max_mb} MB limit.")
    uploads.sweep_new_dataset_files()
    old = _new_file(request)
    if old:
        old[0].unlink(missing_ok=True)
    token = secrets.token_hex(12)
    with uploads.new_dataset_file(token).open("wb") as target:
        for chunk in upload_file.chunks():
            target.write(chunk)
    request.session[NEW_FILE_SESSION] = {"token": token, "name": upload_file.name[:255]}
    logger.info("New datasets: SQLite file %s received", upload_file.name)
    return redirect("findata:new_db_ticks")


@require_GET
@company_required(create=True)
def new_db_ticks(request):
    """Tick the tables of the uploaded SQLite file."""
    saved = _new_file(request)
    if saved is None:
        return _back_to_new(request, "The SQLite file is no longer here. Upload it again.")
    path, name = saved
    try:
        with open_sqlite(path, db_source.limits()) as reader:
            tables = reader.tables()
    except UploadRejected as error:
        path.unlink(missing_ok=True)
        request.session.pop(NEW_FILE_SESSION, None)
        return _back_to_new(request, f"{name}: {error}")
    if not tables:
        return _back_to_new(request, f"{name} has no tables.")
    context = {
        "company": request.findata_company,
        "source_label": name,
        "tables": db_define.tick_list(tables),
    }
    return _page(request, "findata/new_db_ticks.html", context)


@sensitive_post_parameters("password")
@require_POST
@company_required(create=True)
def new_db_tables(request):
    """htmx: the tables of the picked connection, to tick."""
    try:
        if not db_source.servers_allowed():
            raise uploads.UploadProblems([uploads.problem("Database servers are switched off.")])
        connection, password = _password_and_connection(request)
        tables, error = db_define.tick_list(db_source.server_tables(connection, password)), ""
    except uploads.UploadProblems as problem:
        tables, error = [], problem.problems[0]["text"]
        logger.info("Listing tables for new datasets failed: %s", error)
    return render(request, "findata/partials/table_ticks.html", {"tables": tables, "error": error})


@sensitive_post_parameters("password")
@require_POST
@company_required(create=True)
def new_db_review(request):
    """Read the ticked tables (a sample of rows each) and show what will be created."""
    picked = request.POST.getlist("tables")
    from_server = request.POST.get("source") == "server"
    connection = None
    try:
        if from_server:
            if not db_source.servers_allowed():
                return _switched_off(request)
            connection, password = _password_and_connection(request)
            source_label = connection.name
            server = db_source.server_for(connection, password)
            with databases.reading(server, db_source.limits()) as reader:
                guesses = db_define.read_tables(reader, reader.tables(), picked, source_label)
        else:
            saved = _new_file(request)
            if saved is None:
                return _back_to_new(request, "The SQLite file is no longer here. Upload it again.")
            path, source_label = saved
            with open_sqlite(path, db_source.limits()) as reader:
                guesses = db_define.read_tables(reader, reader.tables(), picked, source_label)
    except (uploads.UploadProblems, UploadRejected, db_define.DefineProblems) as error:
        text = _first_problem(error)
        if from_server:
            return _back_to_new(request, text)
        logger.warning("New datasets from a SQLite file refused: %s", text)
        messages.error(request, text)
        return redirect("findata:new_db_ticks")
    return _review(request, guesses, connection, source_label)


def _first_problem(error) -> str:
    if isinstance(error, uploads.UploadProblems):
        return error.problems[0]["text"]
    if isinstance(error, db_define.DefineProblems):
        return error.problems[0]
    return str(error)


def _review(request, guesses, connection, source_label, problems=None):
    context = {
        "company": request.findata_company,
        "guesses_json": guesses,
        "connection": connection,
        "source_label": source_label,
        "file_token": "" if connection else _file_token(request),
        "types_json": dict(DatasetColumn.TYPE_CHOICES),
        "kinds": [
            (value, label, Dataset.KIND_HELP[value])
            for value, label in Dataset.KIND_CHOICES
            if value != Dataset.SNAPSHOT  # a periodic report can't be linked to; pick it later
        ],
        "problems": problems or [],
    }
    return _page(request, "findata/new_db_review.html", context, status=400 if problems else 200)


@require_POST
@company_required(create=True)
def new_db_create(request):
    company_key = request.findata_company.key
    guesses = db_define.parse_guesses(request.POST.get("guesses", ""))
    connection, saved = None, None
    if request.POST.get("source") == "server":
        if not db_source.servers_allowed():
            return _switched_off(request)
        picked = str(request.POST.get("connection", ""))
        connection = DbConnection.objects.filter(
            pk=int(picked) if picked.isdigit() else 0, company_key=company_key
        ).first()
        if connection is None:
            return _back_to_new(request, "Pick one of the saved connections.")
        source_label = connection.name
    else:
        saved = _new_file(request)
        if saved is None:
            return _back_to_new(request, "The SQLite file is no longer here. Upload it again.")
        if request.POST.get("file_token") != _file_token(request):  # another file since then
            return _back_to_new(
                request,
                f"A different file ({saved[1]}) was uploaded since this page was opened. "
                "Tick its tables again.",
            )
        source_label = saved[1]
    try:
        created = db_define.create_all(
            company_key, guesses, connection, source_label, request.user.get_username()
        )
    except db_define.DefineProblems as error:
        logger.warning("New datasets from %s refused: %s", source_label, error)
        return _review(request, guesses, connection, source_label, problems=error.problems)
    if saved:
        saved[0].unlink(missing_ok=True)
        request.session.pop(NEW_FILE_SESSION, None)
    names = ", ".join(dataset.name for dataset in created)
    how = "Upload › Database server" if connection else "Upload with the same SQLite file"
    messages.success(
        request,
        f"Created {len(created)} dataset{'s' if len(created) != 1 else ''}: {names}. "
        f"They are empty: fill each with {how}, linked-to datasets first.",
    )
    return redirect("findata:datasets")
