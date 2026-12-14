"""Process-wide coalescing and short-lived results for audited MCP reads."""

import asyncio
import json
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import Future
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from threading import Lock
from typing import Literal

from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.types import CallToolResult, InputRequiredResult, TextContent

from jurisync.core import calls, ciencia, credentials, responses

# These implementations only read panels and lists. Process and document opens are deliberately absent,
# including tools whose annotation is READ_ONLY but whose answer carries a ciência block.
READ_TTLS = {
    "pje_get_counters": 30,
    "pje_list_intimacoes": 30,
    "eproc_get_counters": 30,
    "eproc_list_intimacoes": 30,
    "esaj_list_messages": 30,
    "esaj_list_intimacoes": 30,
    "jpe_get_counters": 30,
    "jpe_list_intimacoes": 30,
    "tucujuris_list_intimacoes": 30,
    "stj_get_counters": 30,
    "projudi_list_intimacoes": 30,
}


def read_ttl(name: str) -> int | None:
    default = READ_TTLS.get(name)
    if default is None or credentials.machine("JURISYNC_READ_CACHE", "on").strip().lower() in {"off", "0", "false"}:
        return None
    try:
        seconds = int(credentials.machine(f"JURISYNC_READ_CACHE_TTL_{name.upper()}", str(default)))
    except ValueError:
        return default
    return min(300, max(0, seconds))


@dataclass
class Usage:
    transport_requests: int = 0
    redirects: int = 0
    reported_requests: int = 0
    session_retries: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    logins: int = 0
    source: str = "live"
    report_failed: bool = False
    lock: Lock = field(default_factory=Lock)

    def fields(self) -> dict[str, str | int | bool]:
        with self.lock:
            return {
                # A connector may also log a curl call. Never add those two counts.
                "portal_requests": (self.transport_requests or self.reported_requests) + self.redirects,
                "http_redirects": self.redirects,
                "logins": self.logins,
                "cache_hit": self.source == "cache",
                "source": self.source,
                "session_retries": self.session_retries,
                "session_cache_hits": self.cache_hits,
                "session_cache_misses": self.cache_misses,
            }


usage: ContextVar[Usage | None] = ContextVar("jurisync_usage", default=None)


def count_request(status: int | None, *, transport: bool = False, redirects: int = 0) -> None:
    """Count curl dispatches including failures, falling back to explicit reports for other clients."""
    if (meter := usage.get()) is not None:
        with meter.lock:
            if transport:
                meter.transport_requests += 1
                if type(redirects) is int and redirects > 0:
                    meter.redirects += redirects
            else:
                meter.reported_requests += 1
            if status is None or (isinstance(status, int) and status >= 400):
                meter.report_failed = True


def count_cache(hit: bool) -> None:
    if (meter := usage.get()) is not None:
        with meter.lock:
            if hit:
                meter.cache_hits += 1
            else:
                meter.cache_misses += 1


def count_session_retry() -> None:
    if (meter := usage.get()) is not None:
        with meter.lock:
            meter.session_retries += 1


def count_login() -> None:
    if (meter := usage.get()) is not None:
        with meter.lock:
            meter.logins += 1


type _ReadKey = tuple[str, str, object, str, str, bytes]


