"""Fetch JSON from another application's web API (GET or POST). Moved from My Insights
(api_import) so other apps can share it.

    request = ApiRequest("https://erp.example.com/api/ledgers", "GET", "Authorization: Bearer abc")
    data = fetch_json(request, ApiLimits(timeout=30, max_bytes=20 * 1024 * 1024))
    # data = b'{"data": {"ledgers": [...]}}'  ->  json_loading.parse_json(data, rows_at="data.ledgers")

- block_internal=True refuses a host that points inside the network or at this server
  (localhost, 10.x, 192.168.x …), also after a redirect, unless it is in allowed_hosts.
- Headers (where keys usually are) are never logged; logs show the address without its ?query.
- The caller decides the limits (no settings are read here). Python's own urllib: no extra package.
"""

import http.client
import ipaddress
import json
import logging
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .loading import UploadRejected

logger = logging.getLogger(__name__)

CHUNK = 64 * 1024
METHODS = ("GET", "POST")
SAFE_HEADERS = ("accept", "user-agent")  # the only ones kept when redirected to another host
STATUS_HELP = {
    400: "the API did not accept the request: check the Body and the URL's options",
    401: "not authorised: check the key in Headers",
    403: "access refused: check the key in Headers and its permissions",
    404: "not found: check the URL",
    405: "this method is not allowed here: try GET or POST",
    429: "too many requests: wait a minute and try again",
}


class ApiFailed(UploadRejected):
    """The API could not be fetched. The message is shown to the user as it is."""


@dataclass
class ApiRequest:
    """What to ask. `repr` hides the headers (they may hold a key)."""

    url: str
    method: str = "GET"
    headers: str = field(default="", repr=False)  # "Name: value" per line
    body: str = ""  # JSON text, POST only


@dataclass
class ApiLimits:
    timeout: int = 30
    max_bytes: int = 20 * 1024 * 1024
    block_internal: bool = False
    allowed_hosts: tuple[str, ...] = ()
    user_agent: str = "data-core"


def safe_url(url: str) -> str:
    """The address without its ?query part, which may hold a key: for labels and logs."""
    parts = urlsplit(url)
    return f"{parts.hostname or ''}{parts.path}".rstrip("/")


def parse_headers(text: str) -> dict[str, str]:
    """ "Name: value" per line → {name: value}. Blank lines are skipped."""
    headers = {}
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        name, colon, value = line.partition(":")
        if not colon or not name.strip() or " " in name.strip():
            raise ApiFailed(
                f"Headers, line {line_no}: write it as Name: value, e.g. Authorization: Bearer abc123"
            )
        headers[name.strip()] = value.strip()
    return headers


def check_request(request: ApiRequest) -> None:
    """The form's values make sense (before anything is fetched). Raises ApiFailed."""
    parts = urlsplit(request.url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ApiFailed("Type a full web address starting with https:// (or http://).")
    if request.method not in METHODS:
        raise ApiFailed("Choose GET or POST.")
    parse_headers(request.headers)
    if request.method == "POST" and request.body.strip():
        try:
            json.loads(request.body)
        except json.JSONDecodeError as error:
            raise ApiFailed(
                f"The Body is not valid JSON (line {error.lineno}, column {error.colno}: "
                f"{error.msg})."
            ) from error


def _resolve(host: str) -> list[str]:
    return [info[4][0] for info in socket.getaddrinfo(host, None)]


def check_host(url: str, limits: ApiLimits) -> None:
    """Refuse a host that points inside the network, when block_internal is on."""
    if not limits.block_internal:
        return
    host = (urlsplit(url).hostname or "").lower()
    allowed = {name.lower() for name in limits.allowed_hosts}
    if host in allowed:
        return
    try:
        addresses = _resolve(host)
    except (socket.gaierror, UnicodeError) as error:
        logger.info("API host not found: %s (%s)", host, error)
        raise ApiFailed(f"The server “{host}” was not found. Check the URL.") from error
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%")[0])
        if address not in allowed and not ip.is_global:
            logger.warning("API address refused: %s → %s", host, address)
            raise ApiFailed(
                f"“{host}” is an address inside the network or on this server, which is "
                "not allowed. Ask the administrator to add it to the allowed API hosts."
            )


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, limits: ApiLimits):
        super().__init__()
        self.limits = limits

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme not in ("http", "https"):
            raise ApiFailed("The API redirected to an address that is not http(s).")
        check_host(newurl, self.limits)  # a redirect may not lead inside the network either
        # shortcut: the address is checked, then looked up again when connecting; a server
        # that changes its DNS answer in between (DNS rebinding) is not caught.
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urlsplit(newurl).hostname != urlsplit(req.full_url).hostname:
            # Another server: don't hand it the key (urllib would copy every header).
            new.headers = {k: v for k, v in new.headers.items() if k.lower() in SAFE_HEADERS}
            logger.info("API redirected to %s: headers not sent there", safe_url(newurl))
        return new


def _open(request, limits: ApiLimits):
    """Send the request (replaced in tests)."""
    opener = urllib.request.build_opener(_CheckedRedirects(limits))
    return opener.open(request, timeout=limits.timeout)


def fetch_json(request: ApiRequest, limits: ApiLimits) -> bytes:
    """The API's reply (bytes). Raises ApiFailed with a message for the user."""
    check_request(request)
    check_host(request.url, limits)
    headers = {
        "Accept": "application/json",
        "User-Agent": limits.user_agent,
        **parse_headers(request.headers),
    }
    body = None
    if request.method == "POST":
        body = request.body.strip().encode("utf-8") or b"{}"
        if not any(name.lower() == "content-type" for name in headers):
            headers["Content-Type"] = "application/json"
    sent = urllib.request.Request(request.url, data=body, headers=headers, method=request.method)
    address = safe_url(request.url)
    try:
        with _open(sent, limits) as response:
            chunks, size = [], 0
            while chunk := response.read(CHUNK):
                size += len(chunk)
                if size > limits.max_bytes:
                    raise ApiFailed(
                        f"The reply is larger than the {limits.max_bytes / (1024 * 1024):g} MB "
                        "limit. Ask the API for fewer rows (e.g. a date range in the URL or Body)."
                    )
                chunks.append(chunk)
    except urllib.error.HTTPError as error:
        reason = STATUS_HELP.get(error.code) or (
            "the API's server had a problem: try again later" if error.code >= 500 else error.reason
        )
        logger.info("API replied %s for %s", error.code, address)
        raise ApiFailed(f"The API replied {error.code} ({reason}).") from error
    except TimeoutError as error:
        logger.info("API timed out: %s", address)
        raise ApiFailed(f"The API took longer than {limits.timeout} seconds to reply.") from error
    except urllib.error.URLError as error:
        if isinstance(error.reason, TimeoutError):
            logger.info("API timed out: %s", address)
            raise ApiFailed(
                f"The API took longer than {limits.timeout} seconds to reply."
            ) from error
        logger.info("API not reachable: %s (%s)", address, error.reason)
        raise ApiFailed(f"Could not reach the API ({error.reason}).") from error
    except (OSError, http.client.HTTPException) as error:  # e.g. the connection dropped
        logger.info("API connection failed: %s (%r)", address, error)
        raise ApiFailed("The API closed the connection without answering. Try again.") from error
    data = b"".join(chunks)
    if not data.strip():
        raise ApiFailed("The API sent an empty reply.")
    start = data.lstrip()[:1]
    if start not in (b"[", b"{"):
        preview = data.lstrip()[:40].decode("utf-8", errors="replace")
        raise ApiFailed(f"The reply is not JSON (it starts with “{preview}”).")
    return data
