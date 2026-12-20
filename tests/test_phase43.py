"""Phase 43: grouped badges (📋 4 opens a list), who made a dataset / connection and the finer
permission hooks, and the host's saved AI setup."""

from datetime import datetime
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.db import SessionStore
from django.template.loader import render_to_string
from django.test import Client, RequestFactory

from demo.hooks import SESSION_KEY
from findata.actions import record_result
from findata.models import Dataset, DbConnection
from findata.templatetags.findata_tags import mark_groups
from findata.transform.ai.providers import AiSettings
from findata.transform.state import registry

from .conftest import CHART, define
from .test_row_actions import Asking, hook, items, key, pick_of, ravi, send  # noqa: F401

pytestmark = pytest.mark.django_db


def person(name, staff=False) -> Client:
    client = Client()
    user = get_user_model().objects.create_user(name, password="x", is_staff=staff)
    client.force_login(user)
    session = client.session
    session[SESSION_KEY] = "acme"
    session.save()
    return client


@pytest.fixture
def maker_rules(settings):
    """The host's Phase 43 rules: anyone creates; the maker or staff change."""

    def owner_or_staff(request, item):
        return request.user.is_staff or item.created_by == request.user.get_username()

    settings.FINDATA = {
        **settings.FINDATA,
        "CAN_EDIT_DEFINITIONS": lambda request: request.user.is_staff,
        "CAN_CREATE_DATASETS": lambda request: True,
        "CAN_EDIT_DATASET": owner_or_staff,
        "CAN_CREATE_CONNECTIONS": lambda request: True,
        "CAN_EDIT_CONNECTION": owner_or_staff,
    }


# ---------- grouped badges ----------


def mark(pk, action, ref, label="Create task"):
    return SimpleNamespace(
        pk=pk,
        action=action,
        action_label=label,
        ref=ref,
        link=f"/x/{pk}/",
        created_by="ravi",
        created_at=datetime(2026, 12, 20, 10, 0),
    )


def test_one_of_a_kind_shows_its_ref_and_more_show_a_count(settings):
    settings.FINDATA = {**settings.FINDATA, "ACTION_ICONS": {"task": "📋"}}
    marks = [
        mark(1, "approval", "Approval #12", "Send for approval"),
        mark(2, "task", "TSK-0045"),
        mark(3, "task", "TSK-0046"),
        mark(4, "task", "TSK-0051"),
    ]
    groups = mark_groups(marks)
    assert [(g["icon"], len(g["marks"])) for g in groups] == [("📌", 1), ("📋", 3)]
    html = render_to_string("findata/partials/row_marks.html", {"marks": marks})
    assert "📌 Approval #12" in html
    assert "📋 3" in html and 'popovertarget="row-marks-2"' in html and 'id="row-marks-2"' in html
    # the list is a DaisyUI popover dropdown tied to its count: hidden until clicked, opens below it.
    # No display class (card, flex…) on it: one would beat the "hide a closed popover" rule.
    assert 'style="anchor-name:--row-marks-2"' in html
    popover_tag = html.split('<div popover id="row-marks-2"', 1)[1].split(">", 1)[0]
    assert 'style="position-anchor:--row-marks-2"' in popover_tag and 'class="dropdown dropdown-end' in popover_tag
    assert not any(word in popover_tag.split() for word in ("card", "flex", "block", "grid"))
    assert html.count('href="/x/') == 4  # every task is a link in the list
    assert "TSK-0046" in html and "ravi" in html and "20-12-2026" in html


def test_without_icons_every_badge_is_a_pin():
    html = render_to_string(
        "findata/partials/row_marks.html", {"marks": [mark(1, "task", "TSK-1")]}
    )
    assert "📌 TSK-1" in html and "popover" not in html


def test_two_tasks_on_a_row_show_a_count_on_browse(items, ravi, hook, settings):  # noqa: F811
    settings.FINDATA = {**settings.FINDATA, "ACTION_ICONS": {"task": "📋"}}
    for ref in ("TSK-1", "TSK-2"):
        token = pick_of(send(ravi, items, action="task", keys=[key(item_code="I1")], confirmed="1"))
        record_result(Asking(ravi), token, ref=ref, link=f"/tasks/{ref}/")
    page = ravi.get(f"/findata/{items.id}/").content.decode()
    assert "📋 2" in page and 'href="/tasks/TSK-2/"' in page


