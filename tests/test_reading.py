"""Phase 37: reading FinData from another app (findata/reading.py): datasets from PostgreSQL,
workspace tables after their steps, company checks, clear errors. Read-only."""

import copy
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pandas as pd
import pytest
from django.utils import timezone

from demo.hooks import SESSION_KEY
from findata import reading
from findata.core.store import ServerBusy
from findata.models import Workspace, WorkspaceVersion
from findata.reading import FinDataReadError
from findata.transform.engine.pipeline import make_step
from findata.transform.engine.workspace import NamedFrame
from findata.transform.state import TransformStore, registry
from findata.transform.workspaces import save_tables, state_of
from findata.transform_workspaces import version_file

from .conftest import define
from .test_browse import ITEMS, ITEMS_CSV
from .test_browse import load as load_items
from .test_follow_ups import DAY1, DAY2, OUTSTANDING
from .test_follow_ups import load as load_report
from .test_periodic import upload_folder  # noqa: F401

pytestmark = pytest.mark.django_db

D = date.fromisoformat


def asking(company="acme"):
    """A request as the host gives it: the company sits in the session."""
    return SimpleNamespace(session={SESSION_KEY: company} if company else {})


@pytest.fixture
def items(acme):
    dataset = define("acme", ITEMS)
    load_items(acme, dataset, ITEMS_CSV)
    return dataset


@pytest.fixture
def report(acme):
    dataset = define("acme", copy.deepcopy(OUTSTANDING))
    load_report(acme, dataset, DAY1, D("2026-04-01"))
    load_report(acme, dataset, DAY2, D("2026-04-02"))
    return dataset


# ---------- datasets ----------


def test_rows_are_a_queryset_that_filters_in_postgres(items):
    found = reading.dataset_rows(asking(), "items")
    assert found.count() == 3
    assert [row.item_name for row in found.filter(qty__gt=10).order_by("item_code")] == [
        "Copper wire",
        "Domestic pipe",
    ]


def test_the_dataset_name_works_as_well_as_the_table_name(items):
    assert reading.dataset_rows(asking(), "Items").count() == 3


def test_frame_has_column_names_and_system_columns_with_exact_money(items):
    frame = reading.dataset_frame(asking(), "items").sort_values("item_code")
    assert list(frame.columns) == [
        "item_code", "item_name", "qty", "price", "active", "since", "_batch_id", "_updated_at",
    ]  # fmt: skip
    assert frame["price"].tolist() == [Decimal("1500.25"), Decimal("250.00"), Decimal("99.50")]
    assert frame["_batch_id"].notna().all()


def test_frame_with_labels_shows_display_headings(items):
    frame = reading.dataset_frame(asking(), "items", labels=True)
    assert list(frame.columns)[:2] == ["Item code", "Item name"]
    assert "Upload batch" in frame.columns


def test_a_dated_dataset_gives_the_latest_date_unless_asked(report):
    latest = reading.dataset_frame(asking(), "outstanding")
    assert set(latest["_as_of_date"]) == {D("2026-04-02")} and len(latest) == 7
    first = reading.dataset_rows(asking(), "outstanding", as_of=D("2026-04-01"))
    assert first.count() == 5
    assert reading.dataset_rows(asking(), "outstanding", as_of="all").count() == 12


def test_follow_up_rows_are_all_seen_with_their_system_columns(report):
    frame = reading.dataset_frame(asking(), "outstanding")
    assert len(frame) == 7  # no per-person filter
    assert {"row_id", "allotted_to", "remarks", "_owner", "_owner_by_hand", "_recheck"} <= set(
        frame.columns
    )


def test_a_date_with_no_rows_is_a_clear_error(report):
    with pytest.raises(FinDataReadError, match="no rows for 05-04-2026"):
        reading.dataset_rows(asking(), "outstanding", as_of=D("2026-04-05"))


def test_as_of_on_an_undated_dataset_is_refused(items):
    with pytest.raises(FinDataReadError, match="not kept by date"):
        reading.dataset_rows(asking(), "items", as_of=D("2026-04-01"))


def test_unknown_dataset_names_the_company(items):
    with pytest.raises(FinDataReadError, match="Dataset 'sale' not found for company ACME Ltd"):
        reading.dataset_rows(asking(), "sale")


