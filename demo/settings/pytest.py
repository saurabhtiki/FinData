"""Settings for the automatic tests only (uv run pytest). Django makes a throw-away database
named test_<DB_NAME>, so the DB user needs the CREATEDB right."""

from .development import *

DEBUG = False
# Login is tested on its own (tests/test_login.py); other tests open pages without logging in.
MIDDLEWARE = [
    m
    for m in MIDDLEWARE
    if m
    not in (
        "whitenoise.middleware.WhiteNoiseMiddleware",
        "django.contrib.auth.middleware.LoginRequiredMiddleware",
    )
]

# Transform's own tests run it standalone (no company); company tests switch it on themselves.
TRANSFORM_DATA = {
    key: value
    for key, value in TRANSFORM_DATA.items()
    if key not in ("SCOPE", "HEADER_TEMPLATE", "COMPANY_DATA", "WORKSPACES")
}

# Saved workspaces: tests that need them give a temporary folder (tmp_path).
FINDATA = {**FINDATA, "WORKSPACE_DIR": None}

# Messages: tests that need them set their own hook.
FINDATA = {**FINDATA, "NOTIFY": None}

# Row actions: tests that need them set their own hook.
FINDATA = {**FINDATA, "ROW_ACTIONS": None, "WORKSPACE_ROW_ACTIONS": None}
