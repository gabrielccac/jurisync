from dataclasses import dataclass

from jurisync.core import credentials, session_cache


@dataclass
class Session:
    identity: int = 0


def test_absolute_ttl_fifo_bound_and_enrichment(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(session_cache.time, "monotonic", lambda: now[0])
    cache = session_cache.SessionCache[str, str](ttl=10, max_entries=2)
    session = Session()
    cache.put(session, "old", "a")
    now[0] = 5
    cache.put(session, "fresh", "b")
    old = cache.get(session, "old")
    assert old is not None
    cache.replace(session, "old", old, "enriched")
    assert cache.get(session, "old") == session_cache.Entry(0, "enriched")
    now[0] = 10
    cache.put(session, "new", "c")
    assert cache.get(session, "old") is None
    assert cache.get(session, "fresh") is not None
    cache.put(session, "newest", "d")
    assert cache.get(session, "fresh") is None
    assert cache.get(session, "new") is not None


def test_tenants_credentials_and_session_instances_are_isolated():
    cache = session_cache.SessionCache[str, str](ttl=10, max_entries=2)
    session, another = Session(), Session()
    with credentials.scope("office-a", signature="version-1"):
        cache.put(session, "process", "a")
        assert cache.get(another, "process") is None
    with credentials.scope("office-b", signature="version-1"):
        assert cache.get(session, "process") is None
        cache.put(session, "process", "b")
    with credentials.scope("office-a", signature="version-2"):
        assert cache.get(session, "process") is None
        cache.put(session, "process", "new a")
    with credentials.scope("office-a", signature="version-1"):
        assert cache.get(session, "process") is None
    with credentials.scope("office-b", signature="version-1"):
        entry = cache.get(session, "process")
        assert entry is not None and entry.value == "b"


def test_put_with_original_timestamp_keeps_absolute_expiry(monkeypatch):
    now = [5.0]
    monkeypatch.setattr(session_cache.time, "monotonic", lambda: now[0])
    cache = session_cache.SessionCache[str, str](ttl=10, max_entries=2)
    session = Session()
    cache.put(session, "old", "a", stored_at=0.0)
    cache.put(session, "future", "b", stored_at=100.0)
    assert cache.get(session, "old") == session_cache.Entry(0.0, "a")
    assert cache.get(session, "future") == session_cache.Entry(5.0, "b")
    now[0] = 10.0
    cache.put(session, "expired", "c", stored_at=0.0)
    assert cache.get(session, "old") is None
    assert cache.get(session, "expired") is None
    assert cache.get(session, "future") is not None


def test_invalidation_and_telemetry(monkeypatch):
    observed = []
    monkeypatch.setattr(session_cache.service, "count_cache", observed.append)
    cache = session_cache.SessionCache[str, str](ttl=10, max_entries=2, max_sessions=1)
    session, another = Session(), Session()
    cache.put(session, "process", "first")
    old = cache.get(session, "process")
    assert old is not None
    cache.discard(session, "process")
    cache.replace(session, "process", old, "late")
    assert cache.get(session, "process") is None
    cache.put(session, "process", "second")
    cache.replace(session, "process", old, "late")
    assert cache.get(session, "process").value == "second"
    cache.put(another, "process", "third")
    assert cache.get(session, "process") is None
    cache.clear(another)
    assert cache.get(another, "process") is None
    assert cache.get(object(), "process") is None
    assert observed == [True, False, True, False, False, False]