# ---------- who made a dataset, and who may change it ----------


def test_a_new_dataset_keeps_its_maker(maker_rules):
    ravi_ = person("ravi")
    import json

    response = ravi_.post("/findata/new/save/", {"definition": json.dumps(CHART)})
    assert response.status_code == 302
    assert Dataset.objects.get(name="Chart of Accounts").created_by == "ravi"


def test_the_maker_and_staff_change_a_dataset_others_cannot(maker_rules):
    chart = define("acme", CHART)
    Dataset.objects.filter(pk=chart.pk).update(created_by="ravi")
    ravi_, priya, boss = person("ravi"), person("priya"), person("boss", staff=True)
    assert ravi_.get(f"/findata/{chart.id}/edit/").status_code == 200
    assert boss.get(f"/findata/{chart.id}/edit/").status_code == 200
    refused = priya.get(f"/findata/{chart.id}/edit/")
    assert (
        refused.status_code == 403
        and "Only the person who made Chart of Accounts" in refused.content.decode()
    )
    assert priya.post(f"/findata/{chart.id}/delete/").status_code == 403
    assert priya.get(f"/findata/{chart.id}/rules/new/").status_code == 403
    assert Dataset.objects.filter(pk=chart.pk).exists()
    assert ravi_.post(f"/findata/{chart.id}/delete/").status_code == 302
    assert not Dataset.objects.filter(pk=chart.pk).exists()


def test_copy_from_another_company_is_for_admins_only(maker_rules):
    """FinData can't ask the host who may see another company's dataset, so plain users don't copy."""
    globex = define("globex", CHART)
    plain, admin = person("ravi"), person("amit", staff=True)
    assert f"/findata/new/copy/{globex.id}/" not in plain.get("/findata/new/").content.decode()
    assert plain.get(f"/findata/new/copy/{globex.id}/").status_code == 403
    assert plain.get("/findata/new/blank/").status_code == 200  # other routes stay open
    assert f"/findata/new/copy/{globex.id}/" in admin.get("/findata/new/").content.decode()
    assert admin.get(f"/findata/new/copy/{globex.id}/").status_code == 200


def test_an_old_dataset_without_a_maker_is_for_staff_only(maker_rules):
    chart = define("acme", CHART)  # created_by "" (made before Phase 43)
    assert person("ravi").get(f"/findata/{chart.id}/edit/").status_code == 403
    assert person("boss", staff=True).get(f"/findata/{chart.id}/edit/").status_code == 200


def test_the_list_shows_new_to_all_and_edit_only_on_own_datasets(maker_rules):
    mine, theirs = define("acme", CHART), define("acme", {**CHART, "name": "Items"})
    Dataset.objects.filter(pk=mine.pk).update(created_by="ravi")
    page = person("ravi").get("/findata/")
    rows = {row["name"]: row["can_setup"] for row in page.context["table"].base_queryset}
    assert rows == {"Chart of Accounts": True, "Items": False}
    assert "+ New dataset" in page.content.decode()
    assert theirs.created_by == ""


def test_without_the_new_hooks_it_works_as_before(settings):
    settings.FINDATA = {**settings.FINDATA, "CAN_EDIT_DEFINITIONS": lambda request: False}
    chart = define("acme", CHART)
    ravi_ = person("ravi")
    assert ravi_.get("/findata/new/").status_code == 403
    assert ravi_.get(f"/findata/{chart.id}/edit/").status_code == 403
    assert "+ New dataset" not in ravi_.get("/findata/").content.decode()


# ---------- connections ----------


def saved_connection(name, made_by):
    return DbConnection.objects.create(
        company_key="acme",
        name=name,
        host="db.local",
        database="erp",
        user="reader",
        created_by=made_by,
    )


@pytest.fixture
def servers_on(settings):
    settings.FINDATA = {**settings.FINDATA, "ALLOW_DB_CONNECT": True}


