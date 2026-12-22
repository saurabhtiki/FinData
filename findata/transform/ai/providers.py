"""Talk to an AI provider: Claude, Gemini or any OpenAI-compatible server (OpenAI, Ollama,
LM Studio, a company URL). Standard library only (urllib); no SDKs.

    settings = AiSettings("claude", api_key="sk-...")
    models = list_models(settings, timeout=30)   # also the "Test connection" check
    settings.model = models[0]
    text = chat(settings, "You are …", [{"role": "user", "content": "Hi"}], timeout=60)

The API key is never logged and never put in an error message.
"""

import http.client
import json
import logging
import re
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

logger = logging.getLogger(__name__)

PROVIDERS = {"claude": "Claude", "gemini": "Gemini", "openai": "OpenAI-compatible"}
CLAUDE_URL = "https://api.anthropic.com/v1"
CLAUDE_VERSION = "2023-06-01"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"
MAX_REPLY_BYTES = 5 * 1024 * 1024
MAX_ANSWER_TOKENS = 8000  # Claude needs a cap; enough for a long list of steps


class AiFailed(Exception):
    """The provider could not be used. The message is plain and safe to show."""


class AiCutOff(AiFailed):
    """The answer reached the length limit and was cut off."""


@dataclass
class AiSettings:
    provider: str  # a key of PROVIDERS
    base_url: str = ""  # OpenAI-compatible only, e.g. http://localhost:11434/v1
    api_key: str = field(default="", repr=False)
    model: str = ""
    # Phase 29: an optional stronger model for making dashboards ("" = the same as model)
    dashboard_model: str = ""
    # Phase 43: True when it came from the host's saved setup (FINDATA["AI_SETTINGS"]), not typed in
    # this browser session; it is read again on each request, so a deleted key stops at once.
    saved: bool = field(default=False, repr=False)
    # Phase 45: the host's id of the saved model in use ("" = not a saved one), for the AI bar's drop-down
    choice: str = ""

    @property
    def provider_label(self) -> str:
        return PROVIDERS.get(self.provider, self.provider)

    @property
    def host(self) -> str:
        """Where requests go, for messages and logs (never the key)."""
        try:
            return urlsplit(self._root()).netloc or "this address"
        except ValueError:
            return "this address"

    def _root(self) -> str:
        if self.provider == "claude":
            return CLAUDE_URL
        if self.provider == "gemini":
            return GEMINI_URL
        return self.base_url.rstrip("/")


def check_settings(settings: AiSettings) -> None:
    """Refuse settings that can't work, before any request."""
    if settings.provider not in PROVIDERS:
        raise AiFailed("Pick a provider: Claude, Gemini or OpenAI-compatible.")
    if settings.provider == "openai":
        try:
            parts = urlsplit(settings.base_url.strip())
            parts.port  # noqa: B018  (raises ValueError for a port that is not a number)
        except ValueError:
            parts = None
        if parts is None or parts.scheme not in ("http", "https") or not parts.netloc:
            raise AiFailed(
                "Type the Base URL, starting with http:// or https://, "
                "e.g. https://api.openai.com/v1 or http://localhost:11434/v1."
            )
    elif not settings.api_key:
        raise AiFailed(f"Type your {settings.provider_label} API key.")


def list_models(settings: AiSettings, timeout: float) -> list[str]:
    """The models this key can use (newest first where the provider says so). Raises
    AiFailed with a plain message: bad key, wrong address, no answer …"""
    check_settings(settings)
    if settings.provider == "claude":
        reply = _request(
            settings, f"{CLAUDE_URL}/models?limit=100", _claude_headers(settings), timeout
        )
        names = [item.get("id") for item in _items(reply, "data", settings)]
    elif settings.provider == "gemini":
        headers = {"x-goog-api-key": settings.api_key}
        reply = _request(settings, f"{GEMINI_URL}/models?pageSize=1000", headers, timeout)
        names = [
            str(item.get("name", "")).removeprefix("models/")
            for item in _items(reply, "models", settings)
            if _generates_text(item.get("supportedGenerationMethods"))
        ]
    else:
        headers = {"Authorization": f"Bearer {settings.api_key}"} if settings.api_key else {}
        reply = _request(settings, f"{settings._root()}/models", headers, timeout)
        names = [item.get("id") for item in _items(reply, "data", settings)]
    models = [name for name in names if isinstance(name, str) and name]
    if not models:
        logger.info("AI provider %s at %s listed no models", settings.provider, settings.host)
        raise AiFailed(f"Connected to {settings.provider_label}, but it lists no models to use.")
    return models


