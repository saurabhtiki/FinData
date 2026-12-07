"""Phase 18 step 1: set up the AI right on a New rule page's Ask AI tab (one setup, shared
with Transform Data). Fake provider replies only."""

import json

import pytest

from findata.transform.ai import providers
from findata.transform.state import registry

pytestmark = pytest.mark.django_db

KEY = "sk-secret-KEY-123456"
HX = {"HTTP_HX_REQUEST": "true"}
MODELS = {"data": [{"id": "claude-opus-5-5"}, {"id": "claude-haiku-5-5"}]}


@pytest.fixture
def fake_models(monkeypatch):
    monkeypatch.setattr(
        providers, "send_request", lambda *args, **kwargs: (200, json.dumps(MODELS).encode())
    )


def new_rule(client, dataset):
    return client.get(f"/findata/{dataset.id}/rules/new/?tab=ai").content.decode()


def set_up(client):
    """Test connection, then Save a model, as the Ask AI tab does (place=rules)."""
    test = client.post(
        "/transform/ai/test/", {"provider": "claude", "api_key": KEY, "place": "rules"}, **HX
    )
    store, _ = registry.for_request(client)
    data = {"model": "claude-opus-5-5", "place": "rules"}
    saved = client.post(
        "/transform/ai/model/", {**data, "candidate_id": store.ai_candidate.candidate_id}, **HX
    )
    return test, saved


def test_the_ask_ai_tab_loads_the_setup_box_not_a_link_to_transform(acme, sales):
    page = new_rule(acme, sales)
    assert 'hx-get="/transform/ai/?place=rules"' in page
    assert "Open Transform" not in page and 'name="request"' not in page  # no Ask box yet


def test_the_setup_box_works_before_any_transform_upload(acme):
    box = acme.get("/transform/ai/?place=rules", **HX).content.decode()
    assert "Set up AI" in box and "Test connection" in box
    assert "data was cleared" not in box and 'method="dialog"' not in box
    assert 'name="place" value="rules"' in box


def test_set_up_on_the_rules_page_then_ask_and_transform_share_it(acme, sales, fake_models):
    test, saved = set_up(acme)
    assert "claude-haiku-5-5" in test.content.decode()
    assert 'name="place" value="rules"' in test.content.decode()
    assert saved.status_code == 204 and saved["HX-Refresh"] == "true"
    page = new_rule(acme, sales)
    assert 'name="request"' in page  # the Ask box shows
    box = acme.get("/transform/ai/?place=rules", **HX).content.decode()
    assert "claude-opus-5-5" in box and "Forget key" in box and KEY not in box
    transform = acme.get("/transform/ai/", **HX).content.decode()  # the same setup
    assert "claude-opus-5-5" in transform and "Transform with AI" in transform


def test_forget_key_on_the_rules_page_hides_the_ask_box(acme, sales, fake_models):
    set_up(acme)
    forgot = acme.post("/transform/ai/forget/", {"place": "rules"}, **HX)
    assert forgot["HX-Refresh"] == "true"
    assert 'name="request"' not in new_rule(acme, sales)


def test_the_key_is_never_shown(acme, sales, fake_models):
    test, _ = set_up(acme)
    pages = [test.content.decode(), new_rule(acme, sales)]
    pages.append(acme.get("/transform/ai/?place=rules&change=1", **HX).content.decode())
    assert all(KEY not in page for page in pages)


def test_ai_switched_off_says_so(acme, sales, settings):
    settings.TRANSFORM_DATA = {**getattr(settings, "TRANSFORM_DATA", {}), "AI_PROVIDERS": []}
    page = new_rule(acme, sales)
    assert "Ask AI is switched off" in page and "place=rules" not in page
