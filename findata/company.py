"""Asking the host app about companies and permissions (FinData owns neither)."""

import logging
import re
from dataclasses import dataclass

from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string

from . import conf

logger = logging.getLogger(__name__)

COMPANY_KEY = re.compile(r"[a-z][a-z0-9_]{0,39}")


@dataclass(frozen=True)
class Company:
    key: str  # e.g. "acme"
    name: str  # e.g. "ACME Ltd"

    @property
    def schema(self) -> str:
        """The PostgreSQL schema holding this company's tables, e.g. co_acme."""
        return schema_for(self.key)


def schema_for(company_key: str) -> str:
    return f"co_{company_key}"


def _hook(setting: str):
    path = conf.get(setting)
    if not path:
        return None
    try:
        return import_string(path) if isinstance(path, str) else path
    except ImportError as error:
        logger.error("FINDATA %s = %r can't be imported: %s", setting, path, error)
        raise ImproperlyConfigured(
            f"FINDATA[{setting!r}] = {path!r} can't be imported. Check the path in settings.py."
        ) from error


def _to_company(value) -> Company:
    if not (isinstance(value, list | tuple) and len(value) == 2):
        logger.error("Host gave a company as %r", value)
        raise ImproperlyConfigured(
            f"The host app gave the company as {value!r}. FinData expects a pair "
            "(key, name), e.g. ('acme', 'ACME Ltd')."
        )
    key, name = value
    if not isinstance(key, str) or not COMPANY_KEY.fullmatch(key):
        logger.error("Host gave an invalid company key: %r", key)
        raise ImproperlyConfigured(
            f"The host app gave the company key {key!r}. A key must start with a small letter "
            "and use only small letters, digits and _ (at most 40), e.g. 'acme' or 'acme_india'."
        )
    return Company(key, str(name))


def current_company(request) -> Company | None:
    hook = _hook("GET_COMPANY")
    if hook is None:
        logger.error("FINDATA['GET_COMPANY'] is not set")
        raise ImproperlyConfigured(
            "FinData needs FINDATA['GET_COMPANY'] in settings.py: a function that takes the "
            "request and returns the current company as (key, name), e.g. ('acme', 'ACME Ltd')."
        )
    value = hook(request)
    return _to_company(value) if value else None


def other_companies(request, current: Company) -> list[Company]:
    """Companies the user may copy definitions from (not the current one)."""
    hook = _hook("LIST_COMPANIES")
    if hook is None:
        return []
    return [company for company in map(_to_company, hook(request)) if company.key != current.key]


def can_edit_definitions(request) -> bool:
    hook = _hook("CAN_EDIT_DEFINITIONS")
    if hook is None:
        return bool(getattr(request.user, "is_staff", False))
    return bool(hook(request))


def can_create_datasets(request) -> bool:
    """May this person create a dataset (blank, sample, copy, database tables)? Phase 43: the
    CAN_CREATE_DATASETS hook; without it, CAN_EDIT_DEFINITIONS as before."""
    hook = _hook("CAN_CREATE_DATASETS")
    return can_edit_definitions(request) if hook is None else bool(hook(request))


def can_edit_dataset(request, dataset) -> bool:
    """May this person change this dataset's setup: columns, rules, report-task settings, delete?
    Phase 43: the CAN_EDIT_DATASET hook (e.g. its maker and admins); without it, as before."""
    hook = _hook("CAN_EDIT_DATASET")
    return can_edit_definitions(request) if hook is None else bool(hook(request, dataset))


def can_create_connections(request) -> bool:
    """May this person add a database connection? Phase 43: CAN_CREATE_CONNECTIONS, else as before."""
    hook = _hook("CAN_CREATE_CONNECTIONS")
    return can_edit_definitions(request) if hook is None else bool(hook(request))


def can_edit_connection(request, connection) -> bool:
    """May this person change or delete this connection? Phase 43: CAN_EDIT_CONNECTION, else as before."""
    hook = _hook("CAN_EDIT_CONNECTION")
    return can_edit_definitions(request) if hook is None else bool(hook(request, connection))