def test_anyone_lists_and_adds_connections_but_changes_only_their_own(maker_rules, servers_on):
    mine, theirs = saved_connection("Mine", "ravi"), saved_connection("Theirs", "priya")
    ravi_ = person("ravi")
    page = ravi_.get("/findata/connections/")
    assert page.status_code == 200
    assert {row["name"]: row["can_change"] for row in page.context["table"].base_queryset} == {
        "Mine": True,
        "Theirs": False,
    }
    assert ravi_.get("/findata/connections/new/").status_code == 200
    assert ravi_.get(f"/findata/connections/{mine.id}/").status_code == 200
    assert ravi_.get(f"/findata/connections/{theirs.id}/").status_code == 403
    assert ravi_.post(f"/findata/connections/{theirs.id}/delete/").status_code == 403
    assert DbConnection.objects.filter(pk=theirs.pk).exists()
    assert person("boss", staff=True).get(f"/findata/connections/{theirs.id}/").status_code == 200


def test_a_connection_in_use_is_not_deleted(maker_rules, servers_on):
    server = saved_connection("Tally", "ravi")
    chart = define("acme", CHART)
    Dataset.objects.filter(pk=chart.pk).update(remembered_source={"connection": server.id})
    ravi_ = person("ravi")
    page = ravi_.get(f"/findata/connections/{server.id}/delete/")
    assert (
        page.context["used_by"] == ["Chart of Accounts"]
        and "can't be deleted" in page.content.decode()
    )
    ravi_.post(f"/findata/connections/{server.id}/delete/")
    assert DbConnection.objects.filter(pk=server.pk).exists()
    Dataset.objects.filter(pk=chart.pk).update(remembered_source={})
    assert ravi_.post(f"/findata/connections/{server.id}/delete/").status_code == 302
    assert not DbConnection.objects.filter(pk=server.pk).exists()


# ---------- the saved AI setup ----------


def asking(name="ravi"):
    request = RequestFactory().get("/findata/")
    request.user = get_user_model().objects.create_user(name, password="x")
    request.session = SessionStore()
    request.session[SESSION_KEY] = "acme"
    request.session.save()
    return request


def test_the_saved_ai_setup_is_used_when_none_was_typed(settings):
    saved = {"provider": "claude", "model": "claude-sonnet-5-5", "api_key": "sk-saved"}
    settings.FINDATA = {**settings.FINDATA, "AI_SETTINGS": lambda request: saved}
    found = registry.ai_settings_for(asking())
    assert (found.provider, found.model, found.api_key, found.saved) == (
        "claude",
        "claude-sonnet-5-5",
        "sk-saved",
        True,
    )


def test_a_key_typed_in_the_session_wins_and_a_deleted_key_stops(settings):
    saved = {"provider": "claude", "model": "m", "api_key": "sk-saved"}
    settings.FINDATA = {**settings.FINDATA, "AI_SETTINGS": lambda request: saved}
    request = asking()
    store, _ = registry.for_request(request, create=True)
    assert store.ai_settings.api_key == "sk-saved"  # filled from the host
    settings.FINDATA = {**settings.FINDATA, "AI_SETTINGS": lambda request: None}
    store, _ = registry.for_request(request)
    assert store.ai_settings is None  # deleted in the host: gone at once
    store.ai_settings = AiSettings("claude", api_key="sk-typed", model="m")
    settings.FINDATA = {**settings.FINDATA, "AI_SETTINGS": lambda request: saved}
    store, _ = registry.for_request(request)
    assert store.ai_settings.api_key == "sk-typed"
    assert registry.ai_settings_for(request).api_key == "sk-typed"


def test_no_hook_a_switched_off_provider_or_a_failing_hook_means_none(settings):
    assert registry.ai_settings_for(asking("a")) is None
    settings.FINDATA = {
        **settings.FINDATA,
        "AI_SETTINGS": lambda request: {"provider": "nope", "model": "m", "api_key": "k"},
    }
    assert registry.ai_settings_for(asking("b")) is None

    def broken(request):
        raise RuntimeError("host down")

    settings.FINDATA = {**settings.FINDATA, "AI_SETTINGS": broken}
    assert registry.ai_settings_for(asking("c")) is None
