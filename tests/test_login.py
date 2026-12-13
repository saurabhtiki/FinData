"""Phase 35: optional login pages for a standalone site (findata/auth_urls.py)."""

import pytest
from django.contrib.auth.models import User

LOGIN_MIDDLEWARE = "django.contrib.auth.middleware.LoginRequiredMiddleware"


@pytest.fixture(autouse=True)
def login_on(settings):
    """Switch login on, as demo/settings/base.py does (pytest settings leave it off)."""
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, LOGIN_MIDDLEWARE]


@pytest.fixture
def ravi(db):
    return User.objects.create_user("ravi", password="Receivable#2026", first_name="Ravi")


def test_page_without_login_goes_to_login_and_back(client, ravi):
    response = client.get("/findata/follow-ups/")
    assert response.status_code == 302
    assert response.url == "/accounts/login/?next=/findata/follow-ups/"

    response = client.post(
        "/accounts/login/?next=/findata/follow-ups/",
        {"username": "ravi", "password": "Receivable#2026", "next": "/findata/follow-ups/"},
    )
    assert response.status_code == 302
    assert response.url == "/findata/follow-ups/"


def test_login_page_opens_without_login(client):
    response = client.get("/accounts/login/")
    assert response.status_code == 200
    assert b"Log in" in response.content


def test_wrong_password_shows_a_plain_message(client, ravi):
    response = client.post("/accounts/login/", {"username": "ravi", "password": "nope"})
    assert response.status_code == 200
    assert b"don&#x27;t match" in response.content or b"don't match" in response.content
    assert "_auth_user_id" not in client.session


def test_top_bar_shows_name_and_logout(client, ravi):
    client.force_login(ravi)
    page = client.get("/findata/").content.decode()
    assert "Ravi" in page
    assert "/accounts/logout/" in page
    assert "Change my password" in page
    assert "Users (admin)" not in page  # only staff see the admin link


def test_logout_needs_post_and_ends_the_session(client, ravi):
    client.force_login(ravi)
    response = client.post("/accounts/logout/")
    assert response.status_code == 302
    assert response.url == "/accounts/login/"
    assert "_auth_user_id" not in client.session
    assert client.get("/findata/").status_code == 302


def test_change_my_password(client, ravi):
    client.force_login(ravi)
    response = client.post(
        "/accounts/password/",
        {
            "old_password": "Receivable#2026",
            "new_password1": "Collect-more-2027",
            "new_password2": "Collect-more-2027",
        },
    )
    assert response.status_code == 302
    ravi.refresh_from_db()
    assert ravi.check_password("Collect-more-2027")
    assert client.get("/findata/").status_code != 302  # still logged in


def test_change_password_rejects_a_weak_one(client, ravi):
    client.force_login(ravi)
    response = client.post(
        "/accounts/password/",
        {"old_password": "Receivable#2026", "new_password1": "12345678", "new_password2": "12345678"},
    )
    assert response.status_code == 200
    ravi.refresh_from_db()
    assert ravi.check_password("Receivable#2026")


def test_demo_api_needs_no_login(client):
    response = client.get("/demo/api/ledgers/", headers={"Authorization": "Bearer demo-key"})
    assert response.status_code == 200


def test_admin_is_open_to_staff(client, ravi):
    ravi.is_staff = ravi.is_superuser = True
    ravi.save()
    client.force_login(ravi)
    assert client.get("/admin/auth/user/").status_code == 200