def read_key(registration: object, name: str, arguments: Mapping[str, object]) -> _ReadKey | None:
    """Hash the OAuth subject and validated arguments, including defaults. Keep list order and string values."""
    portal = arguments.get("portal")
    if not isinstance(portal, str) or not portal:
        return None
    try:
        payload = json.dumps(
            (calls.user.get(), arguments), sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    except (TypeError, ValueError, RecursionError):
        return None
    return credentials.tenant(), portal, registration, credentials.signature(), name, sha256(payload).digest()


def _objects(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _objects(item)
    elif isinstance(value, list):
        for item in value:
            yield from _objects(item)


def gave_ciencia(data: object) -> bool:
    try:
        return any(
            isinstance(block := item.get("ciencia"), dict) and block.get("estado") == ciencia.GIVEN
            for item in _objects(data)
        )
    except RecursionError:
        return False


def _partial(value):
    # Lists can have a continuation or a generic untrusted-content notice even after a successful read.
    return (
        any(value.get(key) is False for key in ("success", "complete", "portalPendingComplete"))
        or any(
            value.get(key)
            for key in (
                "error",
                "errors",
                "problem",
                "diagnostics",
                "detalhesIndisponiveis",
                "changedWhileReading",
                "bucketShortfall",
                "processesOfInterestMayBePartial",
                "processesWithOpenVistaMayBePartial",
                "truncated",
                "movementsTruncated",
                "warning",
                "warnings",
            )
        )
        or any("rows remain unread" in note for note in (value.get("notes") or ()) if isinstance(note, str))
    )


def _snapshot(result, max_bytes):
    if not isinstance(result, CallToolResult):
        return None
    data = result.structured_content
    if data is None or "ciencia" in data:
        return None
    if not all(isinstance(block, TextContent) for block in result.content):
        return None
    if sum(len(block.text) for block in result.content if isinstance(block, TextContent)) > responses.BUDGET:
        return None
    try:
        clean = not result.is_error and data.get("success") is True
        for value in _objects(data):
            ciencia = value.get("ciencia")
            if isinstance(ciencia, dict) and "estado" in ciencia:
                return None
            if _partial(value):
                clean = False
        payload = result.model_dump_json(by_alias=True, round_trip=True).encode()
        if len(payload) <= max_bytes and CallToolResult.model_validate_json(payload) == result:
            return payload, clean
    except (ValueError, TypeError, RecursionError):
        # If a result cannot round-trip, keep the SDK's live result.
        pass
    return None


_Flight = Future[bytes | tuple[ToolError, str] | Literal["retry"] | None]


class ReadCache:
    def __init__(
        self,
        *,
        max_entries: int = 256,
        max_bytes: int = 8 * 1024 * 1024,
        max_flights: int = 256,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.max_flights = max_flights
        self.clock = clock
        self._lock = Lock()
        self._results: OrderedDict[_ReadKey, tuple[float, bytes]] = OrderedDict()
        self._next_expiry = float("inf")
        self._size = 0
        self._flights: dict[str, dict[_ReadKey, _Flight]] = {}
        self._flight_count = 0

    def _discard(self, key):
        self._size -= len(self._results.pop(key)[1])

    def invalidate(self, _portal: str) -> None:
        # A panel can include counters from other portals in the same office.
        tenant = credentials.tenant()
        with self._lock:
            for key in [key for key in self._results if key[0] == tenant]:
                self._discard(key)
            # Detach this generation so newer readers cannot join it and old leaders cannot publish.
            self._flights.pop(tenant, None)

    async def run(
        self,
        key: _ReadKey,
        ttl: int | None,
        invoke: Callable[[], Awaitable[CallToolResult | InputRequiredResult]],
        meter: Usage,
    ) -> CallToolResult | InputRequiredResult:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return await invoke()
        tenant = key[0]
        while True:
            with self._lock:
                now = self.clock()
                if now >= self._next_expiry:
                    self._next_expiry = float("inf")
                    for candidate, (until, _) in list(self._results.items()):
                        if until <= now:
                            self._discard(candidate)
                        else:
                            self._next_expiry = min(self._next_expiry, until)
                if ttl and key in self._results:
                    _, payload = self._results[key]
                    self._results.move_to_end(key)
                    meter.source = "cache"
                    return CallToolResult.model_validate_json(payload)
                generation = self._flights.get(tenant)
                flight = generation.get(key) if generation is not None else None
                if flight is None and self._flight_count < self.max_flights:
                    flight = Future()
                    # Cancelling one waiter must not cancel other calls' shared future.
                    flight.set_running_or_notify_cancel()
                    generation = self._flights.setdefault(tenant, {})
                    generation[key] = flight
                    self._flight_count += 1
                    break

            if flight is None:
                return await invoke()
            outcome = await asyncio.wrap_future(flight)
            if outcome == "retry":
                continue
            if outcome is None:
                return await invoke()
            meter.source = "single_flight"
            if isinstance(outcome, tuple):
                error, ref = outcome
                message = str(error).replace(f"ref={ref}", f"ref={calls.current()}") if ref else str(error)
                raise type(error)(message) from error.__cause__
            return CallToolResult.model_validate_json(outcome)

        outcome = None
        retain = False
        try:
            result = await invoke()
            if snapshot := _snapshot(result, self.max_bytes):
                outcome, clean = snapshot
                retain = clean and not meter.report_failed
            return result
        except (asyncio.CancelledError, TimeoutError):
            outcome = "retry"
            raise
        except ToolError as error:
            # Share SDK tool errors with waiters, preserving their own refs. A later call always retries.
            if type(error) in (ToolError, UnexpectedToolError):
                outcome = error, calls.current()
            raise
        finally:
            with self._lock:
                self._flight_count -= 1
                generation.pop(key)
                if self._flights.get(tenant) is not generation:
                    outcome = "retry"
                elif not generation:
                    self._flights.pop(tenant)
                if retain and isinstance(outcome, bytes) and ttl:
                    if key in self._results:
                        self._discard(key)
                    until = self.clock() + ttl
                    self._next_expiry = min(self._next_expiry, until)
                    self._results[key] = (until, outcome)
                    self._size += len(outcome)
                    while len(self._results) > self.max_entries or self._size > self.max_bytes:
                        self._discard(next(iter(self._results)))
                flight.set_result(outcome)


reads = ReadCache()
