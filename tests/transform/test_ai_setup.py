"""Transform with AI, phase A: provider, key, test connection, model. Fake HTTP only."""

import json
import logging

import pytest
from django.test import Client

from findata.transform.ai import providers
from findata.transform.ai.providers import AiFailed, AiSettings, list_models
from findata.transform.state import registry

from .conftest import SALES, csv_file, store_of

KEY = "sk-secret-KEY-123456"
HX = {"HTTP_HX_REQUEST": "true"}
pytestmark = pytest.mark.django_db


class FakeHttp:
    """Stands in for providers.send_request: records calls, returns a set reply."""

    def __init__(self, status=200, body=None, error=None):
        self.status, self.error, self.calls = status, error, []
        self.body = body if isinstance(body, bytes) else json.dumps(body or {}).encode()

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append({"method": method, "url": url, "headers": headers})
        if self.error:
            raise self.error
        return self.status, self.body


@pytest.fixture
def fake_http(monkeypatch):
    def install(**kwargs):
        fake = FakeHttp(**kwargs)
        monkeypatch.setattr(providers, "send_request", fake)
        return fake

    return install


CLAUDE_MODELS = {"data": [{"id": "claude-opus-5-5"}, {"id": "claude-haiku-5-5"}]}


# ---------- providers ----------


def test_claude_lists_models_with_key_header(fake_http):
    fake = fake_http(body=CLAUDE_MODELS)
    models = list_models(AiSettings("claude", api_key=KEY), timeout=5)
    assert models == ["claude-opus-5-5", "claude-haiku-5-5"]
    call = fake.calls[0]
    assert call["url"].startswith("https://api.anthropic.com/v1/models")
    assert call["headers"]["x-api-key"] == KEY
    assert "anthropic-version" in call["headers"]


def test_gemini_keeps_only_models_that_generate_text(fake_http):
    fake = fake_http(
        body={
            "models": [
                {
                    "name": "models/gemini-2.5-pro",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {"name": "models/embedding-001", "supportedGenerationMethods": ["embedContent"]},
            ]
        }
    )
    assert list_models(AiSettings("gemini", api_key=KEY), timeout=5) == ["gemini-2.5-pro"]
    assert fake.calls[0]["headers"]["x-goog-api-key"] == KEY
    assert KEY not in fake.calls[0]["url"]  # key in a header, not the address


def test_openai_compatible_uses_base_url_and_optional_key(fake_http):
    fake = fake_http(body={"data": [{"id": "llama3.2"}]})
    settings = AiSettings("openai", base_url="http://localhost:11434/v1/")
    assert list_models(settings, timeout=5) == ["llama3.2"]
    assert fake.calls[0]["url"] == "http://localhost:11434/v1/models"
    assert "Authorization" not in fake.calls[0]["headers"]
    list_models(AiSettings("openai", base_url="https://api.openai.com/v1", api_key=KEY), 5)
    assert fake.calls[1]["headers"]["Authorization"] == f"Bearer {KEY}"


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"status": 401}, "Claude says the key is not valid"),
        ({"status": 403}, "Claude says the key is not valid"),
        ({"status": 404}, "no models list at this address"),
        ({"status": 429}, "too many requests"),
        ({"status": 500}, "error 500"),
        ({"error": TimeoutError()}, "did not answer within 5 seconds"),
        ({"error": OSError("refused")}, "Could not reach api.anthropic.com"),
        ({"body": b"<html>not json</html>"}, "could not be read"),
        ({"body": {"unexpected": 1}}, "could not be read"),
        ({"body": {"data": []}}, "lists no models"),
    ],
)
def test_failures_give_plain_messages_without_the_key(fake_http, caplog, reply, expected):
    fake_http(**reply)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(AiFailed) as caught:
        list_models(AiSettings("claude", api_key=KEY), timeout=5)
    assert expected in str(caught.value)
    assert KEY not in str(caught.value)
    assert KEY not in caplog.text


def test_settings_are_checked_before_any_request(fake_http):
    fake = fake_http(body=CLAUDE_MODELS)
    with pytest.raises(AiFailed, match="Type your Claude API key"):
        list_models(AiSettings("claude"), timeout=5)
    with pytest.raises(AiFailed, match="Base URL"):
        list_models(AiSettings("openai", base_url="localhost:11434"), timeout=5)
    with pytest.raises(AiFailed, match="Pick a provider"):
        list_models(AiSettings("other", api_key=KEY), timeout=5)
    assert fake.calls == []