# The saved model picked in FinData's AI bar (Phase 45): its host id, kept in the browser session
# until log out. Never a key.
AI_CHOICE_KEY = "findata_ai_choice"


def picked_ai_choice(request) -> str:
    session = getattr(request, "session", None)
    return str(session.get(AI_CHOICE_KEY, "")) if session is not None else ""


def ai_choices(request) -> list[dict]:
    """The person's saved models from the host (FINDATA["AI_CHOICES"], Phase 45), for the
    drop-down in the AI bar: names only, never keys. Example of what the hook returns:
    [{"id": "12", "label": "Claude · claude-opus-5-5", "provider": "claude", "default": True}].
    Models of a provider that is switched off here are left out."""
    hook = _hook("AI_CHOICES")
    if hook is None:
        return []
    from .transform import conf as transform_conf

    try:
        found = hook(request) or []
    except Exception:  # the host's hook failed: no drop-down, and say so in the log
        logger.exception("FINDATA['AI_CHOICES'] failed for %s", request.user)
        return []
    allowed = transform_conf.get("AI_PROVIDERS") or ()
    return [
        {
            "id": str(item["id"]),
            "label": str(item.get("label") or item["id"]),
            "default": bool(item.get("default")),
        }
        for item in found
        if isinstance(item, dict) and item.get("id") and item.get("provider") in allowed
    ]


def saved_ai_settings(request):
    """The person's saved AI setup from the host (FINDATA["AI_SETTINGS"], Phase 43) as AiSettings,
    or None: no hook, nothing saved, or a provider that is switched off here. Example of what the
    hook returns: {"provider": "claude", "model": "claude-sonnet-5-5", "api_key": "sk-…",
    "choice": "12"}. When a model was picked in the AI bar (Phase 45) the hook is called with
    choice="12" and returns that model, or the default when it is gone."""
    hook = _hook("AI_SETTINGS")
    if hook is None:
        return None
    from .transform import conf as transform_conf
    from .transform.ai.providers import AiSettings

    choice = picked_ai_choice(request)
    try:
        found = hook(request, choice=choice) if choice else hook(request)
    except Exception:  # the host's hook failed: work as if nothing was saved, and say so in the log
        logger.exception("FINDATA['AI_SETTINGS'] failed for %s", request.user)
        return None
    if not found or (not found.get("api_key") and found.get("provider") != "openai"):
        return None
    provider = found.get("provider", "")
    if provider not in (transform_conf.get("AI_PROVIDERS") or ()):
        logger.info("Saved AI setup of %s ignored: provider %r is off here", request.user, provider)
        return None
    return AiSettings(
        provider=provider,
        base_url=found.get("base_url", "") if provider == "openai" else "",
        api_key=found.get("api_key", ""),
        model=found.get("model", ""),
        dashboard_model=found.get("dashboard_model", ""),
        saved=True,
        choice=str(found.get("choice", "")),
    )


def call_people_hook(hook, request, dataset_id):
    """A people hook (TASK_PEOPLE / FOLLOW_UP_PEOPLE) with the dataset, so the host can list only
    people who may see it (Phase 39). A host hook that takes only the request still works."""
    if dataset_id is None:
        return hook(request)
    try:
        return hook(request, dataset_id=dataset_id)
    except TypeError:  # an older hook: request only
        return hook(request)


def can_upload(request) -> bool:
    hook = _hook("CAN_UPLOAD")
    return True if hook is None else bool(hook(request))


def switch_company(request, company_key: str) -> bool:
    """Make this company the current one, through the host's SET_COMPANY hook. True when the
    user now works on it (also when it already was the current one)."""
    current = current_company(request)
    if current is not None and current.key == company_key:
        return True
    hook = _hook("SET_COMPANY")
    if hook is None:
        logger.info("No SET_COMPANY hook: can't switch %s to %s", request.user, company_key)
        return False
    if not hook(request, company_key):
        logger.warning("%s may not switch to company %s", request.user, company_key)
        return False
    return True
