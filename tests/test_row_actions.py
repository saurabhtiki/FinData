"""Phase 38: row actions. Tick rows on Browse, Follow-ups or Findings → Actions ▾ → the host's
page opens with ?pick=…; it reads the pick and reports what it made, which shows as a badge."""

import copy
import json
from datetime import date, timedelta

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from demo.hooks import SESSION_KEY
from findata import actions
from findata.actions import RowActionError, read_pick, record_result, remove_result
from findata.models import RowActionMark, RowPick, Rule
from findata.rules import engine

from .conftest import define
from .test_browse import ITEMS, ITEMS_CSV
from .test_browse import load as load_items
from .test_follow_ups import DAY1, DAY2, OUTSTANDING
from .test_follow_ups import load as load_report
from .test_periodic import upload_folder  # noqa: F401

pytestmark = pytest.mark.django_db

D = date.fromisoformat
NOTE = {"key": "note", "label": "Make a note", "url": "/demo/note/", "tip": "A note"}
TASK = {"key": "task", "label": "Create task", "url": "/tasks/new/?from=findata"}


def two_actions(request, dataset, screen):
    return [NOTE, TASK]


@pytest.fixture
def hook(settings):
    settings.FINDATA = {**settings.FINDATA, "ROW_ACTIONS": two_actions}


def sign_in(client, name="ravi", company="acme", staff=True):
    user = get_user_model().objects.create_user(name, password="x", is_staff=staff)
    client.force_login(user)
    session = client.session
    session[SESSION_KEY] = company
    session.save()
    return user


@pytest.fixture
def ravi(client):
    sign_in(client)
    return client


@pytest.fixture
def items(ravi):
    dataset = define("acme", ITEMS)
    load_items(ravi, dataset, ITEMS_CSV)
    return dataset


@pytest.fixture
def report(ravi):
    dataset = define("acme", copy.deepcopy(OUTSTANDING))
    load_report(ravi, dataset, DAY1, D("2026-04-01"))
    load_report(ravi, dataset, DAY2, D("2026-04-02"))
    return dataset


def key(**values) -> str:
    return json.dumps(values, sort_keys=True)


def first_key(dataset, day="2026-04-02"):
    """The key (as the page sends it) and label of the first row on that date."""
    from findata import browse

    row = browse.rows(dataset).filter(_as_of_date=day).order_by("row_id").first()
    return browse.key_json(browse.row_key(dataset, row)), f"{day} | {row.row_id}"


def send(client, dataset, action="note", **form):
    return client.post(f"/findata/{dataset.id}/row-actions/send/", {"action": action, **form})


def pick_of(response) -> str:
    assert response.status_code == 302, response.content.decode()[:500]
    return response.url.split("pick=")[1]


class Asking:
    """The host page's request: the signed-in user, the company in the session."""

    def __init__(self, client):
        self.session = client.session
        self.user = get_user_model().objects.get(pk=client.session["_auth_user_id"])


# ---------- the menu ----------


def test_no_hook_no_menu_and_no_tick_boxes(items, ravi):
    page = ravi.get(f"/findata/{items.id}/").content.decode()
    assert "Actions ▾" not in page and 'name="row_tick"' not in page


def test_browse_shows_the_hooks_actions_and_tick_boxes(items, ravi, hook):
    page = ravi.get(f"/findata/{items.id}/").content.decode()
    assert "Make a note" in page and "Create task" in page
    assert page.count('name="row_tick"') == 3
    assert 'target="_blank"' not in page  # the host's page opens in the same tab


def test_the_hook_gets_the_table_name_and_screen_and_bad_entries_are_left_out(
    items, ravi, settings
):
    asked = []

    def hook_(request, dataset, screen):
        asked.append((dataset, screen))
        return [
            NOTE,
            {"key": "Bad Key", "label": "x", "url": "/x/"},
            {**TASK, "url": "javascript:x"},
        ]

    settings.FINDATA = {**settings.FINDATA, "ROW_ACTIONS": hook_}
    page = ravi.get(f"/findata/{items.id}/").content.decode()
    assert asked == [("items", "browse")]
    assert "Make a note" in page and "Create task" not in page and 'value="Bad Key"' not in page


def test_a_failing_hook_leaves_the_page_working(items, ravi, settings):
    def broken(request, dataset, screen):
        raise RuntimeError("host is down")

    settings.FINDATA = {**settings.FINDATA, "ROW_ACTIONS": broken}
    response = ravi.get(f"/findata/{items.id}/")
    assert response.status_code == 200 and "Actions ▾" not in response.content.decode()


# ---------- sending ----------


