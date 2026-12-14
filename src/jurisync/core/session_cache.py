"""Bounded, absolute-TTL cache for data read on an authenticated session."""

import time
from collections import OrderedDict
from collections.abc import Hashable
from dataclasses import dataclass
from threading import RLock
from weakref import ReferenceType, ref

from jurisync.core import credentials, service


@dataclass(frozen=True, slots=True)
class Entry[V]:
    stored_at: float
    value: V


@dataclass(slots=True)
class _Session[K, V]:
    reference: ReferenceType[object]
    signature: str
    entries: OrderedDict[K, Entry[V]]


class SessionCache[K: Hashable, V]:
    """Keep one bounded set of entries per tenant and session object.

    Hits never extend the TTL. A session that cannot be weakly referenced is never cached.
    Callers own any copying of mutable values and serialize portal operations through their session pool.
    """

    def __init__(self, ttl: float, max_entries: int, *, max_sessions: int = 128) -> None:
        if ttl <= 0 or max_entries <= 0 or max_sessions <= 0:
            raise ValueError("Session cache limits must be positive")
        self._ttl = ttl
        self._max_entries = max_entries
        self._max_sessions = max_sessions
        self._sessions: OrderedDict[tuple[str, int], _Session[K, V]] = OrderedDict()
        self._lock = RLock()

    def _state(self, session: object, *, create: bool = False) -> _Session[K, V] | None:
        """Find the current bucket or create it while holding the lock."""
        scope = (credentials.tenant(), id(session))
        signature = credentials.signature()
        state = self._sessions.get(scope)
        if state is not None and state.reference() is session and state.signature == signature:
            self._sessions.move_to_end(scope)
            return state
        self._sessions.pop(scope, None)
        if not create:
            return None

        def release(reference: ReferenceType[object]) -> None:
            with self._lock:
                held = self._sessions.get(scope)
                if held is not None and held.reference is reference:
                    self._sessions.pop(scope)

        try:
            reference = ref(session, release)
        except TypeError:
            return None
        state = _Session[K, V](reference, signature, OrderedDict())
        self._sessions[scope] = state
        if len(self._sessions) > self._max_sessions:
            self._sessions.popitem(last=False)
        return state

    def _fresh(self, entry: Entry[V], now: float) -> bool:
        return now - entry.stored_at < self._ttl

    def get(self, session: object, key: K) -> Entry[V] | None:
        entry = None
        with self._lock:
            state = self._state(session)
            if state is not None:
                entry = state.entries.get(key)
                if entry is not None and not self._fresh(entry, time.monotonic()):
                    state.entries.pop(key)
                    entry = None
        service.count_cache(entry is not None)
        return entry

    def put(self, session: object, key: K, value: V, *, stored_at: float | None = None) -> None:
        """Store a value with an optional earlier monotonic timestamp for its absolute TTL."""
        with self._lock:
            now = time.monotonic()
            entry = Entry(now if stored_at is None else min(stored_at, now), value)
            if not self._fresh(entry, now):
                return
            state = self._state(session, create=True)
            if state is None:
                return
            for old_key, old_entry in list(state.entries.items()):
                if not self._fresh(old_entry, now):
                    state.entries.pop(old_key)
            state.entries[key] = entry
            state.entries.move_to_end(key)
            if len(state.entries) > self._max_entries:
                state.entries.popitem(last=False)

    def replace(self, session: object, key: K, expected: Entry[V], value: V) -> None:
        """Enrich a still-current entry with the original absolute expiry."""
        with self._lock:
            state = self._state(session)
            if state is not None and state.entries.get(key) is expected:
                if self._fresh(expected, time.monotonic()):
                    state.entries[key] = Entry(expected.stored_at, value)
                else:
                    state.entries.pop(key)

    def discard(self, session: object, key: K) -> None:
        with self._lock:
            state = self._state(session)
            if state is not None:
                state.entries.pop(key, None)

    def clear(self, session: object) -> None:
        with self._lock:
            self._sessions.pop((credentials.tenant(), id(session)), None)
