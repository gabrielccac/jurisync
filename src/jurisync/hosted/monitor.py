"""The operator's read-only API at ``/monitor``: what is up, the open sessions and the offices' activity.

Served only when the service has ``JURISYNC_MONITOR_TOKEN`` (systemd credential): every request carries it as a bearer
token. It is the operator's, never an office's, and answers with names, states, counts and times: no credential, cookie,
token, argument, result or process number is stored or returned.

    GET /monitor/status                                     the process, the systems and the totals
    GET /monitor/portals                                    each portal: reachable now, last logins, last calls
    GET /monitor/sessions                                   portal sessions and refused logins; signed-in users
    GET /monitor/calls?office=&connector=&portal=&errors=1&limit=   the latest tool calls
    GET /monitor/usage?hours=24&office=                     calls, errors and durations per office, system, portal and tool

Reachability is an anonymous GET of each served portal's entry page every ``JURISYNC_PROBE_SECONDS`` (600; 0 turns it
off): no login, no redirect followed. A portal that answers may still refuse a login: ``logins_24h`` tells that part.
"""

import asyncio
import contextlib
import hmac
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict, cast

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from jurisync import portals, registry
from jurisync.core import credentials, session_pool
from jurisync.core.http import impersonate_for
from jurisync.hosted import access
from jurisync.hosted.store import Store
from jurisync.hosted.throttle import Throttle, request_address
from jurisync.hosted.vault import Vault

if TYPE_CHECKING:
    from curl_cffi.requests.impersonate import BrowserTypeLiteral

log = logging.getLogger(__name__)

TOKEN = "JURISYNC_MONITOR_TOKEN"
PROBE_SECONDS = 600
PROBE_TIMEOUT = 15
PROBE_WORKERS = 4
MAX_CALLS = 500
MAX_HOURS = 24 * 90
LOGIN_HOURS = 24
UP, REFUSING, DOWN, UNKNOWN = "no ar", "recusando", "fora do ar", "não verificado"
NO_STORE = {"Cache-Control": "no-store"}


def probe_state(status: int | None) -> str:
    """``status`` is the HTTP status of the portal's address, None when it did not answer."""
    if status is None or status >= 500:
        return DOWN
    # A WAF answers 403/429 (TRT1: 430) to an address it does not like; the login may still go through (or not).
    return REFUSING if status in (403, 429, 430) else UP


def entries(config: portals.Portal) -> list[str]:
    """The addresses to try, in order: TRF1's edge closes the connection on every path but the application's."""
    paths = [config.root, "/"]
    if config.system == "pje":
        paths.insert(0, f"{config.root}login.seam")
    return [f"https://{config.host}{path}" for path in dict.fromkeys(paths)]


def fetch(url: str, impersonate: str | None) -> int | None:
    """The HTTP status of ``url``, None when nothing answered."""
    from curl_cffi import requests

    try:
        return requests.get(
            url,
            impersonate=cast("BrowserTypeLiteral | None", impersonate),
            allow_redirects=False,
            timeout=PROBE_TIMEOUT,
        ).status_code
    except Exception:  # noqa: BLE001 - a probe: any failure means nothing answered
        return None


def percentile(ordered: Sequence[int], share: float) -> int | None:
    return ordered[min(len(ordered) - 1, int(len(ordered) * share))] if ordered else None


def rolled(groups: Iterable[Mapping[str, Any]], *columns: str) -> list[dict[str, Any]]:
    """``Store.call_groups`` rows added up per distinct value of ``columns`` (none: all of them in one row), most calls
    first. A group whose columns are all empty is left out. ``ocupadas``: calls refused as busy, never started."""
    found = {}
    for group in groups:
        key = tuple(group[column] for column in columns)
        if columns and not any(key):
            continue
        kept = found.setdefault(key, {"chamadas": 0, "erros": 0, "ocupadas": 0, "ultima": 0, "durations": []})
        kept["chamadas"] += group["chamadas"]
        kept["erros"] += group["erros"]
        kept["ocupadas"] += group["ocupadas"]
        kept["ultima"] = max(kept["ultima"], group["ultima"])
        kept["durations"].append(group["durations"])
    listed = []
    for key, kept in found.items():
        durations = sorted(spent for part in kept["durations"] for spent in part)
        listed.append(
            {
                **dict(zip(columns, key, strict=True)),
                "chamadas": kept["chamadas"],
                "erros": kept["erros"],
                "ocupadas": kept["ocupadas"],
                "mediana_ms": percentile(durations, 0.5),
                "p95_ms": percentile(durations, 0.95),
                "ultima": kept["ultima"],
            }
        )
    return sorted(listed, key=lambda item: -item["chamadas"])


def number(request: Request, name: str, default: int, highest: int) -> int:
    try:
        value = int(request.query_params.get(name) or default)
    except ValueError:
        value = default
    return max(1, min(value, highest))


class _Reachability(TypedDict):
    estado: str
    http: NotRequired[int | None]
    ms: NotRequired[int]
    verificado: NotRequired[int]