def test_ticked_rows_make_a_pick_and_open_the_host_page(items, ravi, hook):
    response = send(ravi, items, keys=[key(item_code="I1"), key(item_code="I3")])
    assert response.url.startswith("/demo/note/?pick=")
    pick = RowPick.objects.get(token=pick_of(response))
    assert (pick.action, pick.action_label, pick.screen) == ("note", "Make a note", "browse")
    assert [row["label"] for row in pick.rows] == ["I1", "I3"]
    assert pick.rows[0]["values"]["price"] == "1500.25"  # exact, as text
    assert pick.rows[0]["values"]["since"] == "2026-04-01"
    assert pick.columns[0] == ["item_code", "Item code"]


def test_the_pick_code_is_added_to_a_url_with_a_query(items, ravi, hook):
    response = send(ravi, items, action="task", keys=[key(item_code="I1")])
    assert response.url.startswith("/tasks/new/?from=findata&pick=")


def test_all_matching_rows_follow_the_tables_filters(items, ravi, hook):
    response = send(ravi, items, all="1", filters="q=pipe")
    pick = RowPick.objects.get(token=pick_of(response))
    assert [row["label"] for row in pick.rows] == ["I2"]


def test_more_than_the_limit_is_refused(items, ravi, hook, monkeypatch):
    monkeypatch.setattr(actions, "MAX_ROWS", 2)
    response = send(ravi, items, all="1")
    assert response.status_code == 400
    assert "More than 2 rows match" in response.content.decode()
    assert not RowPick.objects.exists()


def test_nothing_ticked_and_unknown_actions_are_refused(items, ravi, hook):
    assert "No rows were ticked" in send(ravi, items).content.decode()
    refused = send(ravi, items, action="delete_all", keys=[key(item_code="I1")])
    assert refused.status_code == 403 and "available to you" in refused.content.decode()


def test_the_copy_is_what_was_seen_at_click_time(items, ravi, hook):
    token = pick_of(send(ravi, items, keys=[key(item_code="I1")]))
    load_items(
        ravi,
        items,
        "Item Code,Item Name,Qty,Price,Active,Since\nI1,Copper wire,12,9.99,Yes,01-04-2026\n",
    )
    assert read_pick(Asking(ravi), token).rows[0]["values"]["price"] == "1500.25"


def test_follow_ups_send_ticked_rows_with_the_as_of_date_in_the_label(report, ravi, hook):
    page = ravi.get(f"/findata/{report.id}/follow-ups/").content.decode()
    assert "Make a note" in page
    row_key, label = first_key(report)
    response = send(ravi, report, screen="follow_ups", keys=[row_key])
    pick = RowPick.objects.get(token=pick_of(response))
    assert pick.screen == "follow_ups"
    assert pick.rows[0]["label"] == label
    assert pick.rows[0]["values"]["party"] == "abc"


# ---------- findings ----------


@pytest.fixture
def cheap(items):
    rule = Rule.objects.create(
        company_key="acme",
        dataset=items,
        kind=Rule.FLAG,
        name="Few in stock",
        sql="SELECT _row_key AS row_key, 'only ' || qty AS message FROM \"Items\" WHERE qty < 20",
    )
    engine.run_rule(rule)
    return rule


def test_findings_get_tick_boxes_and_send_their_message(items, cheap, ravi, hook):
    page = ravi.get(f"/findata/{items.id}/rules/{cheap.id}/").content.decode()
    assert 'name="finding_tick"' in page and "Make a note" in page
    ids = list(cheap.findings.order_by("row_key").values_list("id", flat=True))
    response = send(ravi, items, screen="findings", rule=cheap.id, findings=ids)
    rows = read_pick(Asking(ravi), pick_of(response)).rows
    assert [row["label"] for row in rows] == ["I1", "I3"]
    assert (
        rows[0]["finding"]["message"] == "only 12" and rows[0]["finding"]["rule"] == "Few in stock"
    )
    assert rows[0]["key"] == {"item_code": "I1"}


def test_another_rules_findings_are_ignored(items, cheap, ravi, hook):
    response = send(ravi, items, screen="findings", rule=cheap.id + 999, findings=[1, 2])
    assert "No rows were ticked" in response.content.decode()


def test_a_finding_and_its_browse_row_share_one_label(report, ravi, hook):
    """The badge must show on both screens: the rule's row text = actions.row_label."""
    rule = Rule.objects.create(
        company_key="acme",
        dataset=report,
        name="Big",
        sql='SELECT _row_key AS row_key FROM "Outstanding" WHERE amount >= 60',
    )
    engine.run_rule(rule)
    from findata import browse

    labels = {actions.row_label(report, row) for row in browse.rows(report).filter(amount__gte=60)}
    assert labels and set(rule.findings.values_list("row_key", flat=True)) == labels


# ---------- the host page: read_pick ----------


