"""Phase 26: 📊 Dashboards of a workspace: HTML plus named SQL queries, run fresh on open, in a
sandboxed frame; the kit for your own AI; upload / replace / rename / delete; snapshots."""

import io
import json
import re
import threading
import zipfile

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory

from findata import ask, dashboards
from findata.models import Dashboard, Workspace
from findata.transform.state import registry
from tests.test_workspaces import browser, new_workspace, upload

pytestmark = pytest.mark.django_db

BY_REGION = 'SELECT "Region", SUM("Sales") AS "Total" FROM "sales" GROUP BY 1 ORDER BY 1'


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


def workspace_with_sales(client) -> Workspace:
    space = new_workspace(client)
    upload(client, space)
    return Workspace.objects.get(pk=int(space[1:]))


def page(*queries: tuple[str, str], body: str = "<h1>Hi</h1>") -> str:
    blocks = "".join(
        f'<script type="text/findata-sql" name="{name}">{sql}</script>' for name, sql in queries
    )
    return f"<!doctype html><html><head><title>T</title></head><body>{blocks}{body}</body></html>"


def send(client, workspace, text, name="Sales overview", replace="", file_name="dash.html"):
    file = SimpleUploadedFile(file_name, text.encode("utf-8"), content_type="text/html")
    return client.post(
        f"/findata/workspaces/{workspace.pk}/dashboards/upload/",
        {"name": name, "file": file, "replace": replace},
        follow=True,
    )


def findata_of(html: str) -> dict:
    found = re.search(r"window\.FINDATA = (.*?);\nwindow\.FINDATA_INFO", html, re.DOTALL)
    return json.loads(found.group(1))


# ---------- reading the HTML ----------


def test_query_blocks_are_read_in_order():
    queries = dashboards.parse_queries(
        page(("by_region", BY_REGION), ("rows", 'SELECT COUNT(*) AS "n" FROM "sales"'))
    )
    assert [query["name"] for query in queries] == ["by_region", "rows"]
    assert queries[0]["sql"] == BY_REGION


@pytest.mark.parametrize(
    ("text", "said"),
    [
        (page(("bad name", "SELECT 1")), "letters, digits and _"),
        (page(("a", "SELECT 1"), ("A", "SELECT 2")), "Two query blocks are named"),
        ("<html><script>let x = 1</script></html>", "No query found"),
    ],
)
def test_bad_query_blocks_are_refused(text, said):
    with pytest.raises(dashboards.DashboardProblem, match=said):
        dashboards.parse_queries(text)


def test_outside_links_are_found():
    text = (
        '<script src="https://cdn.example.com/x.js"></script>'
        '<link href="//fonts.example.com/f.css"><img src="data:image/png;base64,AA">'
    )
    assert dashboards.outside_links(text) == [
        "https://cdn.example.com/x.js",
        "//fonts.example.com/f.css",
    ]


def test_the_data_cannot_close_the_script_early():
    html = dashboards.render(
        page(), {"q": {"columns": ["x"], "rows": [{"x": "</script><b>"}]}}, [], {}
    )
    assert "</script><b>" not in html
    assert findata_of(html)["q"]["rows"][0]["x"] == "</script><b>"
    assert html.index("window.FINDATA") < html.index("<h1>Hi</h1>")


# ---------- the list and the button ----------


def test_the_workspace_row_and_ask_ai_link_to_dashboards(alice):
    workspace = workspace_with_sales(alice)
    url = f"/findata/workspaces/{workspace.pk}/dashboards/"
    assert url in alice.get("/findata/workspaces/").content.decode()
    assert url in alice.get(f"/findata/workspaces/{workspace.pk}/ask/").content.decode()
    listed = alice.get(url).content.decode()
    assert "No dashboards yet" in listed and "⬇ Download kit" in listed


def test_an_empty_workspace_cannot_upload(alice):
    workspace = Workspace.objects.get(pk=int(new_workspace(alice, "Empty")[1:]))
    listed = alice.get(f"/findata/workspaces/{workspace.pk}/dashboards/").content.decode()
    assert "Load a table into the workspace first." in listed
    assert f"/findata/workspaces/{workspace.pk}/dashboards/kit/" not in listed


