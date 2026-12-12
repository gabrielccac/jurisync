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


def test_concurrent_oauth_users_in_one_office_get_their_own_login_guidance(cache):
    both_live = Barrier(2)
    masked = "f***@example.test"
    owner, colleague = "fictional-user-a", "fictional-user-b"

    def fetch(*_):
        both_live.wait(timeout=5)
        if calls.user.get() == owner:
            raise ToolError(f"[code_required] {masked}. Confirme com esaj_verify_login_code.")
        raise ToolError("[code_required] Peça ao usuário que iniciou o login para confirmar o código.")

    server = server_for(fetch, name="esaj_list_messages")

    def read_as(user):
        token = calls.user.set(user)
        try:
            with pytest.raises(ToolError, match=r"\[code_required\]") as error:
                call(server, name="esaj_list_messages")
            return str(error.value)
        finally:
            calls.user.reset(token)

    with ThreadPoolExecutor(max_workers=2) as workers:
        owner_error, colleague_error = workers.map(read_as, (owner, colleague))
    assert masked in owner_error
    assert "esaj_verify_login_code" in owner_error
    assert "usuário que iniciou o login" in colleague_error
    assert masked not in colleague_error
    assert "esaj_verify_login_code" not in colleague_error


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


@pytest.mark.parametrize(
    ("name", "partial"),
    [
        ("pje_list_intimacoes", {"inboxes": [{"rows": [{"detalhesIndisponiveis": True}]}]}),
        ("pje_list_intimacoes", {"inboxes": [{"complete": False}]}),
        ("pje_list_intimacoes", {"inboxes": [{"changedWhileReading": True}]}),
        ("pje_list_intimacoes", {"bucketShortfall": {"bucketCount": 1, "foundInInboxes": 0}}),
        ("eproc_list_intimacoes", {"pagination": {"complete": False}}),
        ("eproc_list_intimacoes", {"queues": [{"problem": "queue request failed"}]}),
        ("eproc_list_intimacoes", {"notes": ["rows remain unread, so it may be on a later page: raise maxPages"]}),
        ("eproc_get_counters", {"diagnostics": ["panel_counters_unavailable"]}),
        ("eproc_get_counters", {"panel": [{"error": "the portal did not answer this fieldset"}]}),
        ("projudi_list_intimacoes", {"awaitingCiencia": {"complete": False}}),
        ("projudi_list_intimacoes", {"portalPendingComplete": False}),
        ("projudi_list_intimacoes", {"complete": False}),
        ("esaj_list_intimacoes", {"complete": False, "note": "Panel unavailable"}),
        ("jpe_get_counters", {"complete": False}),
        ("stj_get_counters", {"processesOfInterestMayBePartial": True}),
        ("esaj_list_messages", {"movementsTruncated": True}),
        ("esaj_list_messages", {"truncated": {"shown": 1, "total": 2}}),
        ("esaj_list_messages", {"warning": "Leitura incompleta."}),
        ("esaj_list_messages", {"warnings": ["Leitura incompleta."]}),
    ],
)
def test_partial_success_retries_then_caches_recovered_read(cache, name, partial):
    responses = iter([partial, {"next": {"page": 2}, "notice": "P1", "complete": True}])
    server = server_for(lambda *_: {"success": True, **next(responses)}, name)
    first = call(server, name=name)
    assert first.structured_content == {"success": True, **partial}
    assert not cache._results
    recovered = call(server, name=name)
    assert recovered.structured_content["complete"] is True
    assert call(server, name=name) == recovered


