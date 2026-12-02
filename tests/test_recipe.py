"""Phase 10: clean uploads with a Transform Data recipe (inputs → steps → one output → upload)."""

import io
from decimal import Decimal
from pathlib import Path

import pytest
from django.conf import settings as django_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook
from transform_data.state import registry

from demo.hooks import SESSION_KEY
from findata.models import DbConnection, Recipe, RecipeInput, Upload

from .conftest import sql

pytestmark = pytest.mark.django_db

PASSWORD = django_settings.DATABASES["default"]["PASSWORD"]
ACCOUNTS = "Account Code,Account Name,Opening Balance\nA1,Cash,100\nA2,Bank,200\n"
# Next month: a title row on top and a total row at the bottom
ACCOUNTS_MAY = (
    "Chart export May,,\nAccount Code,Account Name,Opening Balance\n"
    "A1,Cash,150\nA2,Bank,200\nA3,Petty cash,5\nTotal,,355\n"
)
GROUPS_SQL = (
    "SELECT * FROM (VALUES ('A1', 'Assets'), ('A2', 'Assets'), ('A3', 'Assets')) "
    'AS v("Account Code", "Group")'
)
JOIN = {
    "operation": "merge",
    "in_left": "Accounts",
    "in_right": "Groups",
    "p_left_on": ["Account Code"],
    "p_join_type": "keep all rows from the left table",
    "output_mode": "new",
    "output_name": "Chart clean",
}


@pytest.fixture(autouse=True)
def setup(settings, tmp_path):
    settings.FINDATA = {
        **settings.FINDATA,
        "UPLOAD_DIR": str(tmp_path),
        "ALLOW_DB_CONNECT": True,
        "DB_ALLOWED_HOSTS": [],
    }
    registry.discard_all()
    yield
    registry.discard_all()


@pytest.fixture
def server(db):
    database = django_settings.DATABASES["default"]
    return DbConnection.objects.create(
        company_key="acme",
        name="Local server",
        host=database["HOST"] or "localhost",
        port=int(database["PORT"] or 5432),
        database=database["NAME"],
        user=database["USER"],
    )


@pytest.fixture
def inputs(acme, chart, server):
    """Chart of Accounts with two inputs: Accounts (file) and Groups (database)."""
    url = f"/findata/{chart.id}/recipe/inputs/"
    assert acme.post(url, {"label": "Accounts", "kind": "file"}).status_code == 302
    response = acme.post(
        url,
        {"label": "Groups", "kind": "server", "connection": server.id, "own_query": GROUPS_SQL},
    )
    assert response.status_code == 302
    return Recipe.objects.get(dataset=chart)


def csv(text, name="accounts.csv"):
    return SimpleUploadedFile(name, text.encode())


def run(client, dataset, recipe, action, accounts=ACCOUNTS, name="accounts.csv", password=PASSWORD):
    accounts_input, groups_input = recipe.inputs.all()
    form = {"action": action, f"password_{groups_input.id}": password}
    if accounts is not None:
        form[f"file_{accounts_input.id}"] = csv(accounts, name)
    return client.post(f"/findata/{dataset.id}/recipe/", form)


def chart_rows():
    return sql(
        "SELECT account_code, account_name, group_name, opening_balance "
        "FROM co_acme.chart_of_accounts ORDER BY 1"
    )


