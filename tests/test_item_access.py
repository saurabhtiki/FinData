"""Phase 39: who may see or change each dataset and workspace (findata/access.py).

The host's ITEM_ACCESS hook answers {id: "view" | "edit"} per kind; a missing id = no access,
None = everything (Edit). Here the hook reads GRANTS, which each test fills."""

from types import SimpleNamespace

import pytest

from demo.hooks import SESSION_KEY
from findata import access, approvals, follow_ups, reading, tasks, transform_company
from findata.models import Workspace, WorkspaceVersion
from findata.transform.company_data import DatasetGone

from .conftest import CHART, define

pytestmark = pytest.mark.django_db

GRANTS = {}  # kind -> {id: level}, or kind missing -> None (all, Edit)


def item_access(request, kind):
    return GRANTS.get(kind)


def access_url(request, kind, pk):
    return f"/who/{kind}/{pk}/"


@pytest.fixture(autouse=True)
def hook(settings):
    GRANTS.clear()
    settings.FINDATA = {
        **settings.FINDATA,
        "ITEM_ACCESS": item_access,
        "ACCESS_URL": access_url,
    }
    yield
    GRANTS.clear()


@pytest.fixture
def chart(db):
    return define("acme", CHART)


@pytest.fixture
def debtors(db):
    return define("acme", {**CHART, "name": "Debtors"})


def asking(company="acme"):
    return SimpleNamespace(session={SESSION_KEY: company}, user=None)


# ---------- the helper ----------


def test_no_hook_means_every_item_is_edit(settings, chart):
    settings.FINDATA = {**settings.FINDATA, "ITEM_ACCESS": None}
    request = asking()
    assert access.level(request, access.DATASET, chart.pk) == access.EDIT
    assert access.can_change(request, access.DATASET, chart.pk)


def test_missing_id_is_no_access_and_view_cannot_change(chart, debtors):
    GRANTS[access.DATASET] = {chart.pk: "view"}
    request = asking()
    assert access.level(request, access.DATASET, chart.pk) == access.VIEW
    assert access.level(request, access.DATASET, debtors.pk) is None
    assert not access.can_change(request, access.DATASET, chart.pk)


def test_edit_needs_the_company_upload_right_too(settings, chart):
    GRANTS[access.DATASET] = {chart.pk: "edit"}
    settings.FINDATA = {**settings.FINDATA, "CAN_UPLOAD": lambda request: False}
    assert not access.can_change(asking(), access.DATASET, chart.pk)


def test_a_background_job_reads_everything(chart):
    GRANTS[access.DATASET] = {}
    assert access.level(None, access.DATASET, chart.pk) == access.EDIT


def test_the_hook_is_asked_once_per_request(settings, chart):
    calls = []

    def counting(request, kind):
        calls.append(kind)
        return {chart.pk: "view"}

    settings.FINDATA = {**settings.FINDATA, "ITEM_ACCESS": counting}
    request = asking()
    for _ in range(3):
        access.level(request, access.DATASET, chart.pk)
    assert calls == ["dataset"]


# ---------- dataset pages ----------


def test_the_list_shows_only_granted_datasets(acme, chart, debtors):
    GRANTS[access.DATASET] = {chart.pk: "view"}
    html = acme.get("/findata/").content.decode()
    assert "Chart of Accounts" in html
    assert "Debtors" not in html


def test_a_hidden_dataset_is_not_found(acme, chart):
    GRANTS[access.DATASET] = {}
    assert acme.get(f"/findata/{chart.pk}/").status_code == 404


def test_view_opens_the_data_but_not_upload(acme, chart):
    GRANTS[access.DATASET] = {chart.pk: "view"}
    page = acme.get(f"/findata/{chart.pk}/")
    assert page.status_code == 200
    assert f"/findata/{chart.pk}/upload/" not in page.content.decode()
    assert acme.get(f"/findata/{chart.pk}/upload/").status_code == 403


def test_edit_opens_upload_and_shows_the_people_button(acme, chart):
    GRANTS[access.DATASET] = {chart.pk: "edit"}
    assert acme.get(f"/findata/{chart.pk}/upload/").status_code == 200
    assert f"/who/dataset/{chart.pk}/" in acme.get(f"/findata/{chart.pk}/").content.decode()


def test_view_is_enough_to_send_for_approval(settings, chart, debtors):
    settings.FINDATA = {**settings.FINDATA, "REQUEST_APPROVAL": lambda request, approval: "/a/1/"}
    GRANTS[access.DATASET] = {chart.pk: "view"}
    request = asking()
    assert approvals.can_send(request, chart.pk)
    assert not approvals.can_send(request, debtors.pk)


# ---------- workspaces ----------