@pytest.mark.parametrize(
    ("annotations", "state", "failure", "different_portal", "invalidates"),
    [
        (READ_ONLY, "dada", False, False, True),
        (READ_ONLY, "pendente", False, False, False),
        (READ_ONLY, "dada", False, True, True),
        (MAY_GIVE_CIENCIA, "desconhecida", False, False, True),
        (MAY_GIVE_CIENCIA, None, True, False, True),
    ],
)
def test_ciencia_invalidates_all_portals_namespaces_and_signatures_for_its_tenant(
    cache, annotations, state, failure, different_portal, invalidates
):
    pending = True

    def fetch(*_):
        return {"success": True, "pending": pending}

    counters = server_for(fetch)
    notices = server_for(fetch, "pje_list_intimacoes")
    opening = JurisyncServer("P1")

    @opening.tool(name=OPEN, annotations=annotations)
    def open_ato(portal: str = PORTAL) -> dict[str, Any]:
        nonlocal pending
        pending = False
        if failure:
            raise ToolError("P1")
        return {
            "success": True,
            "portal": "p2-1g" if different_portal else portal,
            "items": [{"ciencia": {"estado": state}}],
        }

    target = "p2-1g" if different_portal else PORTAL
    other = PORTAL if different_portal else "p2-1g"
    counter_before = call(counters, portal=target)
    notices_before = call(notices, portal=target, name="pje_list_intimacoes", signature="old")
    other_portal = call(counters, portal=other)
    other_tenant = call(counters, tenant="office-p2", portal=target)
    if failure:
        with pytest.raises(ToolError, match="P1"):
            call(opening, name=OPEN)
    else:
        call(opening, name=OPEN)

    assert (call(counters, portal=target) != counter_before) == invalidates
    assert (call(notices, portal=target, name="pje_list_intimacoes", signature="old") != notices_before) == invalidates
    assert (call(counters, portal=other) != other_portal) == invalidates
    assert call(counters, tenant="office-p2", portal=target) == other_tenant
    assert cache._size == sum(len(payload) for _, payload in cache._results.values())


def test_eproc_first_degree_counters_refresh_after_second_degree_ciencia(cache, monkeypatch):
    monkeypatch.delenv("JURISYNC_READ_CACHE_TTL_EPROC_GET_COUNTERS", raising=False)
    pending = 1
    name = "eproc_get_counters"
    counters = server_for(
        lambda portal, *_: {
            "success": True,
            "portal": portal,
            "instances": [{"instance": "2g", "current": False, "counters": {"pending": pending}}],
        },
        name,
    )
    opening = JurisyncServer("Eproc")

    @opening.tool(name="eproc_get_process", annotations=MAY_GIVE_CIENCIA)
    def open_process(portal: str) -> dict[str, Any]:
        nonlocal pending
        pending = 0
        return {"success": True, "portal": portal, "ciencia": {"estado": "dada"}}

    before = call(counters, name=name, portal="tjmg-1g")
    assert before.structured_content["instances"][0]["counters"]["pending"] == 1
    assert call(counters, name=name, portal="tjmg-1g") == before

    call(opening, name="eproc_get_process", portal="tjmg-2g")

    after = call(counters, name=name, portal="tjmg-1g")
    assert after.structured_content["instances"][0]["counters"]["pending"] == 0


def test_read_from_before_ciencia_in_another_portal_cannot_overwrite_cache_or_take_new_followers(cache):
    async def scenario():
        reading = asyncio.Event()
        finish = asyncio.Event()
        pending = True
        server = JurisyncServer("P1")

        @server.tool(name=READ, annotations=READ_ONLY)
        async def read(portal: str = PORTAL) -> dict[str, Any]:
            was_pending = pending
            if was_pending:
                reading.set()
                await finish.wait()
            return {"success": True, "pending": was_pending}

        @server.tool(name=OPEN, annotations=MAY_GIVE_CIENCIA)
        async def open_ato(portal: str = PORTAL) -> dict[str, Any]:
            nonlocal pending
            pending = False
            return {"success": True, "ciencia": {"estado": "dada"}}

        before = asyncio.create_task(server.call_tool(READ, {}))
        await reading.wait()
        follower = asyncio.create_task(server.call_tool(READ, {}))
        await asyncio.sleep(0)
        try:
            await server.call_tool(OPEN, {"portal": "p2-1g"})
            after = await asyncio.wait_for(server.call_tool(READ, {}), timeout=3)
            assert after.structured_content["pending"] is False
        finally:
            finish.set()
            assert (await before).structured_content["pending"] is True
            followed = await follower
        assert followed == after
        assert await server.call_tool(READ, {}) == after

    asyncio.run(scenario())


