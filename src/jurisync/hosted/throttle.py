"""Slow down password guessing on the sign-in pages: a few failures per key per window, then a pause.

The sign-in page keeps two of these, one keyed by e-mail and one by client address. Memory is bounded: a key with no
recent failure is not kept, and past ``max_keys`` the keys that failed longest ago are dropped.
"""

import ipaddress
import os
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

if TYPE_CHECKING:
    from uvicorn._types import ASGI3Application

MAX_FAILURES = 8
IP_MAX_FAILURES = 30  # an office shares one address, so this is looser than the per-e-mail limit
WINDOW = 15 * 60
MAX_KEYS = 10_000
KEY_LENGTH = 320
# The header in which the proxy in front of the server writes the client's address, when it has one of its own
# (``CF-Connecting-IP`` behind Cloudflare). Read only on connections from this host. Unset: the last hop of
# ``X-Forwarded-For``.
CLIENT_IP_HEADER = "JURISYNC_CLIENT_IP_HEADER"
# Scope key with the peer of the connection itself, before uvicorn's proxy headers replace ``client``.
PEER_KEY = "jurisync.peer"
LOCAL_PROXY = "127.0.0.1"


class Throttle:
    def __init__(
        self,
        max_failures: int = MAX_FAILURES,
        window: float = WINDOW,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = MAX_KEYS,
    ) -> None:
        self._max = max_failures
        self._window = window
        self._clock = clock
        self._max_keys = max_keys
        self._failures = {}  # key -> failure moments; dict order is the order of each key's latest failure
        self._lock = threading.Lock()

    def _recent(self, key):
        now = self._clock()
        recent = [moment for moment in self._failures.get(key, ()) if now - moment < self._window]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def blocked(self, key: str) -> bool:
        key = key[:KEY_LENGTH]
        with self._lock:
            return len(self._recent(key)) >= self._max

    def fail(self, key: str) -> None:
        key = key[:KEY_LENGTH]
        with self._lock:
            recent = self._recent(key)
            self._failures.pop(key, None)
            # A blocked key keeps its newest failures only, so one key never grows past the limit.
            self._failures[key] = [*recent, self._clock()][-self._max :]
            if len(self._failures) > self._max_keys:
                for stale in list(self._failures):
                    self._recent(stale)
                while len(self._failures) > self._max_keys:
                    del self._failures[next(iter(self._failures))]

    def clear(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key[:KEY_LENGTH], None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._failures)


def _address(text):
    try:
        return ipaddress.ip_address(text.strip().strip("[]"))
    except ValueError:
        return None


class RememberPeer:
    """ASGI: keeps the connection's own peer under ``PEER_KEY`` before an inner ``ProxyHeadersMiddleware`` replaces
    ``client`` with the forwarded address, so ``request_address`` can still tell whether the proxy on this host sent it."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket") and scope.get("client"):
            scope = {**scope, PEER_KEY: scope["client"][0]}
        await self.app(scope, receive, send)


def behind_local_proxy(app: ASGIApp) -> RememberPeer:
    """``app`` as ``serve`` runs it: uvicorn's proxy headers trusted from this host only, and the original peer kept."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    proxied = ProxyHeadersMiddleware(cast("ASGI3Application", app), trusted_hosts=LOCAL_PROXY)
    return RememberPeer(cast(ASGIApp, proxied))


def request_address(request: Request) -> str:
    """``client_address`` of a Starlette request, reading the header the operator named in ``CLIENT_IP_HEADER``."""
    name = os.environ.get(CLIENT_IP_HEADER, "").strip()
    peer = request.client.host if request.client else ""
    return client_address(
        peer,
        request.headers.get("x-forwarded-for", ""),
        request.headers.get(name, "") if name else "",
        via=request.scope.get(PEER_KEY, peer),
    )


def client_address(peer: str, forwarded_for: str = "", named: str = "", via: str | None = None) -> str:
    """The address to throttle a request by.

    ``named`` is the value of the operator's ``CLIENT_IP_HEADER``; it counts only when the connection itself (``via``,
    the peer before uvicorn's proxy headers; ``peer`` when not given) is loopback, i.e. the proxy on this host sent the
    request: anyone reaching the port directly could write whatever they like in it. Otherwise ``X-Forwarded-For``
    counts only when the direct peer is 127.0.0.1, and only its last hop, the one that proxy added: the values before it
    are whatever the client sent, so a guesser could change "address" on every attempt. An IPv6 client is its /64,
    since one subscriber holds the whole prefix.
    """
    direct_peer = peer if via is None else via
    connection = _address(direct_peer)
    address = _address(named) if connection is not None and connection.is_loopback else None
    if address is None:
        address = _address(peer or "")
        if direct_peer == LOCAL_PROXY:
            address = _address(forwarded_for.rsplit(",", 1)[-1]) or connection
    if address is None:
        return (peer or "unknown")[:64]
    if address.version == 6:
        if address.ipv4_mapped is None:
            return str(ipaddress.ip_network((address, 64), strict=False))
        address = address.ipv4_mapped
    return str(address)