def build_month_one(client, chart, recipe):
    """Build → Transform Data → join step → Use this table → map → confirm."""
    response = run(client, chart, recipe, "build")
    assert response.status_code == 302 and response.url.startswith("/transform/")
    page = client.get(response.url).content.decode()
    assert "Opened from FinData" in page and "Accounts" in page and "Groups" in page
    assert client.post("/transform/step/save/", JOIN).status_code in (200, 204, 302)
    response = client.post("/transform/host/return/", {"output": "Chart clean"})
    assert response.status_code == 302 and "/recipe/continue/" in response.url
    upload = Upload.objects.latest("id")
    response = client.get(response.url)
    assert response.url == f"/findata/uploads/{upload.id}/map/"  # first time: map the columns
    page = client.get(response.url)
    headers = page.context["headers_json"]
    form = {f"map_{i}": c for i, c in enumerate(page.context["chosen_json"])}
    form.update(mode="add_update", sheet=page.context["sheet"].label)
    assert set(page.context["chosen_json"]) == {
        "account_code", "account_name", "opening_balance", "group_name"
    }, headers  # fmt: skip
    assert client.post(f"/findata/uploads/{upload.id}/map/", form).status_code == 302
    client.post(f"/findata/uploads/{upload.id}/confirm/")
    upload.refresh_from_db()
    return upload


def test_month_one_builds_the_recipe_and_month_two_runs_it(acme, chart, inputs):
    first = build_month_one(acme, chart, inputs)
    assert first.status == Upload.DONE
    assert chart_rows() == [
        ("A1", "Cash", "Assets", Decimal("100.00")),
        ("A2", "Bank", "Assets", Decimal("200.00")),
    ]
    inputs.refresh_from_db()
    assert inputs.is_built and inputs.output == "Chart clean" and inputs.step_count == 1
    assert first.recipe_used["outputs"] == ["Chart clean"]  # a copy kept on the upload
    assert [t["name"] for t in inputs.steps["tables"]] == ["Accounts", "Groups"]

    # Month 2: another file name, a title row and a total row → asked once, then remembered
    response = run(acme, chart, inputs, "run", ACCOUNTS_MAY, name="may_export.csv")
    second = Upload.objects.latest("id")
    assert response.url.startswith(f"/findata/uploads/{second.id}/recipe/fix/")
    page = acme.get(response.url).content.decode()
    assert "header row" in page
    accounts_input = inputs.inputs.get(label="Accounts")
    response = acme.post(
        response.url, {f"header_{accounts_input.id}": "2", f"bottom_{accounts_input.id}": "1"}
    )
    assert response.url == f"/findata/uploads/{second.id}/"  # same columns: straight to preview
    second.refresh_from_db()
    assert (second.added, second.changed) == (1, 1)
    assert not Path(django_settings.FINDATA["UPLOAD_DIR"], f"{second.id}.inputs").exists()
    acme.post(f"/findata/uploads/{second.id}/confirm/")
    assert chart_rows()[0] == ("A1", "Cash", "Assets", Decimal("150.00"))
    assert len(chart_rows()) == 3
    accounts_input.refresh_from_db()
    assert (accounts_input.header_row, accounts_input.skip_bottom) == (2, 1)

    # Month 3: the remembered rows are used without asking
    response = run(acme, chart, inputs, "run", ACCOUNTS_MAY, name="june.csv")
    assert response.url == f"/findata/uploads/{Upload.objects.latest('id').id}/"


def test_a_failed_step_opens_transform_data(acme, chart, inputs):
    build_month_one(acme, chart, inputs)
    renamed = "Code,Account Name,Opening Balance\nA1,Cash,1\n"  # the join column is gone
    response = run(acme, chart, inputs, "run", renamed)
    assert response.url.startswith("/transform/")
    page = acme.get(response.url).content.decode()
    assert "Step 1 stopped" in page and "Use this table in FinData" in page
    # Cancel there drops the half-started upload
    upload = Upload.objects.latest("id")
    response = acme.post("/transform/host/cancel/")
    assert response.url == f"/findata/uploads/{upload.id}/recipe/cancel/"
    acme.get(response.url)
    upload.refresh_from_db()
    assert upload.status == Upload.CANCELLED


def test_edit_recipe_opens_transform_data_with_the_steps(acme, chart, inputs):
    build_month_one(acme, chart, inputs)
    response = run(acme, chart, inputs, "edit")
    assert "table=Chart+clean" in response.url
    assert "Opened from FinData" in acme.get(response.url).content.decode()


