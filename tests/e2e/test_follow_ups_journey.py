"""Phase 34: a manager allots rows by a rule on the Allot page; the person types a remark and
saves the row at once; the next date's list carries it over."""

import copy

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client
from playwright.sync_api import expect

from demo.hooks import SESSION_KEY

from ..conftest import define, sql
from ..test_follow_ups import DAY1, DAY2, OUTSTANDING
from ..test_periodic import confirm, send


def signed_in(page, site, user):
    """The browser signed in as `user`, working on ACME (a session made by Django's client)."""
    client = Client()
    client.force_login(user)
    session = client.session
    session[SESSION_KEY] = "acme"
    session.save()
    page.context.clear_cookies()
    page.context.add_cookies(
        [{"name": settings.SESSION_COOKIE_NAME, "value": session.session_key, "url": site}]
    )
    return client


def load(client, dataset, text, day):
    upload, _ = send(client, dataset, text, as_of=day)
    confirm(client, upload)


def test_allot_by_rule_then_type_and_save_a_row(page, site):
    users = get_user_model().objects
    boss = users.create_user("boss", password="x", is_staff=True)
    ravi = users.create_user("ravi", password="x")
    report = define("acme", copy.deepcopy(OUTSTANDING))
    client = signed_in(page, site, boss)
    load(client, report, DAY1, "2026-12-12")

    page.goto(f"{site}/findata/{report.id}/edit/")  # the editor shows and keeps the follow-ups
    expect(page.get_by_role("heading", name="Follow-up columns")).to_be_visible()
    expect(page.locator("input[placeholder='e.g. Promised, Disputed, Legal']:visible")).to_have_value(
        "Promised, Disputed"
    )
    page.get_by_role("button", name="Save changes").click()
    page.get_by_text("Saved changes to Outstanding").wait_for()
    assert report.columns.filter(is_follow_up=True).count() == 5  # 4 + Allotted to

    page.goto(f"{site}/findata/{report.id}/follow-ups/allot/")
    page.get_by_label("Column").select_option("Area")
    page.get_by_label("Values").fill("Pune")
    page.get_by_role("button", name="Show rows").click()
    expect(page.locator("#findata-allot tbody tr")).to_have_count(3)
    page.get_by_label("Allot to").select_option(label="ravi")
    page.get_by_role("button", name="Save as rule").click()
    expect(page.get_by_text("Rule saved")).to_be_visible()
    expect(page.get_by_text("Area is one of Pune → ravi")).to_be_visible()

    signed_in(page, site, ravi)
    page.goto(f"{site}/findata/follow-ups/")
    page.get_by_role("link", name="Outstanding").click()
    table = page.locator("#findata-follow-ups")
    expect(table.locator("tbody tr")).to_have_count(3)
    first = table.locator("tbody tr").first
    first.get_by_label("Remarks").fill("Paying Friday")
    first.get_by_label("Status").select_option("Promised")
    first.get_by_role("button", name="Save").click()
    expect(table.get_by_text("Saved: Remarks, Status")).to_be_visible()

    load(client, report, DAY2, "2026-12-13")
    assert sql(
        "SELECT remarks, status, allotted_to FROM co_acme.outstanding "
        "WHERE _as_of_date = '2026-12-13' AND party = 'abc'"
    ) == [("Paying Friday", "Promised", "ravi")]