def chat(
    settings: AiSettings,
    system: str,
    messages: list[dict],
    timeout: float,
    max_tokens: int = MAX_ANSWER_TOKENS,
) -> str:
    """Send the conversation, return the AI's answer text. `messages` = [{"role": "user" or
    "assistant", "content": text}, …]. max_tokens: the answer's length limit (Claude needs
    one; e.g. more for a whole dashboard page). Raises AiFailed (AiCutOff when the answer was
    cut off at the limit) with a plain message."""
    check_settings(settings)
    if not settings.model:
        raise AiFailed("Pick a model first: click Change, then Test connection.")
    if settings.provider == "claude":
        text, cut_off = _chat_claude(settings, system, messages, timeout, max_tokens)
    elif settings.provider == "gemini":
        text, cut_off = _chat_gemini(settings, system, messages, timeout)
    else:
        text, cut_off = _chat_openai(settings, system, messages, timeout)
    label = settings.provider_label
    if cut_off:
        logger.info("AI provider %s: answer cut off at the length limit", settings.provider)
        raise AiCutOff(
            f"{label}'s answer was too long and got cut off. Ask for fewer things at a time."
        )
    if not text.strip():
        logger.info("AI provider %s sent an empty answer", settings.provider)
        raise AiFailed(f"{label} sent an empty answer. Try again.")
    return text


# Claude's 400 for a model with a smaller answer limit, e.g. "max_tokens: 16000 > 8192, which is
# the maximum allowed number of output tokens for claude-3-5-sonnet-…"
SMALLER_LIMIT = re.compile(r"max_tokens: \d+ > (\d+)")


def _chat_claude(settings, system, messages, timeout, max_tokens) -> tuple[str, bool]:
    body = {
        "model": settings.model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": messages,
    }
    url, headers = f"{CLAUDE_URL}/messages", _claude_headers(settings)
    try:
        reply = _request(settings, url, headers, timeout, body)
    except AiFailed as error:  # an older model allows a shorter answer: ask once with its limit
        found = SMALLER_LIMIT.search(str(error))
        if not found or not 0 < int(found.group(1)) < max_tokens:
            raise
        logger.info("AI provider claude: %s allows %s answer tokens", settings.model, found[1])
        body["max_tokens"] = int(found.group(1))
        reply = _request(settings, url, headers, timeout, body)
    reply = reply if isinstance(reply, dict) else {}
    parts = _list(reply.get("content"))
    text = "".join(str(part.get("text", "")) for part in parts if part.get("type") == "text")
    return text, reply.get("stop_reason") == "max_tokens"


def _chat_gemini(settings, system, messages, timeout) -> tuple[str, bool]:
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [
            {
                "role": "model" if message["role"] == "assistant" else "user",
                "parts": [{"text": message["content"]}],
            }
            for message in messages
        ],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    url = f"{GEMINI_URL}/models/{quote(settings.model, safe='')}:generateContent"
    reply = _request(settings, url, {"x-goog-api-key": settings.api_key}, timeout, body)
    reply = reply if isinstance(reply, dict) else {}
    candidates = _list(reply.get("candidates"))
    first = candidates[0] if candidates else {}
    content = first.get("content") if isinstance(first.get("content"), dict) else {}
    text = "".join(
        str(part.get("text", "")) for part in _list(content.get("parts")) if not part.get("thought")
    )
    feedback = reply.get("promptFeedback")
    if not text and isinstance(feedback, dict) and feedback.get("blockReason"):
        logger.info("AI provider gemini blocked the request")
        raise AiFailed("Gemini refused to answer this request. Try saying it another way.")
    return text, first.get("finishReason") == "MAX_TOKENS"


def _chat_openai(settings, system, messages, timeout) -> tuple[str, bool]:
    headers = {"Authorization": f"Bearer {settings.api_key}"} if settings.api_key else {}
    body = {"model": settings.model, "messages": [{"role": "system", "content": system}, *messages]}
    reply = _request(settings, f"{settings._root()}/chat/completions", headers, timeout, body)
    reply = reply if isinstance(reply, dict) else {}
    choices = _list(reply.get("choices"))
    first = choices[0] if choices else {}
    message = first.get("message") if isinstance(first.get("message"), dict) else {}
    text = message.get("content") if isinstance(message.get("content"), str) else ""
    return text, first.get("finish_reason") == "length"


def _list(value) -> list[dict]:
    """The dicts in a reply's list (anything else is ignored)."""
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _generates_text(methods) -> bool:
    """Gemini lists embedding models too; keep the ones that write text (or don't say)."""
    return methods is None or (isinstance(methods, list) and "generateContent" in methods)


def _claude_headers(settings: AiSettings) -> dict[str, str]:
    return {"x-api-key": settings.api_key, "anthropic-version": CLAUDE_VERSION}


def _items(reply, key: str, settings: AiSettings) -> list[dict]:
    items = reply.get(key) if isinstance(reply, dict) else None
    if not isinstance(items, list):
        logger.info(
            "AI provider %s at %s: no %r list in reply", settings.provider, settings.host, key
        )
        raise AiFailed(_unreadable(settings))
    return [item for item in items if isinstance(item, dict)]


