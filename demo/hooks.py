"""Demo host hooks. A real host returns the user's own companies and permissions."""

COMPANIES = {"acme": "ACME Ltd", "globex": "Globex Pvt Ltd"}
SESSION_KEY = "demo_company"


def current_company(request):
    """The company picked at the top of the page, e.g. ("acme", "ACME Ltd"), or None."""
    key = request.session.get(SESSION_KEY)
    return (key, COMPANIES[key]) if key in COMPANIES else None


def list_companies(request):
    return list(COMPANIES.items())


def can_edit_definitions(request):
    return True  # demo: everyone may define datasets


def set_company(request, key):
    """Switch the picker to this company, e.g. from a message's link. False if unknown."""
    if key not in COMPANIES:
        return False
    request.session[SESSION_KEY] = key
    return True


def notify(event):
    """Standalone example: email FinData's events to settings.ADMINS (the console in development).
    A real host picks the people itself, e.g. CoinErp sends bell / email / Telegram."""
    import logging

    from django.conf import settings
    from django.core.mail import mail_admins

    if not settings.ADMINS:
        logging.getLogger(__name__).info(
            "FinData event not emailed (no ADMINS): %s", event["title"]
        )
        return
    company = COMPANIES.get(event["company"], event["company"])
    site = getattr(settings, "SITE_URL", "http://localhost:8000").rstrip("/")  # the link is a path
    mail_admins(
        f"{company} · {event['title']}", f"{event['message']}\n\nOpen: {site}{event['link']}"
    )


def row_actions(request, dataset, screen=""):
    """Actions ▾ on ticked rows (FINDATA["ROW_ACTIONS"], and WORKSPACE_ROW_ACTIONS with a
    Workspace). A real host lists its own apps, e.g. CoinErp: "Create task" → its Tasks app,
    "Send for approval" → its approvals. `dataset` is the table name, e.g. "sales"; `screen` says
    where the rows were ticked. Return only what this user may use there."""
    return [
        {
            "key": "note",
            "label": "Make a note",
            "url": "/demo/note/",
            "tip": "Write a note about the ticked rows (a demo of sending rows to another app)",
        }
    ]