def test_another_companys_dataset_is_not_found(items):
    with pytest.raises(FinDataReadError, match="not found for company Globex"):
        reading.dataset_rows(asking("globex"), "items")


def test_no_company_selected_is_refused(items):
    with pytest.raises(FinDataReadError, match="No company is selected"):
        reading.dataset_rows(asking(None), "items")


def test_a_background_job_names_the_company(items):
    assert reading.dataset_rows(None, "items", company_key="acme").count() == 3
    with pytest.raises(FinDataReadError, match="Say which company"):
        reading.dataset_rows(None, "items")


def test_company_key_must_match_the_requests_company(items):
    with pytest.raises(FinDataReadError, match="not the current company"):
        reading.dataset_rows(asking(), "items", company_key="globex")


def test_a_defined_dataset_with_no_table_is_a_clear_error(db):
    dataset = define("acme", ITEMS)
    from tests.conftest import sql

    sql(f'DROP TABLE "{dataset.schema}"."{dataset.table_name}"')
    with pytest.raises(FinDataReadError, match="has no table yet"):
        reading.dataset_rows(asking(), "items")


def test_list_datasets(items, report):
    assert reading.list_datasets(asking()) == ["items", "outstanding"]
    assert reading.list_datasets(asking("globex")) == []


# ---------- workspaces ----------


@pytest.fixture(autouse=True)
def workspace_dir(settings, tmp_path):
    settings.FINDATA = {**settings.FINDATA, "WORKSPACE_DIR": str(tmp_path / "ws")}
    registry.discard_all()
    reading._built.clear()
    yield
    registry.discard_all()
    reading._built.clear()


SALES = pd.DataFrame({"customer": ["Ravi", "Meena", "Ravi"], "amount": [100, 50, 25]})
BY_CUSTOMER = make_step(
    "groupby_aggregate",
    {"source": "sales"},
    {"group_by": ["customer"], "value_columns": ["amount"], "aggregation": "sum"},
    "new",
    "by_customer",
)


def save_version(version, frames, steps):
    """Save a version the way Transform does: input tables to DuckDB, the rest as JSON."""
    work = TransformStore()
    work.uploads = {name: NamedFrame(name=name, frame=frame) for name, frame in frames.items()}
    work.steps = steps
    tables = save_tables(version_file(version), work, {})
    version.state = state_of(work, tables)
    version.saved_at = timezone.now()
    version.save()
    work.close()


@pytest.fixture
def recon(db):
    workspace = Workspace.objects.create(company_key="acme", name="Bank recon")
    version = WorkspaceVersion.objects.create(workspace=workspace, name="March")
    save_version(version, {"sales": SALES}, [BY_CUSTOMER])
    return workspace


def test_a_workspace_table_comes_after_the_steps_ran(recon):
    table = reading.workspace_table(asking(), "bank recon", "by_customer")
    assert dict(zip(table["customer"], table["sum of amount"])) == {"Meena": 50, "Ravi": 125}


def test_all_tables_by_name_input_and_made_by_steps(recon):
    tables = reading.workspace_tables(asking(), "Bank recon")
    assert set(tables) == {"sales", "by_customer"} and len(tables["sales"]) == 3


def test_tables_handed_out_are_copies(recon):
    handed_out = reading.workspace_table(asking(), "Bank recon", "sales")
    handed_out.loc[0, "amount"] = 999
    assert reading.workspace_table(asking(), "Bank recon", "sales")["amount"].tolist() == [
        100, 50, 25,
    ]  # fmt: skip


def test_a_named_version_is_read(recon):
    recon.versions.update(is_current=False)
    april = WorkspaceVersion.objects.create(workspace=recon, number=2, name="April")
    save_version(april, {"sales": SALES.head(1)}, [BY_CUSTOMER])
    assert len(reading.workspace_table(asking(), "Bank recon", "sales")) == 1
    assert len(reading.workspace_table(asking(), "Bank recon", "sales", version="march")) == 3


def test_the_tables_are_built_once_until_the_next_save(recon, monkeypatch):
    built = []
    real = reading._build
    monkeypatch.setattr(reading, "_build", lambda version: built.append(1) or real(version))
    reading.workspace_table(asking(), "Bank recon", "sales")
    reading.workspace_table(asking(), "Bank recon", "by_customer")
    assert len(built) == 1
    save_version(recon.current, {"sales": SALES.head(2)}, [BY_CUSTOMER])
    assert len(reading.workspace_table(asking(), "Bank recon", "sales")) == 2
    assert len(built) == 2