@pytest.fixture
def recon(db, settings, tmp_path):
    settings.FINDATA = {**settings.FINDATA, "WORKSPACE_DIR": str(tmp_path)}
    workspace = Workspace.objects.create(company_key="acme", name="Bank recon")
    WorkspaceVersion.objects.create(workspace=workspace)
    return workspace


@pytest.fixture
def gst(recon):
    workspace = Workspace.objects.create(company_key="acme", name="Payroll review")
    WorkspaceVersion.objects.create(workspace=workspace)
    return workspace


def test_the_workspace_list_shows_only_granted_ones(acme, recon, gst):
    GRANTS[access.WORKSPACE] = {recon.pk: "view"}
    html = acme.get("/findata/workspaces/").content.decode()
    assert "Bank recon" in html
    assert "Payroll review" not in html
    assert f"/findata/workspaces/{recon.pk}/rename/" not in html  # View: no Rename


def test_a_hidden_workspace_and_its_dashboards_are_not_found(acme, recon):
    GRANTS[access.WORKSPACE] = {}
    assert acme.get(f"/findata/workspaces/{recon.pk}/dashboards/").status_code == 404
    assert acme.get(f"/findata/workspaces/{recon.pk}/ask/").status_code == 404


def test_view_on_a_workspace_may_not_rename_it(acme, recon):
    GRANTS[access.WORKSPACE] = {recon.pk: "view"}
    assert acme.get(f"/findata/workspaces/{recon.pk}/dashboards/").status_code == 200
    answer = acme.post(f"/findata/workspaces/{recon.pk}/rename/", {"name": "Mine"})
    assert answer.status_code == 403
    recon.refresh_from_db()
    assert recon.name == "Bank recon"


def test_edit_on_a_workspace_may_rename_it(acme, recon):
    GRANTS[access.WORKSPACE] = {recon.pk: "edit"}
    acme.post(f"/findata/workspaces/{recon.pk}/rename/", {"name": "Bank recon 2"})
    recon.refresh_from_db()
    assert recon.name == "Bank recon 2"


# ---------- other apps reading FinData (reading.py) ----------


def test_reading_lists_only_what_the_person_may_see(chart, debtors, recon, gst):
    GRANTS[access.DATASET] = {chart.pk: "view"}
    GRANTS[access.WORKSPACE] = {gst.pk: "view"}
    assert reading.list_datasets(asking()) == [chart.table_name]
    assert reading.list_workspaces(asking()) == ["Payroll review"]
    assert len(reading.list_datasets(None, company_key="acme")) == 2  # a background job


def test_reading_a_hidden_dataset_says_not_found(debtors):
    GRANTS[access.DATASET] = {}
    with pytest.raises(reading.FinDataReadError, match="not found"):
        reading.dataset_rows(asking(), "Debtors")


# ---------- Transform's company data ----------


def transform_request(space=""):
    request = asking()
    request.headers = {"X-Transform-Space": space} if space else {}
    request.GET = {}
    return request


def test_transform_offers_only_visible_datasets(chart, debtors):
    GRANTS[access.DATASET] = {debtors.pk: "view"}
    names = [item["name"] for item in transform_company.datasets(transform_request())]
    assert names == ["Debtors"]
    with pytest.raises(DatasetGone):
        transform_company._dataset(transform_request(), "Chart of Accounts")


def test_a_workspace_may_read_again_a_dataset_it_already_uses(monkeypatch, chart, recon):
    """Decision 4: the workspace grant wins, so its Update still reads Chart of Accounts."""
    version = recon.current
    version.state = {
        "tables": [{"input_source": {"type": "company", "dataset": "Chart of Accounts"}}]
    }
    version.save()
    GRANTS[access.DATASET] = {}
    GRANTS[access.WORKSPACE] = {recon.pk: "edit"}
    monkeypatch.setattr("findata.transform.state.space_of", lambda request: f"w{recon.pk}")
    assert transform_company._dataset(transform_request(), "chart of accounts") == chart
    GRANTS[access.WORKSPACE] = {}  # no access to the workspace either -> not found
    with pytest.raises(DatasetGone):
        transform_company._dataset(transform_request(), "chart of accounts")


# ---------- people pickers get the dataset ----------


def test_people_hooks_get_the_dataset_and_old_hooks_still_work(settings, chart):
    seen = []

    def new_style(request, dataset_id=None):
        seen.append(dataset_id)
        return [("1", "Ravi")]

    def old_style(request):
        return [("2", "Meena")]

    settings.FINDATA = {**settings.FINDATA, "TASK_PEOPLE": new_style, "FOLLOW_UP_PEOPLE": old_style}
    assert tasks.people(asking(), chart.pk) == [("1", "Ravi")]
    assert seen == [chart.pk]
    assert follow_ups.people(asking(), chart.pk) == [("2", "Meena")]
