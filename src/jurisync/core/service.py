"""Process-wide coalescing and short-lived results for audited MCP reads."""

import asyncio
import json
import logging
import time
from collections import OrderedDict
from concurrent.futures import Future
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from threading import Lock

from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.types import CallToolResult, TextContent

from jurisync.core import calls, credentials, responses

# These implementations only read panels and lists. Process and document opens are deliberately absent,
# including tools whose annotation is READ_ONLY but whose answer carries a ciência block.
READ_TTLS = {
    "pje_get_counters": 30,
    "pje_list_intimacoes": 30,
    "eproc_get_counters": 30,
    "eproc_list_intimacoes": 30,
    "esaj_list_messages": 30,
    "projudi_list_intimacoes": 30,
}


def read_ttl(name):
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
    portal_requests: int = 0
    logins: int = 0
    source: str = "live"
    report_failed: bool = False
    lock: Lock = field(default_factory=Lock)

    def fields(self):
        with self.lock:
            return self.portal_requests, self.logins, self.source == "cache", self.source


usage: ContextVar[Usage | None] = ContextVar("jurisync_usage", default=None)


class _RequestMeter(logging.Filter):
    def filter(self, record):
        meter = usage.get()
        if meter is not None and record.funcName == "log_request":
            with meter.lock:
                meter.portal_requests += 1
                if (
                    isinstance(record.args, tuple)
                    and len(record.args) == 3
                    and isinstance(record.args[2], int)
                    and record.args[2] >= 400
                ):
                    meter.report_failed = True
        return True


logging.getLogger("jurisync.http").addFilter(_RequestMeter())


def count_login():
    if (meter := usage.get()) is not None:
        with meter.lock:
            meter.logins += 1


def read_key(registration, name, arguments):
    """Hash validated arguments, including defaults. Keep list order and leave string values untouched."""
    portal = arguments.get("portal")
    if not isinstance(portal, str) or not portal:
        return None
    try:
        payload = json.dumps(arguments, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        return None
    return registration, credentials.tenant(), credentials.signature(), portal, name, sha256(payload).digest()


def _objects(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _objects(item)
    elif isinstance(value, list):
        for item in value:
            yield from _objects(item)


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
            if value.get("success") is False or any(
                value.get(k) for k in ("error", "errors", "problem", "diagnostics")
            ):
                clean = False
        payload = result.model_dump_json(by_alias=True, round_trip=True).encode()
        if len(payload) <= max_bytes and CallToolResult.model_validate_json(payload) == result:
            return payload, clean
    except (ValueError, TypeError, RecursionError):
        # If a result cannot round-trip, keep the SDK's live result.
        pass
    return None


class ReadCache:
    def __init__(self, *, max_entries=256, max_bytes=8 * 1024 * 1024, max_flights=256, clock=time.monotonic):
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.max_flights = max_flights
        self.clock = clock
        self._lock = Lock()
        self._results: OrderedDict[tuple, tuple[float, bytes]] = OrderedDict()
        self._size = 0
        self._flights: dict[tuple, Future[bytes | tuple[ToolError, str] | None]] = {}

    def _discard(self, key):
        self._size -= len(self._results.pop(key)[1])

    async def run(self, key, ttl, invoke, meter):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return await invoke()
        with self._lock:
            now = self.clock()
            for expired in [key for key, (until, _) in self._results.items() if until <= now]:
                self._discard(expired)
            if ttl and key in self._results:
                _, payload = self._results[key]
                self._results.move_to_end(key)
                meter.source = "cache"
                return CallToolResult.model_validate_json(payload)
            flight = self._flights.get(key)
            leader = flight is None and len(self._flights) < self.max_flights
            if leader:
                flight = Future()
                # Cancelling one waiter must not cancel other calls' shared future.
                flight.set_running_or_notify_cancel()
                self._flights[key] = flight

        if not leader:
            if flight is not None and (outcome := await asyncio.wrap_future(flight)) is not None:
                meter.source = "single_flight"
                if isinstance(outcome, tuple):
                    error, ref = outcome
                    message = str(error).replace(f"ref={ref}", f"ref={calls.current()}") if ref else str(error)
                    raise type(error)(message) from error.__cause__
                return CallToolResult.model_validate_json(outcome)
            return await invoke()

        assert flight is not None
        outcome = None
        retain = False
        try:
            result = await invoke()
            if snapshot := _snapshot(result, self.max_bytes):
                outcome, clean = snapshot
                retain = clean and not meter.report_failed
            return result
        except ToolError as error:
            # Share SDK tool errors with waiters, preserving their own refs. A later call always retries.
            if type(error) in (ToolError, UnexpectedToolError):
                outcome = error, calls.current()
            raise
        finally:
            with self._lock:
                if retain and isinstance(outcome, bytes) and ttl:
                    if key in self._results:
                        self._discard(key)
                    self._results[key] = (self.clock() + ttl, outcome)
                    self._size += len(outcome)
                    while len(self._results) > self.max_entries or self._size > self.max_bytes:
                        self._discard(next(iter(self._results)))
                self._flights.pop(key)
                flight.set_result(outcome)


reads = ReadCache()
