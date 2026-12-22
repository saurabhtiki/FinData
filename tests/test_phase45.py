"""Phase 45: a drop-down of the person's saved models (FINDATA["AI_CHOICES"]) in the AI bar. The
pick lasts until log out and goes back to FINDATA["AI_SETTINGS"] as choice="12"."""

import pytest

from findata import company
from findata.transform.state import registry

pytestmark = pytest.mark.django_db

HX = {"HTTP_HX_REQUEST": "true"}

# What a host like CoinErp keeps: two Claude models (one the default) and a local Ollama one.
SAVED = {
    "1": {"provider": "claude", "model": "claude-sonnet-5-5", "api_key": "sk-claude-SECRET"},
    "2": {"provider": "claude", "model": "claude-opus-5-5", "api_key": "sk-claude-SECRET"},
    "3": {"provider": "openai", "model": "llama3", "base_url": "http://localhost:11434/v1"},
}
LABELS = {"1": "Claude · claude-sonnet-5-5", "2": "Claude · claude-opus-5-5", "3": "Ollama · llama3"}


@pytest.fixture
def host(settings):
    """The host's two hooks; `host["models"]` can lose a model, as if deleted in My keys."""
    state = {"models": dict(SAVED), "default": "1", "calls": []}

    def my_settings(request, choice=""):
        state["calls"].append(choice)
        picked = choice if choice in state["models"] else state["default"]
        return {**state["models"][picked], "choice": picked}

    def my_models(request):
        return [
            {"id": key, "label": LABELS[key], "provider": row["provider"],
             "default": key == state["default"]}
            for key, row in state["models"].items()
        ]

    settings.FINDATA = {**settings.FINDATA, "AI_SETTINGS": my_settings, "AI_CHOICES": my_models}
    return state


def bar(client, place="rules"):
    return client.get(f"/transform/ai/?place={place}", **HX).content.decode()


def test_the_bar_lists_the_saved_models_with_the_default_picked(acme, host):
    page = bar(acme)
    assert 'name="choice"' in page
    assert '<option value="1" selected>Claude · claude-sonnet-5-5 (default)</option>' in page
    assert "Claude · claude-opus-5-5" in page and "Ollama · llama3" in page
    assert "sk-claude-SECRET" not in page  # names only, never keys


def test_a_pick_is_used_everywhere_until_log_out_and_the_default_stays(acme, host):
    page = acme.post("/transform/ai/choose/", {"choice": "2", "place": "rules"}, **HX).content.decode()
    assert '<option value="2" selected>' in page
    assert acme.session[company.AI_CHOICE_KEY] == "2"
    assert registry.ai_settings_for(acme_request(acme)).model == "claude-opus-5-5"  # Ask, dashboards
    assert host["default"] == "1"  # the host's default is not touched
    acme.post("/transform/ai/choose/", {"choice": "1", "place": "rules"}, **HX)  # back to the default
    assert company.AI_CHOICE_KEY not in acme.session  # follows the host's default again


def test_a_deleted_pick_falls_back_to_the_default_with_a_note(acme, host):
    acme.post("/transform/ai/choose/", {"choice": "3", "place": "rules"}, **HX)
    del host["models"]["3"]
    page = bar(acme)
    assert "The model you picked is gone, so your default is used." in page
    assert '<option value="1" selected>' in page
    assert company.AI_CHOICE_KEY not in acme.session
    assert "gone" not in bar(acme)  # said once


def test_a_model_that_is_not_theirs_is_refused(acme, host):
    page = acme.post("/transform/ai/choose/", {"choice": "99", "place": "rules"}, **HX).content.decode()
    assert "The model you picked is gone" in page
    assert company.AI_CHOICE_KEY not in acme.session


def test_no_drop_down_with_one_model_a_session_key_or_no_hook(acme, host, settings):
    host["models"] = {"1": SAVED["1"]}
    assert 'name="choice"' not in bar(acme)  # one model: nothing to choose
    host["models"] = dict(SAVED)
    store, _ = registry.for_request(acme_request(acme), create=True)
    from findata.transform.ai.providers import AiSettings

    store.ai_settings = AiSettings("claude", api_key="sk-typed", model="m")  # typed in FinData
    assert 'name="choice"' not in bar(acme)
    store.forget_ai()
    assert 'name="choice"' in bar(acme)  # Forget key brings it back
    settings.FINDATA = {**settings.FINDATA, "AI_CHOICES": None}
    assert 'name="choice"' not in bar(acme)


def test_switched_off_providers_and_a_failing_hook_give_no_choices(acme, host, settings):
    settings.TRANSFORM_DATA = {**getattr(settings, "TRANSFORM_DATA", {}), "AI_PROVIDERS": ("claude",)}
    names = [item["id"] for item in company.ai_choices(acme_request(acme))]
    assert names == ["1", "2"]  # the Ollama model is left out

    def broken(request):
        raise RuntimeError("host down")

    settings.FINDATA = {**settings.FINDATA, "AI_CHOICES": broken}
    assert company.ai_choices(acme_request(acme)) == []


def test_a_host_without_choices_gets_the_old_call(acme, settings):
    calls = []

    def old_hook(request):  # Phase 43 hooks take only the request
        calls.append(request)
        return {"provider": "claude", "model": "m", "api_key": "k"}

    settings.FINDATA = {**settings.FINDATA, "AI_SETTINGS": old_hook}
    assert registry.ai_settings_for(acme_request(acme)).model == "m"
    assert len(calls) == 1


def acme_request(client):
    """A request with the client's session, as FinData's views see it."""
    from django.contrib.auth import get_user_model
    from django.contrib.sessions.backends.db import SessionStore
    from django.test import RequestFactory

    request = RequestFactory().get("/findata/")
    request.user = get_user_model().objects.first() or get_user_model()(username="anon")
    request.session = SessionStore(session_key=client.session.session_key)
    return request