class Monitor:
    def __init__(
        self,
        store: Store,
        vault: Vault | None,
        connectors: Iterable[str],
        base_url: str,
        offered_portals: Callable[[str], Iterable[str] | None],
        *,
        offices: access.OfficeCache | None = None,
        get: Callable[[str, str | None], int | None] = fetch,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.vault = vault
        # Reports that only query SQLite can run without a vault.
        self._offices = offices or access.OfficeCache(cast(Vault, vault))
        self.connectors = tuple(connectors)
        self.base_url = base_url
        self._offered = offered_portals
        self._get = get
        self._clock = clock
        self.started = int(clock())
        self.reach = {}  # portal key -> {"status", "em", "ms"}
        self._failures = Throttle()

    # What the offices have

    def portals_served(self) -> dict[str, list[str]]:
        """portal key -> offices with a login for it, as the server offers them now."""
        served = {}
        for office in self.store.tenants():
            if office["mode"] != "hosted":
                continue
            with self._offices.scope(office):
                for name in self.connectors:
                    if name in office["connectors"]:
                        for key in self._offered(name) or ():
                            served.setdefault(key, []).append(office["id"])
        return served

    # Reachability

    def probe(self) -> None:
        def one(key):
            config, status = portals.get(key), None
            for url in entries(config):
                began = time.monotonic()
                answered = self._get(url, impersonate_for(config))
                elapsed = round((time.monotonic() - began) * 1000)
                status = status if answered is None else answered
                if probe_state(answered) == UP:
                    break
            return key, {"status": status, "em": int(self._clock()), "ms": elapsed}

        with ThreadPoolExecutor(PROBE_WORKERS) as workers:
            self.reach = dict(workers.map(one, sorted(self.portals_served())))

    async def watch(self, seconds: float) -> None:
        while True:
            try:
                await asyncio.to_thread(self.probe)
            except Exception:
                log.exception("portal probe failed")
            await asyncio.sleep(seconds)

    def reachable(self, key: str) -> _Reachability:
        seen = self.reach.get(key)
        if seen is None:
            return {"estado": UNKNOWN}
        return {
            "estado": probe_state(seen["status"]),
            "http": seen["status"],
            "ms": seen["ms"],
            "verificado": seen["em"],
        }

    def record_login(self, portal: str, error: BaseException | None, duration_ms: int) -> None:
        """``session_pool.on_login``: one row per login tried, with the reason when it failed."""
        reason = session_pool.login_reason(error) if error is not None else ""
        self.store.log_login(credentials.tenant(), portal, reason, duration_ms)

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """Record logins, keep the refused ones and the paced court hosts' state in the store and watch the portals
        while the app runs."""
        async with contextlib.AsyncExitStack() as stack:
            stack.enter_context(access.stored_throttle(self.store))
            if self.vault is not None:
                stack.enter_context(access.stored_refusals(self.store, self.vault))
            async with self._running():
                yield

    @contextlib.asynccontextmanager
    async def _running(self):
        session_pool.on_login = self.record_login
        seconds = int(session_pool._env_number("JURISYNC_PROBE_SECONDS", PROBE_SECONDS, int))
        watcher = asyncio.create_task(self.watch(seconds)) if seconds > 0 and self.enabled() else None
        try:
            yield
        finally:
            if session_pool.on_login == self.record_login:
                session_pool.on_login = None
            if watcher is not None:
                watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watcher

    # Sessions

    def portal_sessions(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """``(open sessions, refused logins)``. A refused login says why, how many times in a row, the wrong answers
        counted against the portal's budget (``respostas_erradas`` of ``cota``) and whether the server stopped sending
        those credentials (``suspenso``) until they change or a login gets in."""
        sessions = []
        for name in self.connectors:
            if name not in registry.CONNECTORS:
                continue
            pool = registry.CONNECTORS[name].pool()
            if pool is not None:
                sessions += [{"sistema": name, **row} for row in pool.snapshot()]
        refused = [
            {"sistema": portals.PORTALS[row["portal"]].system if row["portal"] in portals.PORTALS else "", **row}
            for row in session_pool.refused_logins()
        ]
        return sessions, refused

    # Answers

    def status(self) -> dict[str, Any]:
        served, (sessions, refused) = self.portals_served(), self.portal_sessions()
        states = [self.reachable(key)["estado"] for key in served]
        offices = self.store.tenants()
        since = self._clock() - 24 * 3600
        # Counted by SQLite: the rows of a busy day never come into this process.
        groups = self.store.call_groups(since)
        recent = rolled(groups)
        by_system = {row.pop("connector"): row for row in rolled(groups, "connector")}
        systems = []
        for name in self.connectors:
            keys = [key for key in served if portals.get(key).system == name]
            systems.append(
                {
                    "sistema": name,
                    "nome": registry.label(name),
                    "escritorios": sum(name in office["connectors"] for office in offices),
                    "portais": len(keys),
                    "portais_no_ar": sum(self.reachable(key)["estado"] == UP for key in keys),
                    "sessoes_abertas": sum(row["sistema"] == name for row in sessions),
                    "ultimas_24h": by_system.get(name),
                }
            )
        return {
            "ok": True,
            "endereco": self.base_url,
            "iniciado": self.started,
            "no_ar_ha_s": int(self._clock()) - self.started,
            "escritorios": {
                "no_servidor": sum(office["mode"] == "hosted" for office in offices),
                "so_local": sum(office["mode"] == "local" for office in offices),
            },
            "usuarios_conectados": len({row["usuario"] for row in self.store.signed_in()}),
            "portais": {"total": len(served), **{state: states.count(state) for state in sorted(set(states))}},
            "sessoes_abertas": len(sessions),
            "logins_suspensos": sum(row["suspenso"] for row in refused),
            "chamadas_24h": recent[0] if recent else None,
            "sistemas": systems,
        }

    def portal_list(self) -> dict[str, list[dict[str, Any]]]:
        calls = {
            (row["portal"], row["tenant"]): {"em": row["at"], "ferramenta": row["tool"], "ok": bool(row["ok"])}
            for row in self.store.last_portal_calls()
        }
        logins = {}
        for row in self.store.logins_since(self._clock() - LOGIN_HOURS * 3600):
            logins.setdefault(row["portal"], []).append(row)
        checks = {office["id"]: self.store.checks(office["id"]) for office in self.store.tenants()}
        answer = []
        for key, offices in sorted(self.portals_served().items()):
            config = portals.get(key)
            tried = logins.get(key, [])
            answer.append(
                {
                    "portal": key,
                    "sistema": config.system,
                    "host": config.host,
                    "acesso": self.reachable(key),
                    "logins_24h": {
                        "ok": sum(not row["reason"] for row in tried),
                        "falhas": sum(bool(row["reason"]) for row in tried),
                        "motivos": sorted({row["reason"] for row in tried if row["reason"]}),
                    },
                    "escritorios": [
                        {
                            "escritorio": office,
                            "ultimo_teste": self._check(checks[office].get(key)),
                            "ultima_chamada": calls.get((key, office)),
                        }
                        for office in offices
                    ],
                }
            )
        return {"portais": answer}

    @staticmethod
    def _check(row):
        return None if row is None else {"em": row["at"], "ok": bool(row["ok"])}

    def sessions(self) -> dict[str, list[dict[str, Any]]]:
        active, refused = self.portal_sessions()
        return {"portais": active, "logins_recusados": refused, "usuarios": self.store.signed_in()}

    def calls(self, request: Request) -> dict[str, list[dict[str, Any]]]:
        wanted = {name: request.query_params.get(name) or "" for name in ("office", "connector", "portal")}
        rows = self.store.recent_calls(
            tenant=wanted["office"],
            connector=wanted["connector"],
            portal=wanted["portal"],
            errors=request.query_params.get("errors") == "1",
            limit=number(request, "limit", 100, MAX_CALLS),
        )
        return {"chamadas": rows}

    def usage(self, request: Request) -> dict[str, Any]:
        hours = number(request, "hours", 24, MAX_HOURS)
        since = self._clock() - hours * 3600
        office = request.query_params.get("office") or ""
        groups = self.store.call_groups(since, office)
        total = rolled(groups)
        return {
            "horas": hours,
            "total": total[0] if total else None,
            "por_escritorio": rolled(groups, "tenant"),
            "por_sistema": rolled(groups, "tenant", "connector"),
            "por_portal": rolled([group for group in groups if group["portal"]], "tenant", "portal"),
            "por_ferramenta": rolled(groups, "tool"),
            "por_usuario": rolled(groups, "tenant", "user"),
            "erros": self.store.call_errors(since, office),
            "logins": self.store.login_results(since, office),
        }

    # HTTP

    @staticmethod
    def enabled() -> bool:
        return bool(credentials.machine(TOKEN).strip())

    def _guarded(self, answer):
        async def endpoint(request):
            expected = credentials.machine(TOKEN).strip()
            address = request_address(request)
            if not expected:
                return JSONResponse({"error": "not_found"}, status_code=404)
            if self._failures.blocked(address):
                return JSONResponse({"error": "too_many_requests"}, status_code=429, headers=NO_STORE)
            scheme, _, given = request.headers.get("authorization", "").partition(" ")
            if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(), expected.encode()):
                self._failures.fail(address)
                return JSONResponse(
                    {"error": "invalid_token"}, status_code=401, headers={**NO_STORE, "WWW-Authenticate": "Bearer"}
                )
            # Off the event loop: the store, the vault and the pools are synchronous.
            return JSONResponse(await asyncio.to_thread(answer, request), headers=NO_STORE)

        return endpoint

    def routes(self) -> list[Route]:
        answers = {
            "status": lambda _request: self.status(),
            "portals": lambda _request: self.portal_list(),
            "sessions": lambda _request: self.sessions(),
            "calls": self.calls,
            "usage": self.usage,
        }
        return [
            Route(f"/monitor/{name}", endpoint=self._guarded(answer), methods=["GET"])
            for name, answer in answers.items()
        ]