def test_every_input_is_needed_and_a_bad_password_leaves_nothing(acme, chart, inputs):
    response = run(acme, chart, inputs, "build", accounts=None)
    assert response.status_code == 400
    assert "Add a file for: Accounts." in response.content.decode()
    response = run(acme, chart, inputs, "build", password="wrong")
    assert response.status_code == 400 and "Groups:" in response.content.decode()
    assert not Upload.objects.exists()
    assert not list(Path(django_settings.FINDATA["UPLOAD_DIR"]).iterdir())


def test_the_password_is_never_kept(acme, chart, inputs, caplog):
    run(acme, chart, inputs, "build")
    for item in RecipeInput.objects.all():
        assert PASSWORD not in str(vars(item))
    assert PASSWORD not in caplog.text


def test_excel_sheet_is_asked_when_missing_then_remembered(acme, chart, server):
    url = f"/findata/{chart.id}/recipe/inputs/"
    acme.post(url, {"label": "Accounts", "kind": "file"})
    recipe = Recipe.objects.get(dataset=chart)
    item = recipe.inputs.get()
    book = Workbook()
    book.active.title = "Notes"
    book.active.append(["just notes"])
    data = book.create_sheet("April")
    for row in ACCOUNTS.strip().split("\n"):
        data.append(row.split(","))
    buffer = io.BytesIO()
    book.save(buffer)
    excel = SimpleUploadedFile("chart.xlsx", buffer.getvalue())
    response = acme.post(
        f"/findata/{chart.id}/recipe/", {"action": "build", f"file_{item.id}": excel}
    )
    assert "/recipe/fix/?then=build" in response.url
    page = acme.get(response.url).content.decode()
    assert "has 2 sheets" in page
    response = acme.post(response.url, {f"sheet_{item.id}": "April", f"header_{item.id}": ""})
    assert response.url.startswith("/transform/")
    item.refresh_from_db()
    assert item.sheet == "April"


def test_take_output_refuses_a_cancelled_upload(acme, chart, inputs):
    response = run(acme, chart, inputs, "build")
    upload = Upload.objects.latest("id")
    acme.post(f"/findata/uploads/{upload.id}/cancel/")
    response = acme.post("/transform/host/return/", {"output": "Accounts"}, follow=True)
    assert "no longer waiting" in response.content.decode()


def test_inputs_rules_and_remove_recipe(acme, chart, inputs):
    url = f"/findata/{chart.id}/recipe/inputs/"
    response = acme.post(url, {"label": "accounts", "kind": "file"})
    assert response.status_code == 400 and "already an input" in response.content.decode()
    build_month_one(acme, chart, inputs)
    accounts_input = inputs.inputs.get(label="Accounts")
    response = acme.post(url, {"input_id": accounts_input.id, "label": "Ledgers", "kind": "file"})
    assert "steps use the name" in response.content.decode()
    page = acme.get(f"/findata/{chart.id}/upload/").content.decode()
    assert "Filled by a recipe" in page
    acme.post(f"/findata/{chart.id}/recipe/remove/")
    assert not Recipe.objects.exists()
    page = acme.get(f"/findata/{chart.id}/upload/").content.decode()
    assert "Clean with Transform Data first" in page


def test_plain_uploads_still_check_rows(acme, chart):
    response = acme.post(f"/findata/{chart.id}/upload/", {"file": csv(ACCOUNTS)})
    assert response.url.endswith("/rows/")


def test_another_company_cannot_see_or_use_the_recipe(client, chart, inputs):
    session = client.session
    session[SESSION_KEY] = "globex"
    session.save()
    assert client.get(f"/findata/{chart.id}/recipe/").status_code == 404
    assert client.get(f"/findata/{chart.id}/recipe/inputs/").status_code == 404


