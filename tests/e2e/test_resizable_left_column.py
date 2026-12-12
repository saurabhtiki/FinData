"""Transform Data: the left column (Your tables, steps) can be dragged wider, keeps its width
after a reload, and double-click puts it back. A bad saved width never squeezes it."""

import pytest
from playwright.sync_api import expect

from findata.models import Dataset

from .conftest import confirm_upload, create_dataset_from_sample, upload_file_to_preview, write_csv
from .test_company_filters_journey import SALES


@pytest.fixture(autouse=True)
def company_transform(settings):
    settings.TRANSFORM_DATA = {
        **settings.TRANSFORM_DATA,
        "SCOPE": "findata.transform_company.scope",
        "HEADER_TEMPLATE": "findata/partials/company_tabs.html",
        "COMPANY_DATA": "findata.transform_company",
        "SOURCES": ("company", "file"),
    }


@pytest.fixture
def with_a_table(acme_page, site, tmp_path):
    """The two columns show once a table is loaded: load the company's Sales."""
    page = acme_page
    sample = write_csv(tmp_path, "sales.csv", SALES)
    create_dataset_from_sample(page, site, sample, "Sales")
    upload_file_to_preview(page, site, Dataset.objects.get(name="Sales").id, sample)
    confirm_upload(page)
    page.goto(f"{site}/findata/")
    page.get_by_role("tab", name="Transform Data").click()
    page.get_by_role("checkbox", name="Sales").check()
    page.get_by_role("button", name="Load").click()
    expect(page.get_by_role("cell", name="S3").first).to_be_visible()
    return page


def left_width(page):
    return page.locator(".fd-split > aside").bounding_box()["width"]


def open_transform(page, site):
    page.set_viewport_size({"width": 1600, "height": 900})
    page.goto(f"{site}/findata/")
    page.get_by_role("tab", name="Transform Data").click()
    expect(page.locator(".fd-split-handle")).to_be_attached()


def test_drag_keep_and_reset(with_a_table, site):
    page = with_a_table
    open_transform(page, site)
    usual = left_width(page)
    assert 340 < usual < 365  # 22rem

    handle = page.locator(".fd-split-handle").bounding_box()
    x, y = handle["x"] + handle["width"] / 2, handle["y"] + 40
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 150, y, steps=5)
    page.mouse.up()
    assert abs(left_width(page) - (usual + 150)) < 8

    page.reload()
    page.get_by_role("tab", name="Transform Data").click()
    expect(page.locator(".fd-split-handle")).to_be_attached()
    assert abs(left_width(page) - (usual + 150)) < 8

    page.locator(".fd-split-handle").dblclick()
    assert abs(left_width(page) - usual) < 2


def test_a_bad_saved_width_is_dropped(with_a_table, site):
    page = with_a_table
    page.goto(f"{site}/findata/")
    page.evaluate("localStorage.setItem('findata-left-width', '5')")
    open_transform(page, site)
    assert left_width(page) > 340
    assert page.evaluate("localStorage.getItem('findata-left-width')") is None
    expect(page.get_by_text("The left column can be dragged")).to_have_count(0)