def test_another_companys_dashboards_are_refused(alice):
    workspace = workspace_with_sales(alice)
    send(alice, workspace, page(("by_region", BY_REGION)))
    dashboard = Dashboard.objects.get()
    other = browser("olga", company="globex")
    base = f"/findata/workspaces/{workspace.pk}/dashboards/"
    assert other.get(base).status_code == 404
    assert other.get(f"{base}{dashboard.pk}/frame/").status_code == 404
    assert other.post(f"{base}{dashboard.pk}/delete/").status_code == 404


# ---------- upload ----------


def test_upload_saves_and_shows_on_the_list(alice):
    workspace = workspace_with_sales(alice)
    response = send(alice, workspace, page(("by_region", BY_REGION)))
    assert "Saved the dashboard “Sales overview” (1 queries)." in response.content.decode()
    dashboard = Dashboard.objects.get()
    assert dashboard.queries == [{"name": "by_region", "sql": BY_REGION}]
    assert dashboard.created_by == dashboard.changed_by == "alice"
    assert "Sales overview" in response.content.decode()


def test_a_wrong_column_is_refused_with_did_you_mean(alice):
    workspace = workspace_with_sales(alice)
    bad = 'SELECT "Regoin", SUM("Sales") FROM "sales" GROUP BY 1'
    text = send(alice, workspace, page(("by_region", bad))).content.decode()
    assert "Nothing was saved." in text and "Query “by_region”" in text
    assert "Did you mean" in text and "Region" in text
    assert not Dashboard.objects.exists()


def test_a_wrong_table_is_refused_with_did_you_mean(alice):
    workspace = workspace_with_sales(alice)
    text = send(alice, workspace, page(("q", 'SELECT * FROM "sale"'))).content.decode()
    assert "Did you mean “sales”?" in text
    assert not Dashboard.objects.exists()


def test_writing_sql_is_refused(alice):
    workspace = workspace_with_sales(alice)
    text = send(alice, workspace, page(("q", 'DELETE FROM "sales"'))).content.decode()
    assert "Nothing was saved." in text and not Dashboard.objects.exists()


