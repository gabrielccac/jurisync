"""How much of the hosted server one kind of work may take, so a slow portal never stops the others.

Sync tools run in anyio's worker threads, and a call may sit there for minutes waiting for a portal, the office's
session or a login slot. Two bounds keep that from reaching everyone:

* The short work every request needs (the token and office lookups, the vault, the offered portals, the call log) runs
  under its own limiter, ``control``: it has ``JURISYNC_CONTROL_THREADS`` threads that no tool can take, so sign-ins and
  the other offices' requests are still answered while every tool thread is busy.
* One office runs at most ``JURISYNC_OFFICE_MAX_CALLS`` tool calls at a time (``OfficeCalls``). A further call waits up to
  ``JURISYNC_OFFICE_WAIT_SECONDS`` for one of them to end, then fails with a clear ``busy`` error and was not started.

``JURISYNC_TOOL_THREADS`` is the size of the tools' own pool (anyio's default is 40).
"""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import anyio
import anyio.to_thread
from anyio.lowlevel import RunVar

from jurisync.core.session_pool import _env_number

CONTROL_THREADS = 8
TOOL_THREADS = 64
OFFICE_MAX_CALLS = 4
OFFICE_WAIT = 20

_control: RunVar[anyio.CapacityLimiter] = RunVar("jurisync_control_threads")


def control() -> anyio.CapacityLimiter:
    """The limiter of the requests' own short work, one per event loop."""
    try:
        return _control.get()
    except LookupError:
        limiter = anyio.CapacityLimiter(max(1, _env_number("JURISYNC_CONTROL_THREADS", CONTROL_THREADS, int)))
        _control.set(limiter)
        return limiter


async def in_control[Result, *Args](function: Callable[[*Args], Result], *args: *Args) -> Result:
    """``function(*args)`` in a worker thread that tools cannot take."""
    return await anyio.to_thread.run_sync(function, *args, limiter=control())


def size_tool_threads() -> None:
    """Set how many sync tools run at once in this event loop (the app's lifespan calls it)."""
    wanted = max(1, _env_number("JURISYNC_TOOL_THREADS", TOOL_THREADS, int))
    anyio.to_thread.current_default_thread_limiter().total_tokens = wanted


class OfficeBusy(Exception):
    """The office already runs its share of calls and none ended in time; ``running`` and ``limit`` say how many."""

    def __init__(self, running: int, limit: int) -> None:
        super().__init__(f"{running} calls of this office are already running (limit {limit})")
        self.running = running
        self.limit = limit


class UploadBusy(Exception):
    """No upload slot became available in time."""


class OfficeCalls:
    """Counts the tool calls in progress per office, across every endpoint of the app, and bounds them."""

    def __init__(self, limit: int | None = None, wait: float | None = None) -> None:
        self._limit = limit
        self._wait = wait
        self._running = {}  # tenant id -> calls in progress
        self._ended = {}  # tenant id -> event set when one of its calls ends

    def limit(self) -> int:
        if self._limit is not None:
            return self._limit
        return max(1, _env_number("JURISYNC_OFFICE_MAX_CALLS", OFFICE_MAX_CALLS, int))

    def running(self, tenant: str | None = None) -> int:
        """Calls in progress: of one office, or of all of them."""
        return sum(self._running.values()) if tenant is None else self._running.get(tenant, 0)

    @asynccontextmanager
    async def slot(self, tenant: str) -> AsyncIterator[None]:
        """Hold one of the office's places for the block; ``OfficeBusy`` when none frees up within the wait."""
        limit = self.limit()
        wait = self._wait if self._wait is not None else _env_number("JURISYNC_OFFICE_WAIT_SECONDS", OFFICE_WAIT)
        deadline = anyio.current_time() + max(0, wait)
        while self._running.get(tenant, 0) >= limit:
            remaining = deadline - anyio.current_time()
            if remaining <= 0:
                raise OfficeBusy(self._running[tenant], limit)
            ended = self._ended.setdefault(tenant, anyio.Event())
            with anyio.move_on_after(remaining):
                await ended.wait()
        self._running[tenant] = self._running.get(tenant, 0) + 1
        try:
            yield
        finally:
            self._running[tenant] -= 1
            if not self._running[tenant]:
                del self._running[tenant]
            ended = self._ended.pop(tenant, None)
            if ended is not None:
                ended.set()
