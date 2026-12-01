import asyncio
import logging
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Barrier, Event, Lock
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from jurisync.core import calls, credentials, service
from jurisync.core.http import log_request
from jurisync.core.mcp import MAY_GIVE_CIENCIA, READ_ONLY, WRITE, JurisyncServer
from jurisync.core.session_pool import SessionPool

READ = "pje_get_counters"
OPEN = "stj_get_process"  # READ_ONLY in the registry, but returns a ciência block.
PORTAL = "p1-1g"
URL = "https://portal.invalid/panel"


@pytest.fixture
def cache(monkeypatch):
    monkeypatch.delenv("JURISYNC_READ_CACHE", raising=False)
    monkeypatch.delenv("JURISYNC_READ_CACHE_TTL_PJE_GET_COUNTERS", raising=False)
    cache = service.ReadCache()
    monkeypatch.setattr(service, "reads", cache)
    return cache


def server_for(fetch, name=READ, annotations=READ_ONLY):
    server = JurisyncServer("P1")

    @server.tool(name=name, annotations=annotations)
    def read(portal: str = PORTAL, regions: bool = False, filters: list[str] | None = None) -> dict[str, Any]:
        return fetch(portal, regions, filters)

    return server


def call(server, *, name=READ, tenant="office-p1", signature="s1", **arguments):
    with credentials.scope(tenant, signature=signature):
        return asyncio.run(server.call_tool(name, arguments))


@pytest.mark.parametrize("failed", [False, True])
def test_simultaneous_threads_share_one_portal_request(cache, caplog, monkeypatch, failed):
    monkeypatch.setenv("JURISYNC_READ_CACHE_TTL_PJE_GET_COUNTERS", "0")
    caplog.set_level(logging.INFO, logger="jurisync")
    callers = 6
    all_waiting = Event()
    ready = Barrier(callers)
    guard = Lock()
    followers = 0
    requests = 0
    logins = 0

    class ObservedFuture(Future):
        def add_done_callback(self, fn):
            super().add_done_callback(fn)
            nonlocal followers
            with guard:
                followers += 1
                if followers == callers - 1:
                    all_waiting.set()

    monkeypatch.setattr(service, "Future", ObservedFuture)

    def login(_):
        nonlocal logins
        logins += 1
        return object()

    pool = SessionPool(login, lambda *_: True, lambda _: None)

    def fetch(portal, regions, filters):
        def read(_):
            nonlocal requests
            requests += 1
            log_request("GET", URL, 503 if failed else 200)
            assert all_waiting.wait(15)
            if failed:
                raise ToolError(f"[portal_unavailable] P1 ref={calls.current()}")
            return {"success": True, "regions": regions, "filters": filters}

        return pool.run(portal, read)

    server = server_for(fetch)

    def worker(index):
        ready.wait(timeout=15)
        arguments = (
            {"portal": PORTAL, "regions": False, "filters": ["p1", "p2"]} if index % 2 else {"filters": '["p1","p2"]'}
        )
        if failed:
            with pytest.raises(ToolError) as error:
                call(server, **arguments)
            return str(error.value).rsplit("ref=", 1)[-1]
        return call(server, **arguments)

    with ThreadPoolExecutor(max_workers=callers) as workers:
        results = list(workers.map(worker, range(callers)))
    if failed:
        assert len(set(results)) == callers
    else:
        assert all(result == results[0] for result in results)
    assert requests == logins == 1
    assert len(cache._flights) == len(cache._results) == 0
    logs = [record.getMessage() for record in caplog.records if getattr(record, "event", None) == "call"]
    assert sum("portal_requests=1 logins=1 cache_hit=False source=live" in line for line in logs) == 1
    assert (
        sum("portal_requests=0 logins=0 cache_hit=False source=single_flight" in line for line in logs) == callers - 1
    )


