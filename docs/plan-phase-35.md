# Phase 35 plan: Login for a standalone site

**Status: done** (`tests/test_login.py`, `tests/e2e/test_login_journey.py`). Phase 34 plan: `docs/plan-phase-34.md`.

## Context
The standalone site (`demo/`) had no login, so anyone could open it, and follow-ups need to know who is Ravi. CoinErp has its own login and must not change.

## Agreed decisions
| Topic | Decision |
|---|---|
| Where | In FinData, optional: `findata.auth_urls` (login, logout, change my password). A host turns it on; CoinErp ignores it |
| Which pages | All pages need a login once it is on. Open a page without one → login page → back to that page |
| Users | Added in Django admin (`/admin/`). Tick **Staff** for managers. No new user screens |
| Extras | Top bar: name ▾ → Change my password · Users (admin, staff only) · Log out. No "forgot password" email: ask the admin |

## How it is built
- `findata/auth_views.py`: Django's own LoginView / LogoutView (POST only) / PasswordChangeView with FinData templates (`findata/login.html`, `findata/password_change.html`) in the host's frame (`BASE_TEMPLATE`). Failed logins are logged.
- Switching on (standalone `demo/settings/base.py`): `django.contrib.admin`, `LoginRequiredMiddleware`, `LOGIN_URL = "findata_auth:login"`, password rules (`AUTH_PASSWORD_VALIDATORS`). `demo/urls.py`: `admin/` and `accounts/`.
- The pretend API `/demo/api/ledgers/` stays open (`@login_not_required`; it checks its own key).
- Test settings leave the login switch off so other tests can open pages; `tests/test_login.py` turns it on.

## Verification
- `tests/test_login.py`: redirect to login and back, wrong password, top bar, logout by POST, change password (good and weak), the open API, admin for staff.
- `tests/e2e/test_login_journey.py`: log in in a browser, wrong password message, log out.
- Full suite, ruff, `manage.py check`.