def test_read_pick_gives_rows_columns_and_who(items, ravi, hook):
    pick = read_pick(Asking(ravi), pick_of(send(ravi, items, keys=[key(item_code="I2")])))
    assert (pick.dataset, pick.dataset_name, pick.user_name) == ("items", "Items", "ravi")
    assert pick.screen_label == "Browse"
    assert pick.rows[0]["key"] == {"item_code": "I2"}


def test_someone_else_cannot_read_the_pick(items, ravi, hook):
    token = pick_of(send(ravi, items, keys=[key(item_code="I2")]))
    amit = Client()
    sign_in(amit, "amit")
    with pytest.raises(RowActionError, match="isn't yours or has expired"):
        read_pick(Asking(amit), token)


def test_another_company_cannot_read_the_pick(items, ravi, hook):
    token = pick_of(send(ravi, items, keys=[key(item_code="I2")]))
    session = ravi.session
    session[SESSION_KEY] = "globex"
    session.save()
    with pytest.raises(RowActionError, match="isn't yours"):
        read_pick(Asking(ravi), token)


def test_a_pick_expires_after_a_day_and_old_ones_are_cleared(items, ravi, hook):
    token = pick_of(send(ravi, items, keys=[key(item_code="I2")]))
    RowPick.objects.update(created_at=timezone.now() - timedelta(days=1, minutes=1))
    with pytest.raises(RowActionError, match="has expired"):
        read_pick(Asking(ravi), token)
    send(ravi, items, keys=[key(item_code="I1")])
    assert not RowPick.objects.filter(token=token).exists()


def test_an_unknown_code_is_refused(ravi):
    with pytest.raises(RowActionError):
        read_pick(Asking(ravi), "nope")


# ---------- badges ----------


def test_a_recorded_result_shows_a_badge_on_browse(items, ravi, hook):
    token = pick_of(send(ravi, items, keys=[key(item_code="I1"), key(item_code="I3")]))
    assert record_result(Asking(ravi), token, ref="Note #1", link="/demo/note/1/") == 2
    page = ravi.get(f"/findata/{items.id}/").content.decode()
    assert page.count("📌 Note #1") == 2 and 'href="/demo/note/1/"' in page


def test_badges_show_on_follow_ups_and_findings_too(items, cheap, report, ravi, hook):
    ids = list(cheap.findings.values_list("id", flat=True))
    token = pick_of(send(ravi, items, screen="findings", rule=cheap.id, findings=ids))
    record_result(Asking(ravi), token, ref="Task #45")
    assert "📌 Task #45" in ravi.get(f"/findata/{items.id}/rules/{cheap.id}/").content.decode()
    assert "📌 Task #45" in ravi.get(f"/findata/{items.id}/").content.decode()  # same rows
    token = pick_of(send(ravi, report, screen="follow_ups", keys=[first_key(report)[0]]))
    record_result(Asking(ravi), token, ref="Task #46")
    assert "📌 Task #46" in ravi.get(f"/findata/{report.id}/follow-ups/").content.decode()


def test_sending_rows_that_have_this_badge_asks_first(items, ravi, hook):
    token = pick_of(send(ravi, items, keys=[key(item_code="I1")]))
    record_result(Asking(ravi), token, ref="Note #1")
    again = send(ravi, items, keys=[key(item_code="I1"), key(item_code="I2")])
    page = again.content.decode()
    assert again.status_code == 200 and "1 of the 2 rows" in page and "Note #1" in page
    assert "Send anyway" in page and 'name="confirmed"' in page
    # another action does not ask; "Send anyway" goes through
    assert send(ravi, items, action="task", keys=[key(item_code="I1")]).status_code == 302
    forced = send(ravi, items, keys=[key(item_code="I1")], confirmed="1")
    assert forced.status_code == 302


def test_bad_results_are_refused(items, ravi, hook):
    token = pick_of(send(ravi, items, keys=[key(item_code="I1")]))
    with pytest.raises(RowActionError, match="short name"):
        record_result(Asking(ravi), token, ref="")
    with pytest.raises(RowActionError, match="link must be"):
        record_result(Asking(ravi), token, ref="Task #1", link="javascript:alert(1)")


def test_the_same_result_told_twice_gives_one_badge(items, ravi, hook):
    token = pick_of(send(ravi, items, keys=[key(item_code="I1")]))
    record_result(Asking(ravi), token, ref="Task #45")
    record_result(Asking(ravi), token, ref="Task #45")
    assert RowActionMark.objects.count() == 1


def test_remove_result_takes_the_badges_away(items, ravi, hook):
    token = pick_of(send(ravi, items, keys=[key(item_code="I1"), key(item_code="I2")]))
    record_result(Asking(ravi), token, ref="Task #45")
    assert remove_result("Task #45", action="note", company_key="globex") == 0
    assert remove_result("Task #45", action="note", company_key="acme") == 2
    assert "📌" not in ravi.get(f"/findata/{items.id}/").content.decode()


