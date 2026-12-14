"""Pace the requests of the whole process to the court hosts that block an address for too many of them.

Every office of the hosted server goes out by the same address, so a court's WAF counts all of them together: TRT1 blocked
it (HTTP 430, "Muitas Requisições") after one office's hour of reads, for up to three days, and warned that doing it
again may block it for good. A host configured here (``configure``; ``jurisync.portals.THROTTLES`` names them) is
reached under four rules, for every office and thread of the process:

* one request at a time;
* at least ``min_interval`` seconds from the end of one request to the start of the next;
* at most ``hourly_budget`` requests in any hour: past it the call fails at once, saying when it can read again,
  instead of sending;
* an answer in ``block_statuses`` (429/430) starts a cooldown of ``cooldown_hours``: no request goes to the host until
  it ends, and every call fails at once saying why and until when. The operator sets and clears it with
  ``jurisync-hosted portal throttle``.

The hook is the one place every request of the HTTP library passes (``curl_cffi.requests.Session.request``, also under
its module-level ``get``/``post``): PJe logins and reads, the JTe public consulta and the monitor's probes of the same
host are all paced, and a host nobody configured goes straight through. A redirect curl follows by itself is not seen
(the connectors follow them by hand, ``core.http.follow_redirects``), but a block answered at its end still is.

The requests sent and the cooldowns live in ``pacer.state``: in memory by default, in the hosted store on the server
(``hosted.access.stored_throttle``), so a cooldown survives a restart and the server and the operator's CLI share it. A
state that cannot be read never lets a request through that the process itself saw blocked.
"""

import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, Protocol
from urllib.parse import urljoin, urlsplit

from jurisync.core import service
from jurisync.core.errors import PortalUnavailable
from jurisync.core.session_pool import LoginFailed, SessionBusy

log = logging.getLogger(__name__)

HOUR = 3600.0
# Courts are in Brasília time, which has had no daylight saving since 2019.
BRASILIA = timezone(timedelta(hours=-3))


@dataclass(frozen=True)
class Throttle:
    """How the process reaches one host. ``max_wait``: the longest a request waits for its turn before giving up."""

    min_interval: float = 1.0
    hourly_budget: int = 300
    cooldown_hours: float = 72.0
    max_wait: float = 120.0
    block_statuses: tuple[int, ...] = (429, 430)


@dataclass(frozen=True)
class Cooldown:
    """No request goes to the host before ``until`` (wall time). ``status`` is the HTTP status that started it, 0 when
    the operator set it."""

    until: float
    since: float
    status: int = 0


class State(Protocol):
    def cooldown(self, host: str) -> Cooldown | None: ...
    def set_cooldown(self, host: str, cooldown: Cooldown | None) -> None: ...
    def record(self, host: str, at: float) -> None: ...
    def sent(self, host: str, since: float) -> list[float]: ...


class Memory:
    """The state of one process (local installs, tests)."""

    def __init__(self) -> None:
        self._cooldowns: dict[str, Cooldown] = {}
        self._sent: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def cooldown(self, host: str) -> Cooldown | None:
        with self._lock:
            return self._cooldowns.get(host)

    def set_cooldown(self, host: str, cooldown: Cooldown | None) -> None:
        with self._lock:
            if cooldown is None:
                self._cooldowns.pop(host, None)
            else:
                self._cooldowns[host] = cooldown

    def record(self, host: str, at: float) -> None:
        with self._lock:
            sent = self._sent.setdefault(host, deque())
            sent.append(at)
            while sent and sent[0] < at - HOUR:
                sent.popleft()

    def sent(self, host: str, since: float) -> list[float]:
        with self._lock:
            return sorted(moment for moment in self._sent.get(host, ()) if moment > since)


def when(moment: float) -> str:
    """An instant in Brasília time, ISO (``2026-12-15T14:00:00-03:00``)."""
    return datetime.fromtimestamp(moment, BRASILIA).isoformat(timespec="seconds")


def parse_when(text: str) -> float:
    """An ISO instant (``2026-12-15T14:00:00-03:00``); one without an offset is taken in Brasília time."""
    moment = datetime.fromisoformat(text.strip())
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=BRASILIA)
    return moment.astimezone(UTC).timestamp()


