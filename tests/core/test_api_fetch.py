"""Fetching JSON from an API: requests, safety checks, error messages.
No real network: the opener and the address lookup are replaced."""

import http.client
import io
import json
import urllib.error

import pytest

from findata.core import api_fetch
from findata.core.api_fetch import ApiFailed, ApiLimits, ApiRequest, fetch_json, safe_url

PUBLIC_IP = "93.184.216.34"


class FakeApi:
    """Stands in for the network: records the requests and gives back `reply`."""

    def __init__(self, monkeypatch, reply=b"[]", addresses=(PUBLIC_IP,)):
        self.reply = reply
        self.requests = []
        self.addresses = list(addresses)
        monkeypatch.setattr(api_fetch, "_open", self.open)
        monkeypatch.setattr(api_fetch, "_resolve", lambda host: self.addresses)

    def open(self, request, limits):
        self.requests.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        body = self.reply if isinstance(self.reply, bytes) else json.dumps(self.reply).encode()
        return io.BytesIO(body)


def http_error(code):
    return urllib.error.HTTPError("https://api.example.com", code, "x", {}, None)


LIMITS = ApiLimits()


def test_get_sends_headers(monkeypatch):
    api = FakeApi(monkeypatch, reply=[{"a": 1}])
    request = ApiRequest("https://api.example.com/v1/orders", headers="X-Api-Key: abc\n\n")
    assert json.loads(fetch_json(request, LIMITS)) == [{"a": 1}]
    [sent] = api.requests
    assert sent.get_method() == "GET" and sent.data is None
    assert sent.get_header("X-api-key") == "abc"
    assert "abc" not in repr(request)  # headers may hold a key


def test_post_sends_the_json_body(monkeypatch):
    api = FakeApi(monkeypatch, reply={"rows": []})
    request = ApiRequest("https://api.example.com/q", method="POST", body='{"from": "2026-04-01"}')
    fetch_json(request, LIMITS)
    [sent] = api.requests
    assert sent.get_method() == "POST"
    assert json.loads(sent.data) == {"from": "2026-04-01"}
    assert sent.get_header("Content-type") == "application/json"


@pytest.mark.parametrize(
    ("request_", "message"),
    [
        (ApiRequest("ftp://example.com/x"), "full web address"),
        (ApiRequest("https://api.example.com", method="PUT"), "GET or POST"),
        (ApiRequest("https://api.example.com", headers="no colon here"), "Headers, line 1"),
        (
            ApiRequest("https://api.example.com", method="POST", body="{bad"),
            "Body is not valid JSON",
        ),
    ],
)
def test_bad_form_values(monkeypatch, request_, message):
    api = FakeApi(monkeypatch)
    with pytest.raises(ApiFailed, match=message):
        fetch_json(request_, LIMITS)
    assert api.requests == []


@pytest.mark.parametrize(
    "address", ["127.0.0.1", "10.1.2.3", "192.168.1.5", "169.254.169.254", "::1"]
)
def test_internal_addresses_are_refused_when_blocked(monkeypatch, address):
    api = FakeApi(monkeypatch, addresses=[address])
    with pytest.raises(ApiFailed, match="inside the network"):
        fetch_json(ApiRequest("http://intranet.example.com/data"), ApiLimits(block_internal=True))
    assert api.requests == []


def test_internal_addresses_allowed_by_default(monkeypatch):
    api = FakeApi(monkeypatch, reply=[{"a": 1}], addresses=["192.168.1.5"])
    fetch_json(ApiRequest("http://erp.local/api"), LIMITS)
    assert len(api.requests) == 1


def test_allowed_hosts_may_be_internal(monkeypatch):
    api = FakeApi(monkeypatch, reply=[{"a": 1}], addresses=["10.0.0.12"])
    limits = ApiLimits(block_internal=True, allowed_hosts=("erp.local",))
    fetch_json(ApiRequest("http://erp.local/api"), limits)
    assert len(api.requests) == 1


def test_a_redirect_inside_the_network_is_refused(monkeypatch):
    monkeypatch.setattr(api_fetch, "_resolve", lambda host: ["10.0.0.1"])
    handler = api_fetch._CheckedRedirects(ApiLimits(block_internal=True))
    with pytest.raises(ApiFailed, match="inside the network"):
        handler.redirect_request(None, None, 302, "Found", {}, "http://internal.example.com/")


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (http_error(401), r"401 \(not authorised: check the key in Headers\)"),
        (http_error(404), "check the URL"),
        (http_error(503), "server had a problem"),
        (TimeoutError(), "longer than 30 seconds"),
        (urllib.error.URLError("refused"), "Could not reach the API"),
        (http.client.RemoteDisconnected("gone"), "closed the connection"),
        (ConnectionResetError(), "closed the connection"),
        (b"<!DOCTYPE html><html>", "not JSON"),
        (b"   ", "empty reply"),
    ],
)
def test_error_messages(monkeypatch, reply, message):
    FakeApi(monkeypatch, reply=reply)
    with pytest.raises(ApiFailed, match=message):
        fetch_json(ApiRequest("https://api.example.com/x"), LIMITS)


def test_too_large_a_reply(monkeypatch):
    FakeApi(monkeypatch, reply=b"[" + b" " * (2 * 1024 * 1024) + b"]")
    with pytest.raises(ApiFailed, match="larger than the 1 MB"):
        fetch_json(ApiRequest("https://api.example.com/x"), ApiLimits(max_bytes=1024 * 1024))


def test_safe_url_drops_the_query():
    assert safe_url("https://api.example.com/v1/orders/?key=secret") == "api.example.com/v1/orders"


def _redirected(original: str, to: str):
    import urllib.request

    request = urllib.request.Request(
        original, headers={"Authorization": "Bearer k", "Accept": "application/json"}
    )
    handler = api_fetch._CheckedRedirects(LIMITS)
    return handler.redirect_request(request, None, 302, "Found", {}, to)


def test_a_redirect_to_another_host_drops_the_key():
    new = _redirected("https://erp.example.com/a", "https://cdn.other.com/b")
    assert {k.lower() for k in new.headers} == {"accept"}


def test_a_redirect_on_the_same_host_keeps_the_key():
    new = _redirected("https://erp.example.com/a", "https://erp.example.com/b")
    assert new.get_header("Authorization") == "Bearer k"


def test_size_message_under_one_mb(monkeypatch):
    FakeApi(monkeypatch, reply=b"[" + b" " * 600_000 + b"]")
    with pytest.raises(ApiFailed, match="larger than the 0.5 MB"):
        fetch_json(ApiRequest("https://api.example.com/x"), ApiLimits(max_bytes=512 * 1024))