def test_unknown_table_lists_the_tables(recon):
    with pytest.raises(FinDataReadError, match="no table 'recon'. Tables: sales, by_customer"):
        reading.workspace_table(asking(), "Bank recon", "recon")


def test_unknown_version_lists_the_versions(recon):
    with pytest.raises(FinDataReadError, match="no version 'May'. Versions: March"):
        reading.workspace_tables(asking(), "Bank recon", version="May")


def test_a_workspace_never_saved_is_a_clear_error(db):
    workspace = Workspace.objects.create(company_key="acme", name="GST")
    WorkspaceVersion.objects.create(workspace=workspace)
    with pytest.raises(FinDataReadError, match="'GST' has no saved version yet"):
        reading.workspace_tables(asking(), "GST")


def test_another_companys_workspace_is_not_found(recon):
    with pytest.raises(FinDataReadError, match="'Bank recon' not found for company Globex"):
        reading.workspace_tables(asking("globex"), "Bank recon")


def test_a_failed_step_says_which(db):
    workspace = Workspace.objects.create(company_key="acme", name="Broken")
    version = WorkspaceVersion.objects.create(workspace=workspace)
    bad = copy.deepcopy(BY_CUSTOMER)
    bad["params"]["value_columns"] = ["price"]
    save_version(version, {"sales": SALES}, [bad])
    with pytest.raises(FinDataReadError, match="step 1 .* failed"):
        reading.workspace_tables(asking(), "Broken")
    assert not registry._stores  # the half-built tables are let go


def test_memory_full_is_a_clear_error(recon, monkeypatch):
    def full():
        raise ServerBusy("The server is busy (its memory is full). Please try again.")

    monkeypatch.setattr(registry, "check_capacity", full)
    with pytest.raises(FinDataReadError, match="server is busy"):
        reading.workspace_tables(asking(), "Bank recon")


def test_reading_changes_nothing_in_the_workspace(recon):
    before = Workspace.objects.values().get(pk=recon.pk)
    reading.workspace_tables(asking(), "Bank recon")
    assert Workspace.objects.values().get(pk=recon.pk) == before


def test_list_workspaces(recon):
    Workspace.objects.create(company_key="acme", name="Adjustments")
    Workspace.objects.create(company_key="globex", name="Other")
    assert reading.list_workspaces(asking()) == ["Adjustments", "Bank recon"]


# ---------- review fixes ----------


def test_all_dates_is_fine_on_an_undated_dataset(items):
    assert reading.dataset_rows(asking(), "items", as_of="all").count() == 3


def test_labels_that_clash_get_the_column_name(db):
    from .conftest import col

    payload = {
        "name": "Twins",
        "kind": "master",
        "description": "",
        "columns": [col("Code", is_key=True), col("Amount", "decimal"), col("Updated at")],
    }
    dataset = define("acme", payload)
    dataset.columns.filter(name="code").update(label="amount")  # two "Amount" headings
    headings = list(reading.dataset_frame(asking(), "twins", labels=True).columns)
    assert headings[:2] == ["amount (code)", "Amount (amount)"]
    assert "Updated at (updated_at)" in headings and "Updated at (_updated_at)" in headings


def test_a_missing_company_setting_is_a_read_error(items, settings):
    settings.FINDATA = {**settings.FINDATA, "GET_COMPANY": None}
    with pytest.raises(FinDataReadError, match="GET_COMPANY"):
        reading.dataset_rows(asking(), "items")


def test_saved_work_that_cannot_be_replayed_is_a_read_error(recon, monkeypatch):
    def broken(store, frames, state):
        raise KeyError("rule")

    monkeypatch.setattr(reading, "restore", broken)
    with pytest.raises(FinDataReadError, match="can't be rebuilt"):
        reading.workspace_tables(asking(), "Bank recon")
    assert not registry._stores


def test_tables_stay_whole_when_the_store_is_let_go_meanwhile(recon):
    version = recon.current
    tables = reading._tables_of(version)
    registry.discard_all()  # e.g. another reader saw a newer save, or an idle sweep
    assert set(tables) == {"sales", "by_customer"} and len(tables["sales"].frame) == 3
    assert len(reading.workspace_table(asking(), "Bank recon", "sales")) == 3  # rebuilt