def test_ttl_isolation_and_credentials_change(cache, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="jurisync")
    now = 10
    cache.clock = lambda: now
    count = 0
    monkeypatch.setenv("JURISYNC_READ_CACHE_TTL_PJE_GET_COUNTERS", "40")

    def fetch(*_):
        nonlocal count
        count += 1
        log_request("GET", URL, 200)
        return {"success": True, "value": count, "nested": {"items": [1]}}

    server = server_for(fetch)
    first = call(server, filters=["p1", "p2"])
    assert call(server, filters=["p1", "p2"], regions=False, portal=PORTAL) == first
    from_cache = call(server, filters=["p1", "p2"])
    from_cache.structured_content["nested"]["items"].clear()
    assert call(server, filters=["p1", "p2"]) == first

    assert call(server, filters=["p2", "p1"]) != first
    assert call(server, filters=["p1", "p2"], portal="p2-1g") != first
    assert call(server, filters=["p1", "p2"], tenant="office-p2") != first
    assert call(server, filters=["p1", "p2"], signature="s2") != first
    assert count == 5

    now = 49
    assert call(server, filters=["p1", "p2"]) == first
    now = 50
    assert call(server, filters=["p1", "p2"]) != first
    assert count == 6
    assert len(cache._results) == 1
    assert "portal_requests=0 logins=0 cache_hit=True source=cache" in caplog.text


@pytest.mark.parametrize(
    ("name", "annotations", "answer", "status"),
    [
        (OPEN, READ_ONLY, {"success": True}, 200),
        (READ, MAY_GIVE_CIENCIA, {"success": True}, 200),
        (READ, WRITE, {"success": True}, 200),
        (READ, READ_ONLY, {"success": True, "ciencia": {"estado": "nenhuma"}}, 200),
        (READ, READ_ONLY, {"success": False}, 200),
        (READ, READ_ONLY, {"success": True, "items": [{"error": "P1"}]}, 200),
        (READ, READ_ONLY, {"success": True}, 503),
    ],
)
def test_uncacheable_calls_keep_their_live_behavior(cache, caplog, name, annotations, answer, status):
    caplog.set_level(logging.INFO, logger="jurisync")
    count = 0

    def fetch(*_):
        nonlocal count
        count += 1
        log_request("GET", URL, status)
        return answer

    server = server_for(fetch, name, annotations)
    assert call(server, name=name) == call(server, name=name)
    assert count == 2
    assert not cache._results


def test_machine_switch_bypasses_cache(cache, monkeypatch):
    monkeypatch.setenv("JURISYNC_READ_CACHE", "off")
    count = 0

    def fetch(*_):
        nonlocal count
        count += 1
        return {"success": True}

    server = server_for(fetch)
    call(server)
    call(server)
    assert count == 2
    assert not cache._results


@pytest.mark.parametrize(
    ("name", "annotations", "tenants"),
    [
        (READ, READ_ONLY, ["office-p1", "office-p2"]),
        (READ, MAY_GIVE_CIENCIA, ["office-p1", "office-p1"]),
        (OPEN, READ_ONLY, ["office-p1", "office-p1"]),
    ],
)
def test_isolated_or_effectful_calls_never_join_a_flight(cache, name, annotations, tenants):
    both_live = Barrier(2)

    def fetch(*_):
        both_live.wait(timeout=10)
        return {"success": True, "value": credentials.tenant()}

    server = server_for(fetch, name, annotations)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda tenant: call(server, name=name, tenant=tenant), tenants))
    assert [result.structured_content["value"] for result in results] == tenants


def test_global_entry_byte_and_response_limits(cache):
    count = 0

    def fetch(_, __, filters):
        nonlocal count
        count += 1
        return {"success": True, "value": count, "text": "p" * (int(filters[0]) if filters else 0)}

    server = server_for(fetch)
    cache.max_entries = 2
    first = call(server, tenant="office-p1")
    call(server, tenant="office-p2")
    assert call(server, tenant="office-p1") == first
    call(server, tenant="office-p3")
    assert len(cache._results) == 2
    call(server, tenant="office-p2")
    assert count == 4  # The least recently used entry belonged to P2.

    cache.max_bytes = 1024
    call(server, tenant="office-p1", filters=["340"])
    call(server, tenant="office-p2", filters=["340"])
    assert len(cache._results) == 1
    assert cache._size <= cache.max_bytes
    assert call(server, filters=["2000"]) != call(server, filters=["2000"])
    assert all(len(payload) <= cache.max_bytes for _, payload in cache._results.values())

    cache.max_bytes = 1024 * 1024
    assert call(server, filters=["60001"]) != call(server, filters=["60001"])
