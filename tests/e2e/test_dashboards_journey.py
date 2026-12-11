"""Phase 26: 📊 Dashboards in a real browser. New workspace "Sales" with a file → 📊 Dashboards
from the list → ⬇ Download kit → upload the kit's own example → open it: the sandboxed frame
draws the chart, the filter works → 🔄 Refresh → ⬇ Download HTML.

Phase 27: 🎨 Dashboard style goes into the kit; a big table's linked query is asked for through
the open page (frame → page → server → frame), filtered, and downloaded as CSV."""

import io
import zipfile
from pathlib import Path

import pytest
from playwright.sync_api import expect

from findata import dashboards
from findata.transform.state import registry

from .conftest import write_csv

SALES = "Region,Month,Sales\nNorth,2026-04,1200\nSouth,2026-04,800\nNorth,2026-05,700\nEast,2026-06,4100\n"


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
    settings.FINDATA = {**settings.FINDATA, "WORKSPACE_DIR": tmp_path / "workspaces"}
    registry.discard_all()
    yield
    registry.discard_all()


def sales_workspace_dashboards(page, site, tmp_path) -> None:
    """A new workspace "Sales" with SALES loaded, then its 📊 Dashboards page."""
    page.goto(f"{site}/findata/")
    page.get_by_role("tab", name="Transform Data").click()
    page.get_by_role("button", name="+ New workspace").click()
    page.get_by_placeholder("Name, e.g. Bank recon").fill("Sales")
    page.get_by_role("button", name="Create and open").click()
    page.get_by_role("radio", name="File").first.click()
    page.locator("input[type=file]").first.set_input_files(
        str(write_csv(tmp_path, "sales.csv", SALES))
    )
    page.get_by_role("button", name="Upload").first.click()
    expect(page.get_by_role("heading", name="Check your rows")).to_be_visible()
    page.get_by_title("Read the files with these rows into tables").click()
    expect(page.get_by_text("Saved ✓")).to_be_visible()

    page.get_by_role("link", name="← Workspaces").click()
    page.get_by_role("link", name="📊 Dashboards").click()
    expect(page.get_by_role("heading", name="📊 Dashboards")).to_be_visible()


def upload_kit_example(page, tmp_path) -> zipfile.ZipFile:
    with page.expect_download() as download:
        page.get_by_role("link", name="⬇ Download kit").click()
    kit = zipfile.ZipFile(io.BytesIO(Path(download.value.path()).read_bytes()))
    example = tmp_path / "example-dashboard.html"
    example.write_bytes(kit.read("example-dashboard.html"))
    page.get_by_role("button", name="+ Upload dashboard").click()
    dialog = page.locator("#dashboard_upload_dialog")
    dialog.get_by_placeholder("Name, e.g. Sales overview").fill("Sales overview")
    dialog.locator("input[type=file]").set_input_files(str(example))
    dialog.get_by_role("button", name="Check and save").click()
    expect(page.get_by_text("Saved the dashboard “Sales overview” (2 queries).")).to_be_visible()
    return kit


def test_style_and_a_linked_big_table(acme_page, site, tmp_path, monkeypatch):
    monkeypatch.setattr(dashboards, "LINKED_FROM", 2)  # 4 rows counts as big here
    page = acme_page
    page.set_viewport_size({"width": 1300, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    sales_workspace_dashboards(page, site, tmp_path)

    page.get_by_role("link", name="🎨 Dashboard style").click()
    expect(page.get_by_text("the AI picks the look itself")).to_be_visible()
    page.get_by_label("Negatives in red").check()
    page.get_by_label("Currency symbol").fill("₹")
    page.get_by_role("button", name="Save style").click()
    expect(page.get_by_text("Saved the dashboard style.")).to_be_visible()

    kit = upload_kit_example(page, tmp_path)
    readme = kit.read("README-for-your-AI.md").decode()
    assert "Show negative amounts in red." in readme and "₹1,250.50" in readme

    page.get_by_role("link", name="Open", exact=True).click()
    frame = page.frame_locator("#dashboard-frame")
    expect(frame.locator("#page-label")).to_have_text("Rows 1–4 of 4")
    expect(frame.locator("#detail-table tbody tr")).to_have_count(4)
    frame.locator("#group-filter").select_option("North")  # goes to the server as $group
    expect(frame.locator("#page-label")).to_have_text("Rows 1–2 of 2")
    expect(frame.locator("#detail-table tbody tr")).to_have_count(2)

    with page.expect_download() as csv_file:
        frame.locator("body").evaluate('() => FINDATA.downloadCsv("detail", {group: "North"})')
    assert csv_file.value.suggested_filename == "detail.csv"
    lines = Path(csv_file.value.path()).read_text(encoding="utf-8-sig").splitlines()
    assert lines[0] == "Region,Month,Sales" and len(lines) == 3
    expect(page.get_by_role("heading", name="📊 Sales overview")).to_be_visible()  # still here
    assert errors == []


def test_kit_upload_open_refresh_download(acme_page, site, tmp_path):
    page = acme_page
    page.set_viewport_size({"width": 1300, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    sales_workspace_dashboards(page, site, tmp_path)

    # The kit, as someone's own AI would get it; its example is uploaded as it is
    with page.expect_download() as download:
        page.get_by_role("link", name="⬇ Download kit").click()
    kit = zipfile.ZipFile(io.BytesIO(Path(download.value.path()).read_bytes()))
    example = tmp_path / "example-dashboard.html"
    example.write_bytes(kit.read("example-dashboard.html"))

    page.get_by_role("button", name="+ Upload dashboard").click()
    dialog = page.locator("#dashboard_upload_dialog")
    dialog.get_by_placeholder("Name, e.g. Sales overview").fill("Sales overview")
    dialog.locator("input[type=file]").set_input_files(str(example))
    dialog.get_by_role("button", name="Check and save").click()
    expect(page.get_by_text("Saved the dashboard “Sales overview” (2 queries).")).to_be_visible()

    page.get_by_role("link", name="Open", exact=True).click()
    expect(page.get_by_role("heading", name="📊 Sales overview")).to_be_visible()
    frame = page.frame_locator("#dashboard-frame")
    expect(frame.locator("#card-rows")).to_have_text("4")
    expect(frame.locator("#card-total")).to_have_text("6,800")
    expect(frame.locator("#detail-table tbody tr")).to_have_count(4)
    # the chart was drawn by the inline Chart.js
    assert frame.locator("#group-chart").evaluate("canvas => !!Chart.getChart(canvas)")
    frame.locator("#group-filter").select_option("North")
    expect(frame.locator("#card-total")).to_have_text("1,900")
    expect(frame.locator("#detail-table tbody tr")).to_have_count(2)

    page.get_by_role("button", name="🔄 Refresh").click()
    expect(frame.locator("#card-total")).to_have_text("6,800")  # fresh page, filter reset

    with page.expect_download() as snapshot:
        page.get_by_role("link", name="⬇ Download HTML").click()
    assert snapshot.value.suggested_filename.startswith("sales-overview-")
    assert "window.FINDATA" in Path(snapshot.value.path()).read_text(encoding="utf-8")
    assert errors == []
