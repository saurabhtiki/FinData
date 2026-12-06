"""Phase 14: a table with no unique column gets a Row ID in the editor, then takes an upload."""

from playwright.sync_api import expect

from findata.models import Dataset

from .conftest import confirm_upload, upload_file_to_preview, write_csv

RECO_CSV = "Account,Amount\nHDFC,500\nHDFC,500\nSBI,75\n"


def test_row_id_ticked_in_editor_numbers_uploaded_rows(acme_page, site, tmp_path):
    page = acme_page
    sample = write_csv(tmp_path, "reco.csv", RECO_CSV)
    page.goto(f"{site}/findata/new/")
    page.locator("input[name=sample]").set_input_files(str(sample))
    page.get_by_role("button", name="Read the file").click()
    page.get_by_placeholder("e.g. Chart of Accounts").fill("Bank reco")
    for key_box in page.locator("tbody tr td:nth-child(4) input[type=checkbox]").all():
        key_box.uncheck()
    expect(page.get_by_text("or tick Add Row ID if no column is unique")).to_be_visible()

    page.get_by_text("Add Row ID", exact=True).click()
    expect(page.get_by_text("(becomes the key: no column needs to be unique)")).to_be_visible()
    page.get_by_role("button", name="Create dataset").click()
    page.get_by_text("Created Bank reco").wait_for()
    reco = Dataset.objects.get(name="Bank reco")
    assert reco.keyed_by_row_id

    upload_file_to_preview(page, site, reco.id, write_csv(tmp_path, "file.csv", RECO_CSV))
    confirm_upload(page)
    page.goto(f"{site}/findata/{reco.id}/")
    table = page.locator("#findata-data")
    expect(table.get_by_role("columnheader", name="Row ID")).to_be_visible()
    expect(table.locator("tbody tr")).to_have_count(3)
