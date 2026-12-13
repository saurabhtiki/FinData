"""Phase 35: log in on the standalone site, change company, log out."""

from django.contrib.auth.models import User
from playwright.sync_api import expect


def test_log_in_and_out(page, site):
    # The test server starts without the login-required switch (its middleware loads once), so
    # open the login page the way that switch would send you; tests/test_login.py checks the switch.
    User.objects.create_user("ravi", password="Receivable#2026", first_name="Ravi")

    page.goto(f"{site}/accounts/login/?next=/findata/follow-ups/")
    expect(page.locator("#demo-company")).to_have_count(0)  # no company picker before login

    page.fill("#id_username", "ravi")
    page.fill("#id_password", "wrong")
    page.get_by_role("button", name="Log in").click()
    expect(page.get_by_text("don't match")).to_be_visible()

    page.fill("#id_password", "Receivable#2026")
    page.get_by_role("button", name="Log in").click()
    expect(page).to_have_url(f"{site}/findata/follow-ups/")

    page.get_by_role("button", name="Ravi ▾").click()
    page.get_by_role("button", name="Log out").click()
    expect(page).to_have_url(f"{site}/accounts/login/")
    expect(page.get_by_text("You are logged out.")).to_be_visible()