def test_an_api_input_is_fetched_and_its_key_never_kept(acme, chart, monkeypatch, settings, caplog):
    from .test_api_source import KEY, LEDGERS, FakeApi

    settings.FINDATA = {**settings.FINDATA, "ALLOW_API_FETCH": True, "API_BLOCK_INTERNAL": False}
    api = FakeApi(monkeypatch, LEDGERS)
    url = f"/findata/{chart.id}/recipe/inputs/"
    response = acme.post(
        url,
        {
            "label": "Ledgers",
            "kind": "api",
            "url": "https://erp.example.com/api",
            "rows_at": "data.ledgers",
        },
    )
    assert response.status_code == 302, response.content
    item = RecipeInput.objects.get()
    response = acme.post(
        f"/findata/{chart.id}/recipe/",
        {"action": "build", f"headers_{item.id}": f"Authorization: {KEY}"},
    )
    assert response.url.startswith("/transform/")
    assert api.requests and "Opened from FinData" in acme.get(response.url).content.decode()
    assert "Ledgers" in acme.get(response.url).content.decode()
    assert KEY not in caplog.text and KEY not in str(vars(item))


def test_bad_ids_negative_rows_and_a_refused_first_input(acme, chart, settings):
    url = f"/findata/{chart.id}/recipe/inputs/"
    response = acme.post(url, {"label": "", "kind": "file"})
    assert response.status_code == 400 and not Recipe.objects.exists()  # no empty recipe left
    acme.post(url, {"label": "Accounts", "kind": "file"})
    assert acme.get(url + "?edit=abc").status_code == 200
    assert acme.post(url, {"input_id": "abc", "label": "X"}).status_code == 404
    item = RecipeInput.objects.get()
    settings.DATA_CORE = {**settings.DATA_CORE, "MAX_FILE_MB": 0}
    response = acme.post(
        f"/findata/{chart.id}/recipe/", {"action": "build", f"file_{item.id}": csv(ACCOUNTS)}
    )
    assert "larger than the 0 MB limit" in response.content.decode()
    settings.DATA_CORE = {**settings.DATA_CORE, "MAX_FILE_MB": 20}
    title = "Chart export,,\n" + ACCOUNTS
    response = acme.post(
        f"/findata/{chart.id}/recipe/", {"action": "build", f"file_{item.id}": csv(title)}
    )
    assert "/recipe/fix/" in response.url
    page = acme.post(
        response.url, {f"header_{item.id}": "-2", f"bottom_{item.id}": "0"}, follow=True
    )
    assert "be negative numbers" in page.content.decode()


def test_excel_formula_cells_keep_their_values(acme, chart):
    acme.post(f"/findata/{chart.id}/recipe/inputs/", {"label": "Accounts", "kind": "file"})
    item = RecipeInput.objects.get()
    book = Workbook()
    sheet = book.active
    sheet.title = "Data"
    sheet.append(["Account Code", "Account Name", "Opening Balance"])
    sheet.append(["A1", "Cash", "=40+60"])
    book.create_sheet("Notes").append(["notes"])
    buffer = io.BytesIO()
    book.save(buffer)
    # openpyxl writes no cached value; put one in, as Excel would (<v>100</v>)
    import zipfile

    source = zipfile.ZipFile(io.BytesIO(buffer.getvalue()))
    target_buffer = io.BytesIO()
    with zipfile.ZipFile(target_buffer, "w") as target:
        for entry in source.infolist():
            data = source.read(entry.filename)
            if entry.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(b"<f>40+60</f><v></v>", b"<f>40+60</f><v>100</v>")
                data = data.replace(b"<f>40+60</f>", b"<f>40+60</f><v>100</v>", 1)
            target.writestr(entry, data)
    item.sheet = "Data"
    item.save()
    excel = SimpleUploadedFile("chart.xlsx", target_buffer.getvalue())
    response = acme.post(
        f"/findata/{chart.id}/recipe/", {"action": "build", f"file_{item.id}": excel}
    )
    assert response.url.startswith("/transform/")
    store, _ = registry.for_request(acme)
    assert list(store.uploads["Accounts"].frame["Opening Balance"]) == [100]