@pytest.mark.parametrize("timeout", [False, True])
def test_cancelled_or_timed_out_leader_is_replaced_by_one_waiter(cache, timeout):
    async def scenario():
        requests = 0
        reading = asyncio.Event()
        deadline = asyncio.timeout(None) if timeout else None
        server = JurisyncServer("P1")

        @server.tool(name=READ, annotations=READ_ONLY)
        async def read(portal: str = PORTAL) -> dict[str, Any]:
            nonlocal requests
            requests += 1
            if requests == 1:
                reading.set()
                await asyncio.Future()
            await asyncio.sleep(0)
            return {"success": True}

        async def leader():
            if deadline is not None:
                async with deadline:
                    return await server.call_tool(READ, {})
            return await server.call_tool(READ, {})

        first = asyncio.create_task(leader())
        await reading.wait()
        followers = [asyncio.create_task(server.call_tool(READ, {})) for _ in range(4)]
        await asyncio.sleep(0)
        if deadline is not None:
            deadline.reschedule(asyncio.get_running_loop().time())
        else:
            first.cancel()
        with pytest.raises(TimeoutError if timeout else asyncio.CancelledError):
            await first
        results = await asyncio.gather(*followers)
        assert all(result == results[0] for result in results)
        assert requests == 2
        assert await server.call_tool(READ, {}) == results[0]

    asyncio.run(scenario())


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


@pytest.mark.parametrize(
    "name",
    ["jpe_get_counters", "jpe_list_intimacoes", "tucujuris_list_intimacoes", "stj_get_counters"],
)
def test_fixed_portal_reuses_only_complete_panels_until_a_sensitive_read(cache, name):
    server = JurisyncServer("fixture", fixed_portal=PORTAL)
    reads = 0

    @server.tool(name=name, annotations=READ_ONLY)
    def panel() -> dict[str, Any]:
        nonlocal reads
        reads += 1
        return {"success": True, "processesWithOpenVistaMayBePartial": reads == 1, "value": reads}

    @server.tool(name="fixture_read_documents", annotations=MAY_GIVE_CIENCIA)
    def documents() -> dict[str, Any]:
        return {"success": True}

    def value():
        return call(server, name=name).structured_content["value"]

    assert [value(), value(), value()] == [1, 2, 2]
    call(server, name="fixture_read_documents")
    assert value() == 3


def test_metrics_follow_real_dispatches_and_session_retry_without_double_counting(cache, monkeypatch, caplog):
    from types import SimpleNamespace

    from curl_cffi import requests

    from jurisync.core import throttle
    from jurisync.core.session_pool import SessionExpired

    caplog.set_level(logging.INFO, logger="jurisync.core.mcp")
    monkeypatch.setattr(logging.getLogger("jurisync.http"), "disabled", True)
    throttle.install()
    attempts = 0

    def send(session, **options):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise SessionExpired()
        return SimpleNamespace(status_code=200, url=URL, headers={})

    monkeypatch.setattr(requests.Session, "_request_once", send)
    pool = SessionPool(lambda _: requests.Session(), lambda *_: True, lambda s: s.close())

    def fetch(portal, regions, filters):
        def read(session):
            service.count_cache(False)
            session.get(URL)
            log_request("GET", URL, 200)
            service.count_cache(True)
            session.get(URL)
            return {"success": True}

        return pool.run(portal, read)

    server = server_for(fetch, name="esaj_list_intimacoes")
    for _ in range(3):
        call(server, name="esaj_list_intimacoes")
    records = [vars(r) for r in caplog.records if getattr(r, "event", None) == "call"]
    assert [r["portal_requests"] for r in records] == [3, 2, 0]
    assert [r["source"] for r in records] == ["live", "live", "cache"]
    assert [r["session_retries"] for r in records] == [1, 0, 0]
    assert [r["logins"] for r in records] == [2, 0, 0]
    assert [r["session_cache_hits"] for r in records] == [1, 1, 0]
    assert [r["session_cache_misses"] for r in records] == [2, 1, 0]
    assert service.usage.get() is None