def test_a_big_or_wrong_file_is_refused(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    monkeypatch.setattr(dashboards, "MAX_BYTES", 100)
    assert "the limit is" in send(alice, workspace, page(("q", BY_REGION)) * 3).content.decode()
    monkeypatch.setattr(dashboards, "MAX_BYTES", 10 * 1024 * 1024)
    text = send(alice, workspace, "x", file_name="dash.txt").content.decode()
    assert "is not an .html file" in text
    assert not Dashboard.objects.exists()


def test_names_must_be_given_and_unique(alice):
    workspace = workspace_with_sales(alice)
    assert (
        "Give the dashboard a name"
        in send(alice, workspace, page(("q", BY_REGION)), name=" ").content.decode()
    )
    send(alice, workspace, page(("q", BY_REGION)))
    text = send(alice, workspace, page(("q", BY_REGION)), name="sales OVERVIEW").content.decode()
    assert "already has a dashboard called" in text
    assert Dashboard.objects.count() == 1


def test_outside_links_save_with_a_warning(alice):
    workspace = workspace_with_sales(alice)
    text = page(("q", BY_REGION), body='<script src="https://cdn.example.com/plotly.js"></script>')
    shown = send(alice, workspace, text).content.decode()
    assert "Saved the dashboard" in shown
    assert "https://cdn.example.com/plotly.js" in shown and "blocked" in shown


def test_replace_keeps_the_name_and_records_who(alice):
    workspace = workspace_with_sales(alice)
    send(alice, workspace, page(("q", BY_REGION)))
    dashboard = Dashboard.objects.get()
    bob = browser("bob")
    rows = 'SELECT COUNT(*) AS "n" FROM "sales"'
    send(bob, workspace, page(("rows", rows)), name="ignored", replace=str(dashboard.pk))
    dashboard.refresh_from_db()
    assert dashboard.name == "Sales overview"
    assert dashboard.queries == [{"name": "rows", "sql": rows}]
    assert (dashboard.created_by, dashboard.changed_by) == ("alice", "bob")


def test_rename_and_delete(alice):
    workspace = workspace_with_sales(alice)
    send(alice, workspace, page(("q", BY_REGION)))
    dashboard = Dashboard.objects.get()
    base = f"/findata/workspaces/{workspace.pk}/dashboards/{dashboard.pk}"
    alice.post(f"{base}/rename/", {"name": "Regions"})
    assert Dashboard.objects.get().name == "Regions"
    alice.post(f"{base}/delete/")
    assert not Dashboard.objects.exists()
    assert Workspace.objects.filter(pk=workspace.pk).exists()


# ---------- opening, refreshing, the safety box ----------


def test_the_frame_runs_the_queries_in_a_sandbox(alice):
    workspace = workspace_with_sales(alice)
    send(alice, workspace, page(("by_region", BY_REGION)))
    dashboard = Dashboard.objects.get()
    base = f"/findata/workspaces/{workspace.pk}/dashboards/{dashboard.pk}"
    opened = alice.get(f"{base}/").content.decode()
    assert 'sandbox="allow-scripts allow-downloads"' in opened and "🔄 Refresh" in opened
    frame = alice.get(f"{base}/frame/")
    policy = frame["Content-Security-Policy"]
    assert policy.startswith("sandbox allow-scripts allow-downloads;")
    assert "default-src 'none'" in policy and "allow-same-origin" not in policy
    assert frame["X-Frame-Options"] == "SAMEORIGIN"
    data = findata_of(frame.content.decode())["by_region"]
    assert data["columns"] == ["Region", "Total"]
    assert {row["Region"]: row["Total"] for row in data["rows"]}["North"] == 2600
    assert data["cut"] is False
    assert "Chart.js" in frame.content.decode()  # inline: no internet needed


def test_a_query_that_breaks_later_is_named_and_the_rest_works(alice):
    workspace = workspace_with_sales(alice)
    send(alice, workspace, page(("by_region", BY_REGION)))
    dashboard = Dashboard.objects.get()
    dashboard.queries.append({"name": "gone", "sql": 'SELECT "Amt" FROM "sales"'})
    dashboard.save()
    html = alice.get(
        f"/findata/workspaces/{workspace.pk}/dashboards/{dashboard.pk}/frame/"
    ).content.decode()
    assert "Query “gone” no longer works" in html
    assert set(findata_of(html)) == {"by_region"}


def test_a_cut_query_is_noted(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    send(alice, workspace, page(("all_rows", 'SELECT * FROM "sales"')))
    monkeypatch.setattr(dashboards, "MAX_ROWS", 2)
    dashboard = Dashboard.objects.get()
    html = alice.get(
        f"/findata/workspaces/{workspace.pk}/dashboards/{dashboard.pk}/frame/"
    ).content.decode()
    data = findata_of(html)["all_rows"]
    assert len(data["rows"]) == 2 and data["cut"] is True and data["total"] == 6
    assert "showing 2 of 6 rows" in html


def test_download_is_an_offline_snapshot(alice):
    workspace = workspace_with_sales(alice)
    send(alice, workspace, page(("by_region", BY_REGION)))
    dashboard = Dashboard.objects.get()
    response = alice.get(f"/findata/workspaces/{workspace.pk}/dashboards/{dashboard.pk}/download/")
    assert response["Content-Disposition"].startswith('attachment; filename="sales-overview-')
    html = response.content.decode()
    assert "by_region" in findata_of(html) and "Chart.js" in html


# ---------- the kit ----------


def kit(client, workspace) -> zipfile.ZipFile:
    response = client.get(f"/findata/workspaces/{workspace.pk}/dashboards/kit/")
    assert response["Content-Type"] == "application/zip"
    return zipfile.ZipFile(io.BytesIO(response.content))


def test_the_kit_has_schema_samples_rules_and_a_working_example(alice):
    workspace = workspace_with_sales(alice)
    workspace.ai_notes = "Amounts are in rupees."
    workspace.save()
    files = kit(alice, workspace)
    assert set(files.namelist()) == {
        "schema.md",
        "README-for-your-AI.md",
        "example-dashboard.html",
        "sample/sales.csv",
    }
    schema = files.read("schema.md").decode()
    assert '"Region"' in schema and "Amounts are in rupees." in schema
    assert "FAKE" not in schema
    assert "Region" in files.read("sample/sales.csv").decode().splitlines()[0]
    assert "window.FINDATA" in files.read("README-for-your-AI.md").decode()
    # the example works as it is: it uploads and its queries run
    example = files.read("example-dashboard.html").decode()
    assert "Saved the dashboard" in send(alice, workspace, example, name="Example").content.decode()
    dashboard = Dashboard.objects.get()
    html = alice.get(
        f"/findata/workspaces/{workspace.pk}/dashboards/{dashboard.pk}/frame/"
    ).content.decode()
    assert set(findata_of(html)) == {"summary", "detail"} and "no longer works" not in html


def test_an_empty_table_gets_fake_rows():
    import pandas as pd

    frame = pd.DataFrame(
        {"Name": pd.Series([], dtype=object), "Amount": pd.Series([], dtype=float)}
    )
    fake = dashboards._fake_rows(frame)
    assert len(fake) == dashboards.FAKE_ROWS
    assert fake["Name"].iloc[0].startswith("FAKE ") and fake["Amount"].iloc[0] == 1000


# ---------- review fixes ----------


def test_charset_comes_first_and_a_head_in_a_comment_or_script_is_skipped():
    text = (
        "<!doctype html><html><!-- the <head> is below --><head>"
        "<script>let fake = '<body>';</script></head><body><p>x</p></body></html>"
    )
    html = dashboards.render(text, {}, ["Query “q” no longer works: gone"], {})
    assert html.index('<meta charset="utf-8">') < 1024
    assert "<!-- the <head> is below --><head>\n<meta charset" in html
    assert "let fake = '<body>';" in html  # the page's own script is left as it was
    assert "window.FINDATA_NOTES = [" in html and "document.body.prepend(bar)" in html


def test_the_page_has_a_row_budget_across_queries(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    monkeypatch.setattr(dashboards, "TOTAL_ROWS", 4)
    queries = [
        {"name": "first", "sql": 'SELECT * FROM "sales"'},
        {"name": "second", "sql": 'SELECT * FROM "sales"'},
    ]
    request = RequestFactory().get("/")
    request.session = alice.session
    data, notes = dashboards.refresh(ask.chat_store(request, workspace), queries)
    assert len(data["first"]["rows"]) == 4 and data["first"]["cut"]
    assert "second" not in data
    assert any("Query “second” was not run" in note for note in notes)


def test_kit_sample_files_never_overwrite_each_other():
    import pandas as pd

    class Store:
        lock = threading.Lock()
        result = {
            "Sales 2025": type("T", (), {"frame": pd.DataFrame({"A": [1]})})(),
            "Sales-2025": type("T", (), {"frame": pd.DataFrame({"A": [2]})})(),
        }
        column_notes, relationships = {}, []

    workspace = type("W", (), {"name": "W", "pk": 1, "ai_notes": ""})()
    files = zipfile.ZipFile(io.BytesIO(dashboards.kit_zip(Store(), workspace)))
    assert sorted(name for name in files.namelist() if name.startswith("sample/")) == [
        "sample/Sales-2025-2.csv",
        "sample/Sales-2025.csv",
    ]


def test_a_name_taken_at_the_same_moment_shows_a_message(alice, monkeypatch):
    from findata import dashboard_views

    workspace = workspace_with_sales(alice)
    send(alice, workspace, page(("q", BY_REGION)))
    monkeypatch.setattr(dashboard_views, "_clean_name", lambda *args: ("sales overview", ""))
    text = send(alice, workspace, page(("q", BY_REGION))).content.decode()
    assert "already has a dashboard called" in text
    assert Dashboard.objects.count() == 1


# ---------- Phase 27: 50 MB, 🎨 Dashboard style, linked queries ----------

LINKED = (
    'SELECT "Invoice", "Region", "Sales" FROM "sales"\n'
    'WHERE ($region IS NULL OR "Region" = $region)\n'
    '  AND ($regions IS NULL OR "Region" IN (SELECT unnest($regions)))'
)


def linked_page(sql: str = LINKED, name: str = "invoices") -> str:
    loaded = f'<script type="text/findata-sql" name="by_region">{BY_REGION}</script>'
    linked = f'<script type="text/findata-sql" name="{name}" mode="linked">{sql}</script>'
    return f"<!doctype html><html><head></head><body>{loaded}{linked}</body></html>"


def linked_dashboard(client) -> tuple[Workspace, Dashboard, str]:
    workspace = workspace_with_sales(client)
    assert "Saved the dashboard" in send(client, workspace, linked_page()).content.decode()
    dashboard = Dashboard.objects.get()
    return workspace, dashboard, f"/findata/workspaces/{workspace.pk}/dashboards/{dashboard.pk}"


def ask_linked(client, base: str, **question):
    return client.post(f"{base}/query/", json.dumps(question), content_type="application/json")


def test_the_upload_limit_is_50_mb(alice):
    workspace = workspace_with_sales(alice)
    assert dashboards.MAX_BYTES == 50 * 1024 * 1024
    padding = "<!--" + "x" * (20 * 1024 * 1024) + "-->"
    assert (
        "Saved the dashboard"
        in send(alice, workspace, page(("q", BY_REGION)) + padding).content.decode()
    )
    too_big = page(("q", BY_REGION)) + "<!--" + "x" * (50 * 1024 * 1024) + "-->"
    text = send(alice, workspace, too_big, name="Big").content.decode()
    assert "the limit is 50 MB" in text and Dashboard.objects.count() == 1


def test_linked_blocks_are_read_and_reserved_names_refused():
    queries = dashboards.parse_queries(linked_page())
    assert queries[0] == {"name": "by_region", "sql": BY_REGION}
    assert queries[1]["linked"] is True
    with pytest.raises(dashboards.DashboardProblem, match="FINDATA.query is taken"):
        dashboards.parse_queries(linked_page(name="query"))


def test_a_linked_query_with_values_uploads_and_is_not_run_on_open(alice):
    _, _, base = linked_dashboard(alice)
    frame = alice.get(f"{base}/frame/").content.decode()
    assert set(findata_of(frame)) == {"by_region"}
    assert 'Object.defineProperty(window.FINDATA, "query"' in frame
    opened = alice.get(f"{base}/").content.decode()
    assert f"{base}/query/" in opened and 'event.origin !== "null"' in opened


def test_a_linked_query_gives_pages_with_values_bound(alice):
    _, _, base = linked_dashboard(alice)
    everything = ask_linked(alice, base, name="invoices").json()["result"]
    assert everything["total"] == 6 and everything["columns"] == ["Invoice", "Region", "Sales"]
    north = ask_linked(alice, base, name="invoices", values={"region": "North"}).json()["result"]
    assert north["total"] == 3 and {row["Region"] for row in north["rows"]} == {"North"}
    several = ask_linked(alice, base, name="invoices", values={"regions": ["East", "West"]})
    assert several.json()["result"]["total"] == 2
    paged = ask_linked(
        alice, base, name="invoices", page={"offset": 1, "limit": 2, "sort": "Sales", "desc": True}
    ).json()["result"]
    assert [row["Sales"] for row in paged["rows"]] == [2500, 1200]
    assert paged["total"] == 6 and paged["offset"] == 1


def test_a_value_is_never_sql(alice):
    _, _, base = linked_dashboard(alice)
    sneaky = {"region": "North' OR '1'='1"}
    result = ask_linked(alice, base, name="invoices", values=sneaky).json()["result"]
    assert result["total"] == 0


@pytest.mark.parametrize(
    ("question", "said"),
    [
        ({"name": "by_region"}, "no linked query “by_region”"),
        ({"name": "nope"}, "no linked query “nope”"),
        ({"name": "invoices", "page": {"sort": "Amount"}}, "“Amount” is not one"),
        (
            {"name": "invoices", "page": {"limit": 5000}},
            "limit must be a whole number from 1 to 1,000",
        ),
        ({"name": "invoices", "values": {"region": {"x": 1}}}, "must be text, a number"),
        ({"name": "invoices", "values": [1]}, "as an object"),
    ],
)
def test_bad_linked_questions_are_refused(alice, question, said):
    _, _, base = linked_dashboard(alice)
    response = ask_linked(alice, base, **question)
    assert response.status_code == 400 and said in response.json()["error"]


def test_linked_queries_of_another_company_are_refused(alice):
    _, _, base = linked_dashboard(alice)
    other = browser("olga", company="globex")
    assert ask_linked(other, base, name="invoices").status_code == 404
    assert other.post(f"{base}/csv/", "{}", content_type="application/json").status_code == 404
    assert alice.get(f"{base}/query/").status_code == 405


def test_the_linked_csv_has_every_matching_row(alice, monkeypatch):
    _, _, base = linked_dashboard(alice)

    def csv_of(**question):
        return alice.post(f"{base}/csv/", json.dumps(question), content_type="application/json")

    response = csv_of(name="invoices", values={"region": "North"})
    assert response["Content-Disposition"] == 'attachment; filename="invoices.csv"'
    assert response.content.startswith("\ufeff".encode())  # Excel reads it as UTF-8
    lines = response.content.decode("utf-8-sig").splitlines()
    assert lines[0] == "Invoice,Region,Sales" and len(lines) == 4
    monkeypatch.setattr(dashboards, "CSV_ROWS", 2)
    cut = csv_of(name="invoices")
    assert cut["Content-Disposition"] == 'attachment; filename="invoices-first-2-of-6.csv"'
    assert len(cut.content.decode("utf-8-sig").splitlines()) == 3
    bad = alice.post(f"{base}/csv/", "{oops", content_type="application/json")
    assert bad.status_code == 400 and "not valid JSON" in bad.json()["error"]


def test_the_snapshot_keeps_the_first_page_of_linked_queries(alice):
    _, _, base = linked_dashboard(alice)
    html = alice.get(f"{base}/download/").content.decode()
    saved = json.loads(re.search(r"window\.FINDATA_OFFLINE = (.*?);</script>", html).group(1))
    assert saved["invoices"]["total"] == 6 and len(saved["invoices"]["rows"]) == 6
    assert "work only inside FinData" in html
    live = alice.get(f"{base}/frame/").content.decode()
    assert "window.FINDATA_OFFLINE = null;" in live


def test_the_style_is_saved_and_goes_into_the_kit(alice):
    workspace = workspace_with_sales(alice)
    url = f"/findata/workspaces/{workspace.pk}/dashboards/style/"
    shown = alice.get(url).content.decode()
    assert "🎨 Dashboard style" in shown and "the AI picks the look itself" in shown
    logo = SimpleUploadedFile(
        "logo.png", b"\x89PNG\r\n\x1a\n" + b"0" * 100, content_type="image/png"
    )
    choices = {
        "filter_position": "left",
        "filter_hideable": ["no", "yes"],  # the hidden "no", then the ticked toggle
        "filter_resizable": ["no", "yes"],
        "theme_toggle": "no",
        "default_theme": "dark",
        "table_search": "no",
        "table_csv": ["no", "yes"],
        "table_column_filters": "no",
        "rows_per_page": "50",
        "negatives_red": ["no", "yes"],
        "number_style": "indian",
        "currency": "₹",
        "decimals": "2",
        "show_updated": "no",
        "show_company": ["no", "yes"],
        "company_name": "",
        "other_rules": "Use brand colour #0B5FFF.",
        "logo": logo,
    }
    response = alice.post(url, choices, follow=True)
    assert "Saved the dashboard style" in response.content.decode()
    workspace.refresh_from_db()
    assert workspace.dashboard_style["rows_per_page"] == 50
    assert workspace.dashboard_style["logo"]["ext"] == "png"
    files = kit(alice, workspace)
    readme = files.read("README-for-your-AI.md").decode()
    assert "## House style" in readme
    assert (
        "pane on the left, with a button to hide and show it and that the user can drag" in readme
    )
    assert "Show negative amounts in red." in readme and "₹1,250.50" in readme
    assert "Open in the dark theme." in readme and "50 rows per page" in readme
    assert "Use brand colour #0B5FFF." in readme and "logo-data-url.txt" in readme
    assert files.read("logo.png").startswith(b"\x89PNG")
    assert files.read("logo-data-url.txt").decode().startswith("data:image/png;base64,")
    assert "✓" in alice.get(f"/findata/workspaces/{workspace.pk}/dashboards/").content.decode()


def test_bad_style_choices_and_logos_are_refused(alice):
    workspace = workspace_with_sales(alice)
    url = f"/findata/workspaces/{workspace.pk}/dashboards/style/"
    text = alice.post(url, {"filter_position": "middle"}, follow=True).content.decode()
    assert "Some choices are not right" in text
    fake = SimpleUploadedFile("logo.png", b"GIF89a....", content_type="image/png")
    valid = {
        "filter_position": "top",
        "filter_hideable": "no",
        "filter_resizable": "no",
        "theme_toggle": "no",
        "default_theme": "light",
        "table_search": "no",
        "table_csv": "no",
        "table_column_filters": "no",
        "rows_per_page": "25",
        "negatives_red": "no",
        "number_style": "international",
        "decimals": "0",
        "show_updated": "no",
        "show_company": "no",
    }
    text = alice.post(url, {**valid, "logo": fake}, follow=True).content.decode()
    assert "is not a PNG, JPG or SVG image" in text
    workspace.refresh_from_db()
    assert workspace.dashboard_style == {}


def test_without_a_style_the_readme_has_no_house_style(alice):
    workspace = workspace_with_sales(alice)
    readme = kit(alice, workspace).read("README-for-your-AI.md").decode()
    assert "House style" not in readme and 'mode="linked"' in readme


def test_a_big_tables_kit_example_uses_a_linked_query_and_works(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    monkeypatch.setattr(dashboards, "LINKED_FROM", 3)
    files = kit(alice, workspace)
    assert "In this workspace that is: “sales”" in files.read("README-for-your-AI.md").decode()
    example = files.read("example-dashboard.html").decode()
    assert 'mode="linked"' in example and "FINDATA.query(" in example
    assert "Saved the dashboard" in send(alice, workspace, example, name="Example").content.decode()
    dashboard = Dashboard.objects.get()
    base = f"/findata/workspaces/{workspace.pk}/dashboards/{dashboard.pk}"
    # the example groups by the first text column, "Invoice"
    found = ask_linked(alice, base, name="detail", values={"group": "INV-3"}).json()["result"]
    assert found["total"] == 2


def test_review_fixes_of_phase_27():
    # a query kept in a comment is skipped; data-name= is not the name
    text = (
        '<!-- <script type="text/findata-sql" name="old">SELECT "Gone"</script> -->'
        '<script type="text/findata-sql" data-name="x" name="sales">SELECT 1 AS "n"</script>'
    )
    assert [query["name"] for query in dashboards.parse_queries(text)] == ["sales"]
    assert dashboards._unique(["Amount", "Amount", "amount"]) == ["Amount", "Amount 2", "amount 3"]


def test_linked_pages_never_repeat_rows(alice):
    _, _, base = linked_dashboard(alice)
    seen = []
    for offset in range(0, 6, 2):
        page_rows = ask_linked(alice, base, name="invoices", page={"offset": offset, "limit": 2})
        seen += [tuple(row.values()) for row in page_rows.json()["result"]["rows"]]
    assert len(seen) == 6
    ties = ask_linked(alice, base, name="invoices", page={"sort": "Region", "limit": 6})
    assert [row["Region"] for row in ties.json()["result"]["rows"]][:1] == ["East"]