class PortalPaced(PortalUnavailable, LoginFailed):
    """Nothing was sent: the server paces this court (its hour's budget is spent, or it is in a cooldown after the
    court blocked the server). A tool error ``portal_unavailable`` with the time it can read again; in a login, a
    ``LoginFailed`` whose reason is ``portal_unavailable``, never counted as a refused login."""

    reason = "portal_unavailable"

    def __init__(self, message: str, *, next_step: str, retryable: bool, until: float) -> None:
        super().__init__(message, next_step=next_step, retryable=retryable)
        self.until = until


@dataclass(frozen=True)
class _Host:
    settings: Throttle
    label: str


class Pacer:
    def __init__(
        self,
        state: State | None = None,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.state: State = state if state is not None else Memory()
        self.clock = clock
        self.sleep = sleep
        self._hosts: dict[str, _Host] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._last_end: dict[str, float] = {}
        # Cooldowns this process started or read: the answer when the state cannot be read.
        self._seen: dict[str, Cooldown] = {}
        self._guard = threading.Lock()

    def configure(self, host: str, settings: Throttle, label: str = "") -> None:
        host = host.lower()
        with self._guard:
            self._hosts[host] = _Host(settings, label or host)
            self._locks.setdefault(host, threading.Lock())

    def hosts(self) -> dict[str, tuple[Throttle, str]]:
        with self._guard:
            return {host: (found.settings, found.label) for host, found in self._hosts.items()}

    def throttled(self, host: str | None) -> bool:
        return (host or "").lower() in self._hosts

    # The state never costs a check: one that cannot be read answers with what this process saw.

    def cooldown(self, host: str) -> Cooldown | None:
        """The host's cooldown in force now, or None."""
        try:
            found = self.state.cooldown(host)
        except Exception:
            log.warning("the cooldown of %s could not be read; using this process's", host, exc_info=True)
            found = self._seen.get(host)
        else:
            if found is None:
                self._seen.pop(host, None)
            else:
                self._seen[host] = found
        return found if found is not None and found.until > self.clock() else None

    def set_cooldown(self, host: str, cooldown: Cooldown | None) -> None:
        host = host.lower()
        if cooldown is None:
            self._seen.pop(host, None)
        else:
            self._seen[host] = cooldown
        self.state.set_cooldown(host, cooldown)

    def sent(self, host: str, since: float) -> list[float]:
        try:
            return self.state.sent(host, since)
        except Exception:
            log.warning("the requests sent to %s could not be read", host, exc_info=True)
            return []

    def _record(self, host: str, at: float) -> None:
        try:
            self.state.record(host, at)
        except Exception:
            log.warning("a request to %s could not be recorded", host, exc_info=True)

    def _refuse_in_cooldown(self, host: str, found: _Host) -> None:
        cooldown = self.cooldown(host)
        if cooldown is None:
            return
        label = found.label
        if cooldown.status:
            message = (
                f"{label} bloqueou o acesso automatizado deste servidor (HTTP {cooldown.status}) em "
                f"{when(cooldown.since)}; o servidor não acessa este tribunal até {when(cooldown.until)} para não "
                "reincidir"
            )
        else:
            message = (
                f"o suporte suspendeu o acesso deste servidor ao {label} até {when(cooldown.until)} para o tribunal "
                "não bloquear o servidor"
            )
        raise PortalPaced(
            message + "; nada foi enviado.",
            next_step=(
                f"não repita antes de {when(cooldown.until)}; avise o usuário que o {label} não pode ser lido por este "
                "servidor até lá e que os demais tribunais seguem normais."
            ),
            retryable=False,
            until=cooldown.until,
        )

    def _refuse_over_budget(self, host: str, found: _Host, now: float) -> None:
        budget = found.settings.hourly_budget
        sent = self.sent(host, now - HOUR)
        if len(sent) < budget:
            return
        free = sent[len(sent) - budget] + HOUR
        label = found.label
        raise PortalPaced(
            f"o servidor limita o acesso ao {label} a {budget} requisições por hora para o tribunal não bloqueá-lo, e "
            f"o limite desta hora acabou; volta a ler a partir de {when(free)}. Nada foi enviado.",
            next_step=(
                f"não repita antes de {when(free)}; avise o usuário que o servidor dosa o acesso a este tribunal e "
                "priorize as leituras que importam."
            ),
            retryable=True,
            until=free,
        )

    @contextmanager
    def turn(self, host: str | None) -> Iterator[None]:
        """The host's turn to send one request: refused when it is cooling down or its hour's budget is spent, else
        one at a time, ``min_interval`` after the last one ended. The answer goes to ``answered`` inside the block, so
        a block starts the cooldown before the next request has its turn. A host not configured goes straight
        through."""
        host = (host or "").lower()
        found = self._hosts.get(host)
        if found is None:
            yield
            return
        settings = found.settings
        self._refuse_in_cooldown(host, found)
        lock = self._locks[host]
        if not lock.acquire(timeout=settings.max_wait):
            raise SessionBusy(
                f"{found.label}: outras chamadas do servidor ainda aguardam a vez neste tribunal, que recebe uma "
                "requisição por vez; nada foi enviado"
            )
        try:
            self._refuse_in_cooldown(host, found)  # a block may have come while this request waited
            self._refuse_over_budget(host, found, self.clock())
            last = self._last_end.get(host)
            if last is not None and (wait := last + settings.min_interval - self.clock()) > 0:
                self.sleep(wait)
            self._record(host, self.clock())
            yield
        finally:
            self._last_end[host] = self.clock()
            lock.release()

    def answered(self, host: str | None, status: object) -> None:
        """An answer of the host: a status in its ``block_statuses`` starts the cooldown and raises ``PortalPaced``."""
        host = (host or "").lower()
        found = self._hosts.get(host)
        if found is None or not isinstance(status, int) or status not in found.settings.block_statuses:
            return
        now = self.clock()
        cooldown = Cooldown(now + found.settings.cooldown_hours * HOUR, now, status)
        log.warning("%s answered HTTP %s: no request goes there until %s", host, status, when(cooldown.until))
        try:
            self.set_cooldown(host, cooldown)
        except Exception:
            log.warning("the cooldown of %s could not be stored; kept in this process", host, exc_info=True)
        self._refuse_in_cooldown(host, found)

    def status(self, host: str) -> dict[str, Any]:
        """What the operator sees of one host: its settings, the cooldown kept (even when over) and the requests of
        the last hour."""
        host = host.lower()
        found = self._hosts.get(host)
        try:
            cooldown = self.state.cooldown(host)
        except Exception:
            log.warning("the cooldown of %s could not be read", host, exc_info=True)
            cooldown = self._seen.get(host)
        return {
            "host": host,
            "label": found.label if found else host,
            "settings": found.settings if found else None,
            "cooldown": cooldown,
            "active": cooldown is not None and cooldown.until > self.clock(),
            "last_hour": len(self.sent(host, self.clock() - HOUR)),
        }


# The process's pacer: the hosts come from ``jurisync.portals`` and the state from the hosted store when it serves.
pacer = Pacer()


def configure(host: str, settings: Throttle, label: str = "") -> None:
    """Pace every request of the process to ``host`` (installs the hook on first use)."""
    pacer.configure(host, settings, label)
    install()


def _host_of(session: Any, url: Any) -> str:
    text = url.decode() if isinstance(url, bytes) else str(url or "")
    base = getattr(session, "base_url", None)
    if base and not urlsplit(text).hostname:
        text = urljoin(base, text)
    return (urlsplit(text).hostname or "").lower()


_installed = False
_install_lock = threading.Lock()


def install() -> None:
    """Route every ``curl_cffi`` request through ``pacer``; idempotent."""
    global _installed
    with _install_lock:
        if _installed:
            return
        from curl_cffi.requests import Session

        original = Session.request

        def dispatch(self: Any, method: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
            response = None
            try:
                response = original(self, method, url, *args, **kwargs)
                return response
            finally:
                service.count_request(
                    getattr(response, "status_code", None),
                    transport=True,
                    redirects=getattr(response, "redirect_count", 0),
                )

        def request(self: Any, method: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
            host = _host_of(self, url)
            if not pacer.throttled(host):
                return dispatch(self, method, url, *args, **kwargs)
            with pacer.turn(host):
                response = dispatch(self, method, url, *args, **kwargs)
                status = getattr(response, "status_code", None)
                landed = (urlsplit(str(getattr(response, "url", "") or "")).hostname or "").lower()
                if landed and landed != host:
                    pacer.answered(landed, status)  # curl followed a redirect to another paced host
                pacer.answered(host, status)
                return response

        request.__wrapped__ = original  # type: ignore[attr-defined]
        Session.request = request  # type: ignore[method-assign]
        _installed = True
