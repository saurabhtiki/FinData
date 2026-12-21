"""Phase 44: the host's buttons for a whole dataset or workspace (FINDATA["ITEM_ACTIONS"]), e.g.
"Create task" and "Tasks & approvals (3)", drawn in the dataset header and the workspace bar."""

import pytest

from findata import actions

from .test_row_actions import items, ravi  # noqa: F401
from .test_workspace_row_actions import alice, workspaces_on  # noqa: F401
from tests.test_workspace_versions import started
from tests.test_workspaces import page

pytestmark = pytest.mark.django_db

asked = []


def buttons(request, kind, item):
    asked.append((kind, item.name))
    return [
        {"key": "task", "label": "Create task", "url": f"/tasks/new/?{kind}={item.pk}", "tip": "A task about it"},
        {"key": "list", "label": "Tasks & approvals", "url": "/actions/", "count": 3},
        {"key": "bad", "label": "Bad", "url": "javascript:alert(1)"},  # left out
        {"key": "none", "label": "Nothing yet", "url": "/none/", "count": "x"},  # count left out
    ]


def broken(request, kind, item):
    raise RuntimeError("host bug")


@pytest.fixture
def hook(settings):
    asked.clear()
    settings.FINDATA = {**settings.FINDATA, "ITEM_ACTIONS": buttons}


def test_no_hook_no_buttons(items, ravi):
    shown = ravi.get(f"/findata/{items.id}/").content.decode()
    assert "Create task" not in shown


def test_the_dataset_header_shows_the_buttons_on_every_tab(items, ravi, hook):
    for tab in ("", "changes/", "history/"):
        shown = ravi.get(f"/findata/{items.id}/{tab}").content.decode()
        assert f'href="/tasks/new/?dataset={items.pk}"' in shown and 'target="_blank"' not in shown
        assert "Tasks &amp; approvals" in shown and ">3</span>" in shown
        assert "javascript:" not in shown and "Nothing yet" in shown
    assert ("dataset", items.name) in asked


def test_a_failing_hook_does_not_break_the_page(items, ravi, settings):
    settings.FINDATA = {**settings.FINDATA, "ITEM_ACTIONS": broken}
    response = ravi.get(f"/findata/{items.id}/")
    assert response.status_code == 200 and "Create task" not in response.content.decode()


def test_the_open_workspace_shows_the_buttons(alice, workspaces_on, hook):
    space, _ = started(alice, workspaces_on)
    shown = page(alice, space)
    assert "Create task" in shown and "?workspace=" in shown
    assert ("workspace", "Bank recon") in asked


def test_counts_are_whole_numbers_or_none():
    assert actions._count(3) == 3 and actions._count("4") == 4
    assert actions._count(None) is None and actions._count("x") is None and actions._count(-2) == 0