def _request(
    settings: AiSettings,
    url: str,
    headers: dict[str, str],
    timeout: float,
    payload: dict | None = None,
):
    """GET (or POST `payload`) and read the JSON reply. Every failure becomes AiFailed with
    a plain message."""
    label = settings.provider_label
    method, data = ("GET", None) if payload is None else ("POST", json.dumps(payload).encode())
    try:
        status, body = send_request(method, url, headers, data, timeout)
    except TimeoutError:
        logger.info("AI provider %s at %s timed out", settings.provider, settings.host)
        raise AiFailed(f"{label} did not answer within {timeout:g} seconds. Try again.") from None
    except OSError as error:  # URLError, refused, DNS …
        logger.info(
            "AI provider %s at %s unreachable: %s",
            settings.provider,
            settings.host,
            type(error).__name__,
        )
        raise AiFailed(
            f"Could not reach {settings.host}. Check the address and your connection."
        ) from None
    if status in (401, 403):
        logger.info("AI provider %s refused the key (%s)", settings.provider, status)
        raise AiFailed(f"{label} says the key is not valid (or has no access). Check the key.")
    if status == 404:
        logger.info("AI provider %s at %s: 404", settings.provider, settings.host)
        if payload is not None:  # sending a request: usually the model is gone or misspelt
            raise AiFailed(
                f"{label} could not find the model “{settings.model}”{_said(body, settings)} "
                "Click Change and pick another model."
            )
        hint = " Check the Base URL." if settings.provider == "openai" else " Try again later."
        raise AiFailed(f"{label} has no models list at this address.{hint}")
    if status == 429:
        logger.info("AI provider %s: rate limited", settings.provider)
        raise AiFailed(f"{label} says too many requests (or no credit left). Wait and try again.")
    if 300 <= status < 400:  # never followed: the key would go along to the new address
        logger.info(
            "AI provider %s at %s redirected (%s)", settings.provider, settings.host, status
        )
        raise AiFailed(
            f"{settings.host} sent the request on to another address. Type that final "
            "address as the Base URL (often it is https:// instead of http://)."
        )
    if status >= 400:
        logger.info("AI provider %s at %s answered %s", settings.provider, settings.host, status)
        raise AiFailed(
            f"{label} answered with error {status}{_said(body, settings)} Try again later."
        )
    try:
        return json.loads(body)
    except ValueError:
        logger.info("AI provider %s at %s sent non-JSON", settings.provider, settings.host)
        raise AiFailed(_unreadable(settings)) from None


def _said(body: bytes, settings: AiSettings) -> str:
    """': "<the provider's own error message>".' or '.', e.g. "credit balance is too low".
    Not used for 401 / 403 (OpenAI repeats part of the key there); the key is scrubbed."""
    try:
        reply = json.loads(body)
    except ValueError:
        return "."
    error = reply.get("error") if isinstance(reply, dict) else None
    message = error.get("message") if isinstance(error, dict) else error
    if not isinstance(message, str) or not message.strip():
        return "."
    message = message.strip()[:300].rstrip(".")
    if settings.api_key:
        message = message.replace(settings.api_key, "****")
    return f": “{message}”."


def _unreadable(settings: AiSettings) -> str:
    extra = " Check the Base URL." if settings.provider == "openai" else ""
    return f"{settings.provider_label} sent a reply that could not be read.{extra}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Don't follow redirects: urllib would copy the key header to the new host."""

    def redirect_request(self, *args, **kwargs):
        return None  # urllib then raises HTTPError with the 3xx status


_opener = urllib.request.build_opener(_NoRedirect)


def send_request(
    method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
) -> tuple[int, bytes]:
    """One HTTP request: (status, body). Tests replace this function; nothing else does I/O.
    Raises TimeoutError or OSError when there is no answer (or the address is not valid)."""
    try:
        request = urllib.request.Request(url, data=body, method=method)
    except ValueError:
        raise OSError("bad address") from None
    for name, value in {
        "Content-Type": "application/json",
        "User-Agent": "transform-data",
        **headers,
    }.items():
        request.add_header(name, value)
    try:
        with _opener.open(request, timeout=timeout) as response:
            return response.status, response.read(MAX_REPLY_BYTES + 1)[:MAX_REPLY_BYTES]
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.read(MAX_REPLY_BYTES)
    except urllib.error.URLError as error:
        if isinstance(error.reason, (TimeoutError, socket.timeout)):
            raise TimeoutError from None
        raise OSError("unreachable") from None
    except (http.client.HTTPException, ValueError):  # bad port / space in address, cut-off reply
        raise OSError("bad address or broken reply") from None