def test_key_is_not_in_repr():
    assert KEY not in repr(AiSettings("claude", api_key=KEY))


# ---------- pages ----------


def _setup(client, provider="claude", key=KEY, base_url=""):
    test = client.post(
        "/transform/ai/test/", {"provider": provider, "api_key": key, "base_url": base_url}, **HX
    )
    return test, _pick(client, "claude-opus-5-5")


def _pick(client, model):
    """Post the model form as the page does (with the tested connection's id)."""
    candidate = store_of(client).ai_candidate
    data = {"model": model, "candidate_id": candidate.candidate_id if candidate else ""}
    return client.post("/transform/ai/model/", data, **HX)


def test_button_and_dialog(loaded):
    assert "Transform with AI" in loaded.get("/transform/").content.decode()
    page = loaded.get("/transform/ai/", **HX).content.decode()
    assert "Test connection" in page and 'type="password"' in page


def test_test_connection_then_save_model(loaded, fake_http):
    fake_http(body=CLAUDE_MODELS)
    test, saved = _setup(loaded)
    assert "claude-haiku-5-5" in test.content.decode()
    assert "Saved. The AI is ready" in saved.content.decode()
    settings = store_of(loaded).ai_settings
    assert (settings.provider, settings.model, settings.api_key) == (
        "claude",
        "claude-opus-5-5",
        KEY,
    )


def test_key_never_appears_in_pages(loaded, fake_http):
    fake_http(body=CLAUDE_MODELS)
    test, saved = _setup(loaded)
    pages = [
        test,
        saved,
        loaded.get("/transform/ai/", **HX),
        loaded.get("/transform/ai/?change=1", **HX),
        loaded.get("/transform/"),
    ]
    for page in pages:
        assert KEY not in page.content.decode()
    assert "••••" in saved.content.decode()


def test_wrong_key_shows_message_and_saves_nothing(loaded, fake_http, caplog):
    fake_http(status=401)
    caplog.set_level(logging.DEBUG)
    test, saved = _setup(loaded)
    assert "Claude says the key is not valid" in test.content.decode()
    assert "Test the connection again" in saved.content.decode()
    assert saved["HX-Retarget"] == "#ai-model-error"
    assert store_of(loaded).ai_settings is None
    assert KEY not in caplog.text


def test_model_must_come_from_the_tested_list(loaded, fake_http):
    fake_http(body=CLAUDE_MODELS)
    loaded.post("/transform/ai/test/", {"provider": "claude", "api_key": KEY}, **HX)
    response = _pick(loaded, "made-up")
    assert "Pick a model from the list" in response.content.decode()
    assert store_of(loaded).ai_settings is None


def test_blank_key_keeps_saved_key_for_same_provider(loaded, fake_http):
    fake = fake_http(body=CLAUDE_MODELS)
    _setup(loaded)
    _setup(loaded, key="")
    assert fake.calls[-1]["headers"]["x-api-key"] == KEY
    response = loaded.post("/transform/ai/test/", {"provider": "gemini", "api_key": ""}, **HX)
    assert "Type your Gemini API key" in response.content.decode()


def test_forget_and_start_over_remove_settings(loaded, fake_http):
    fake_http(body=CLAUDE_MODELS)
    _setup(loaded)
    loaded.post("/transform/ai/forget/", **HX)
    assert store_of(loaded).ai_settings is None
    _setup(loaded)
    store = store_of(loaded)
    loaded.post("/transform/start-over/")
    assert store.ai_settings is None  # the discarded store holds nothing


def test_settings_are_per_session(loaded, fake_http):
    fake_http(body=CLAUDE_MODELS)
    _setup(loaded)
    other = Client()
    other.post("/transform/upload/", {"files": [csv_file("sales.csv", SALES)]})
    assert store_of(other).ai_settings is None
    assert "Test connection" in other.get("/transform/ai/", **HX).content.decode()