# ---------- the demo action, end to end ----------


def test_demo_make_a_note_end_to_end(items, ravi, settings):
    settings.FINDATA = {**settings.FINDATA, "ROW_ACTIONS": "demo.hooks.row_actions"}
    token = pick_of(send(ravi, items, keys=[key(item_code="I2")]))
    form = ravi.get(f"/demo/note/?pick={token}")
    assert form.status_code == 200 and "I2" in form.content.decode()
    saved = ravi.post("/demo/note/", {"pick": token, "text": "Call the supplier"})
    assert saved.status_code == 302 and saved.url == "/demo/note/1/"
    assert "Call the supplier" in ravi.get(saved.url).content.decode()
    assert "📌 Note #1" in ravi.get(f"/findata/{items.id}/").content.decode()


def test_demo_note_refuses_someone_elses_pick(items, ravi, settings):
    settings.FINDATA = {**settings.FINDATA, "ROW_ACTIONS": "demo.hooks.row_actions"}
    token = pick_of(send(ravi, items, keys=[key(item_code="I2")]))
    amit = Client()
    sign_in(amit, "amit")
    page = amit.get(f"/demo/note/?pick={token}")
    assert page.status_code == 403 and "isn&#x27;t yours" in page.content.decode()


# ---------- review fixes ----------


def test_a_salesperson_sends_only_follow_up_rows_allotted_to_them(report, ravi, hook):
    row_key, _ = first_key(report)
    seller = Client()
    sign_in(seller, "sunil", staff=False)
    response = send(seller, report, screen="follow_ups", keys=[row_key])
    assert "No rows were ticked" in response.content.decode()
    assert not RowPick.objects.exists()


def test_long_keys_still_get_their_badge(ravi, hook):
    long_code = "K" * 300
    dataset = define("acme", {**ITEMS, "name": "Long items"})
    load_items(
        ravi,
        dataset,
        f"Item Code,Item Name,Qty,Price,Active,Since\n{long_code},A,1,1,Yes,01-04-2026\n",
    )
    token = pick_of(send(ravi, dataset, keys=[key(item_code=long_code)]))
    record_result(Asking(ravi), token, ref="Task #9")
    assert len(RowActionMark.objects.get().row_label) == actions.LABEL_KEEP
    assert "📌 Task #9" in ravi.get(f"/findata/{dataset.id}/").content.decode()
    again = send(ravi, dataset, keys=[key(item_code=long_code)])
    assert again.status_code == 200 and "Send anyway" in again.content.decode()


def test_the_menu_is_off_when_more_rows_are_ticked_than_allowed(items, ravi, hook, monkeypatch):
    monkeypatch.setattr(actions, "MAX_ROWS", 2)
    page = ravi.get(f"/findata/{items.id}/").content.decode()
    assert "(all &amp;&amp; 3 &gt; 2)" in page or "(all && 3 > 2)" in page


def test_a_result_can_badge_only_some_rows(items, ravi, hook):
    token = pick_of(send(ravi, items, keys=[key(item_code="I1"), key(item_code="I3")]))
    labels = [row["label"] for row in read_pick(Asking(ravi), token).rows]
    assert record_result(Asking(ravi), token, ref="Approval #12", labels=labels[:1]) == 1
    assert record_result(Asking(ravi), token, ref="Approval #13", labels=labels[1:]) == 1
    page = ravi.get(f"/findata/{items.id}/").content.decode()
    assert page.count("📌 Approval #12") == 1 and page.count("📌 Approval #13") == 1
    with pytest.raises(RowActionError, match="None of those rows"):
        record_result(Asking(ravi), token, ref="Approval #14", labels=["not a row"])


def test_a_dataset_pick_says_where_its_rows_live(items, ravi, hook):
    pick = read_pick(Asking(ravi), pick_of(send(ravi, items, keys=[key(item_code="I2")])))
    assert (pick.source, pick.source_url) == ("dataset", f"/findata/{items.id}/")


def test_the_hook_is_told_follow_ups_and_findings(items, cheap, report, ravi, settings):
    asked = []

    def hook_(request, dataset, screen):
        asked.append(screen)
        return [NOTE]

    settings.FINDATA = {**settings.FINDATA, "ROW_ACTIONS": hook_}
    ravi.get(f"/findata/{report.id}/follow-ups/")
    ravi.get(f"/findata/{items.id}/rules/{cheap.id}/")
    assert "follow_ups" in asked and "findings" in asked


def test_a_hook_written_before_screens_still_works(items, ravi, settings):
    def old_hook(request, dataset):
        return [NOTE]

    settings.FINDATA = {**settings.FINDATA, "ROW_ACTIONS": old_hook}
    assert "Make a note" in ravi.get(f"/findata/{items.id}/").content.decode()
