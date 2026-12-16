"""Request guards and conventions shared by every portal connector.

Every URL a connector follows (redirects, form actions, links found in HTML)
goes through ``require_url`` first, so a portal page can never steer an
authenticated session to another host.
"""

import logging
from collections.abc import Callable, Container
from typing import TypedDict, cast
from urllib.parse import urlsplit

from curl_cffi.requests import Response, Session
from curl_cffi.requests.impersonate import BrowserTypeLiteral

from jurisync.core.redaction import url_shape

IMPERSONATE: BrowserTypeLiteral = "chrome"  # TLS/HTTP fingerprint presented to portals behind WAFs
TIMEOUT = 30
REDIRECTS = frozenset({301, 302, 303, 307, 308})

log = logging.getLogger("jurisync.http")


class UnsafeUrlError(RuntimeError):
    pass


def require_url(
    value: str | None,
    *,
    hosts: Container[str],
    path: str | None = None,
    path_prefix: str | None = None,
    label: str = "portal",
    allow_fragment: bool = True,
    ports: Container[int | None] = (None, 443),
) -> str:
    """Accept only https on an allowed host and port (the default one unless ``ports`` says more), without credentials.

    ``path`` requires an exact path; ``path_prefix`` a path prefix.
    Returns the URL unchanged.
    """
    parts = urlsplit(value or "")
    try:
        port = parts.port
    except ValueError:
        raise UnsafeUrlError(f"Unexpected {label} URL port") from None
    host = (parts.hostname or "").lower()
    if (
        parts.scheme.lower() != "https"
        or host not in hosts
        or port not in ports
        or parts.username
        or parts.password
        or ";" in parts.path
        or (parts.fragment and not allow_fragment)
    ):
        raise UnsafeUrlError(f"Unexpected {label} URL: {url_shape(value)}")
    if (path is not None and parts.path != path) or (
        path_prefix is not None and not parts.path.startswith(path_prefix)
    ):
        raise UnsafeUrlError(f"Unexpected {label} URL path: {url_shape(value)}")
    return cast(str, value)


class _StreamOption(TypedDict, total=False):
    stream: bool


def follow_redirects(
    session: Session,
    response: Response,
    *,
    check: Callable[[str], object],
    cert: str | tuple[str, str] | None = None,
    hops: int = 10,
    rewrite: Callable[[str], str | bytes] | None = None,
    timeout: float | tuple[float, float] = TIMEOUT,
    impersonate: BrowserTypeLiteral | None = None,
    stream: bool = False,
) -> Response:
    """Follow redirect responses by hand, validating every hop with ``check(url)`` before requesting it.

    ``rewrite(url)`` may adjust a hop first (e.g. an http bounce to https). A portal page can never steer an
    authenticated session to another host, because ``check`` raises for any URL it does not accept.
    ``impersonate`` overrides the global fingerprint for portals whose edge resets the default one.
    ``stream`` requests each hop streamed and closes every redirect answer it leaves, the refused one included.
    """
    from urllib.parse import urljoin

    for _ in range(hops):
        location = response.headers.get("Location")
        if response.status_code not in REDIRECTS or not location:
            break
        url = urljoin(response.url, location)
        if rewrite is not None:
            url = cast(str, rewrite(url))
        try:
            check(url)
        finally:
            if stream:
                response.close()
        options: _StreamOption = {"stream": True} if stream else {}
        response = session.get(
            url, impersonate=impersonate or IMPERSONATE, cert=cert, allow_redirects=False, timeout=timeout, **options
        )
    return response


def impersonate_for(config: object) -> BrowserTypeLiteral:
    """The curl_cffi profile for a portal: its own override, else the global default."""
    return cast(BrowserTypeLiteral, getattr(config, "impersonate", "") or IMPERSONATE)


def same_endpoint(response_url: str | None, expected_url: str) -> bool:
    """Whether a response landed on the expected https host and path (ignoring the query)."""
    actual, expected = urlsplit(response_url or ""), urlsplit(expected_url)
    return (actual.scheme, actual.netloc, actual.path) == ("https", expected.netloc, expected.path)


class ServerLogHandler(logging.StreamHandler):
    """The one stderr handler of a server (``enable_request_logging``), so a second call replaces it."""


def enable_request_logging(structured: bool = False) -> None:
    """Show request progress on stderr (CLIs and MCP servers; stdout stays clean): JSON lines with the call for a server
    (``structured``), the bare message for a CLI (``core.logs``).

    A server logs every logger through the root, once: the MCP SDK's own lines (the error text an agent got) join the
    call's JSON, and the SDK's Rich handler, which repeated each line as wrapped terminal text, is taken off."""
    import sys

    from jurisync.core import logs

    handler = (ServerLogHandler if structured else logging.StreamHandler)(sys.stderr)
    handler.setFormatter(logs.formatter(structured))
    logger = logging.getLogger("jurisync")
    logger.setLevel(logging.INFO)
    if not structured:
        if not logger.handlers:
            logger.addHandler(handler)
        return
    root = logging.getLogger()
    for existing in root.handlers[:]:
        if isinstance(existing, ServerLogHandler) or type(existing).__name__ == "RichHandler":
            root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(logging.INFO)


def log_request(method: str, url: str, status: int | None) -> None:
    log.info("%-4s %s -> %s", method, url_shape(url), status)