def test_unknown_or_switched_off_provider(loaded, fake_http, settings):
    fake_http(body=CLAUDE_MODELS)
    settings.TRANSFORM_DATA = {"AI_PROVIDERS": ("openai",)}
    response = loaded.post("/transform/ai/test/", {"provider": "claude", "api_key": KEY}, **HX)
    assert "Pick a provider from the list" in response.content.decode()
    settings.TRANSFORM_DATA = {"AI_PROVIDERS": ()}
    assert "Transform with AI" not in loaded.get("/transform/").content.decode()
    assert "switched off" in loaded.get("/transform/ai/", **HX).content.decode()


def test_dialog_without_data(client):
    page = client.get("/transform/ai/", **HX).content.decode()
    assert "Your data was cleared" in page
    response = client.post("/transform/ai/test/", {"provider": "claude", "api_key": KEY}, **HX)
    assert "Your data was cleared" in response.content.decode()
    assert registry.for_request(client)[0] is None


# ---------- review fixes ----------


def test_redirect_is_refused_with_a_message(fake_http):
    fake_http(status=302)
    with pytest.raises(AiFailed, match="sent the request on to another address"):
        list_models(AiSettings("openai", base_url="http://ai.local/v1", api_key=KEY), 5)


def test_send_request_does_not_follow_redirects():
    """A real local server answering 302: the key must not travel to the new address."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/v1/models"
        status, _ = providers.send_request("GET", url, {"Authorization": "Bearer x"}, None, 5)
    finally:
        thread.join(5)
        server.server_close()
    assert status == 302
    assert seen == ["/v1/models"]


@pytest.mark.parametrize("base_url", ["http://localhost:abc/v1", "http://[::1/v1"])
def test_malformed_base_url_is_refused(fake_http, base_url):
    fake = fake_http(body={"data": [{"id": "m"}]})
    with pytest.raises(AiFailed, match="Base URL"):
        list_models(AiSettings("openai", base_url=base_url), 5)
    assert fake.calls == []


def test_bad_address_in_send_request_becomes_a_message():
    with pytest.raises(OSError):
        providers.send_request("GET", "http://my host/v1/models", {}, None, 5)


def test_gemini_odd_methods_value(fake_http):
    fake_http(
        body={
            "models": [
                {"name": "models/a", "supportedGenerationMethods": None},
                {"name": "models/b", "supportedGenerationMethods": "generateContent"},
                {"name": "models/c"},
            ]
        }
    )
    assert list_models(AiSettings("gemini", api_key=KEY), 5) == ["a", "c"]


def test_404_hint_only_for_base_url_providers(fake_http):
    fake_http(status=404)
    with pytest.raises(AiFailed) as caught:
        list_models(AiSettings("claude", api_key=KEY), 5)
    assert "Base URL" not in str(caught.value)


def test_spaces_only_key_keeps_saved_key(loaded, fake_http):
    fake = fake_http(body=CLAUDE_MODELS)
    _setup(loaded)
    _setup(loaded, key="   ")
    assert fake.calls[-1]["headers"]["x-api-key"] == KEY


def test_model_not_saved_after_provider_switched_off(loaded, fake_http, settings):
    fake_http(body=CLAUDE_MODELS)
    loaded.post("/transform/ai/test/", {"provider": "claude", "api_key": KEY}, **HX)
    settings.TRANSFORM_DATA = {"AI_PROVIDERS": ("gemini",)}
    response = _pick(loaded, "claude-opus-5-5")
    assert "switched off" in response.content.decode()
    assert store_of(loaded).ai_settings is None
    settings.TRANSFORM_DATA = {"AI_PROVIDERS": ()}
    response = _pick(loaded, "claude-opus-5-5")
    assert "switched off" in response.content.decode()


def test_model_from_an_older_test_is_refused(loaded, fake_http):
    """Two tabs: the model list on screen belongs to an older connection test."""
    fake_http(body=CLAUDE_MODELS)
    loaded.post("/transform/ai/test/", {"provider": "claude", "api_key": KEY}, **HX)
    old_id = store_of(loaded).ai_candidate.candidate_id
    loaded.post("/transform/ai/test/", {"provider": "claude", "api_key": KEY + "2"}, **HX)
    data = {"model": "claude-opus-5-5", "candidate_id": old_id}
    response = loaded.post("/transform/ai/model/", data, **HX)
    assert "tested another connection" in response.content.decode()
    assert store_of(loaded).ai_settings is None
