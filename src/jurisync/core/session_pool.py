"""Authenticated portal sessions kept in memory by a long-running MCP server.

Each key (portal) holds at most one session per tenant: a hosted server keeps each office's
login apart (``credentials.tenant()``), a local install has the single tenant "". Calls for the
same tenant and key are serialized because JSF/PHP view state is not safe to share concurrently.
A session idle longer than ``revalidate_after`` seconds is checked with
``refresh`` before reuse; a failed check or a failed call triggers a new login.

Waiting is bounded: a call gives up after ``JURISYNC_SESSION_WAIT_SECONDS`` waiting for the same office's call on the
portal, and after ``JURISYNC_LOGIN_WAIT_SECONDS`` waiting for a login slot, with ``SessionBusy`` instead of hanging.

Logins are the expensive, risky step: at most ``JURISYNC_MAX_LOGINS`` run at once in the process, and one at a time per
office and portal (in every pool), the budget below checked again once that turn is had. A refused login
makes no call wait: the next one tries the login again. Only wrong passwords and authenticator codes are counted
(``core.login_refusals``): a few of them lock the account at the court, so once the portal's budget is spent the pool
does not send those credentials again. Sessions unused for ``idle_ttl`` seconds are closed the next time the pool is
used.

A session belongs to the ``credentials.signature()`` it was made under: once the office's credentials change (the
operator's ``jurisync-hosted`` runs in another process), the session is closed. A refusal belongs to the signature of the
credentials that portal logs in with (``login_refusals.signature``): changing them starts the count again at once,
changing another portal's does not. A login that gets in starts it again too.
"""

import dataclasses
import logging
import os
import threading
import time
import weakref
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager

from jurisync.core import credentials, login_refusals, service

log = logging.getLogger(__name__)

DEFAULT_IDLE_TTL = 30 * 60
DEFAULT_MAX_LOGINS = 2
DEFAULT_SESSION_WAIT = 10 * 60
DEFAULT_LOGIN_WAIT = 5 * 60


class SessionExpired(RuntimeError):
    """Raised by a connector when the portal sent the session back to its login page.

    ``SessionPool.run`` answers it with one fresh login and a repeat of the call.
    """


# Why a login failed, the same words for every system. The first six mean the portal refused what was sent.
REFUSALS = (
    "credentials_refused",
    "password_expired",
    "otp_refused",
    "certificate_refused",
    "not_registered",
    "blocked",
)
REASONS = (*REFUSALS, "captcha", "code_required", "code_expired", "portal_unavailable", "login_missing", "unexpected")


class PortalNotAllowed(ValueError):
    """The account has no login configured for this portal (``SessionPool.only``); nothing was sent."""


class SessionBusy(RuntimeError):
    """The call waited too long for the office's session (another call holds it) or for a login slot; nothing was sent."""


class LoginFailed(RuntimeError):
    """A login that did not go through; ``reason`` is one of ``REASONS``."""

    reason = "unexpected"
    flow_error = False  # a Keycloak flow broke before anything was refused: one fresh login may follow
    # Set by the pool on a refusal it counted: whether these credentials spent the budget (the pool sends them no more
    # until they change or a login gets in); how many refusals in a row for this reason, or, once suspended, how many
    # wrong answers spent the budget (a refused authenticator login is two codes); and whether the budget is that of an account shared with other portals (the
    # PDPJ's national SSO).
    suspended = False
    refusals = 0
    shared_account = False

    def __init__(self, message: str = "", *, reason: str | None = None) -> None:
        super().__init__(message)
        if reason is not None:
            self.reason = reason


class MissingLogin(LoginFailed):
    """The account sets no login for this system (user, password, certificate or authenticator); nothing was sent."""

    reason = "login_missing"


class LoginRejected(LoginFailed):
    """Raised by a connector's login when the portal refused the credentials (wrong password, OTP or certificate).

    Network and page errors are not this. The pool never repeats it on its own within the call; the next call tries
    again unless the refusal spent the portal's budget (``core.login_refusals``). ``reason`` is one of ``REFUSALS``,
    or ``unexpected`` when the portal stopped the login for something none of them names (a profile to choose, an
    account action the connector never takes).

    The pool sets ``suspended`` and ``refusals`` on the error it lets through, so the caller can say why and what next.
    """

    reason = "credentials_refused"


class LoginDeferred(LoginRejected):
    """Nothing was sent: these same credentials spent the portal's budget of wrong answers. It carries the ``reason``
    of the last refusal, ``suspended`` (always True) and ``refusals``."""

    suspended = True


# The operator's one line per reason (setup and hosted checks).
EXPLANATIONS = {
    "credentials_refused": "o portal recusou o usuário ou a senha: confira o login configurado",
    "password_expired": "senha expirada: o advogado precisa trocar no portal",
    "otp_refused": "o código do autenticador foi recusado: confira a conta escolhida no QR (OTP_PROFILE_MATCH/INDEX)",
    "certificate_refused": "o portal recusou o certificado A1: confira o arquivo, o PIN e a validade",
    "not_registered": "o tribunal não tem cadastro para este certificado/CPF",
    "blocked": "a conta está bloqueada ou desativada no portal: o advogado precisa falar com o tribunal",
    "captcha": "o portal pediu um CAPTCHA que não foi resolvido",
    "code_required": "o portal enviou um código por e-mail: peça o código ao usuário e envie-o antes de repetir",
    "code_expired": "repita a leitura para iniciar outro login e receber um novo código por e-mail",
    "portal_unavailable": "o portal está fora do ar ou não respondeu: tente mais tarde",
    "login_missing": "falta configurar o login (usuário, senha, certificado ou autenticador)",
    "unexpected": "falha inesperada no login: veja a mensagem",
}


GATEWAY_ERRORS = (502, 503, 504)
# Too many requests: 429, and 430 on courts that answer their own block page (TRT1). The portal turned this server
# away for a while: not a refusal of the account, not a changed login flow.
RATE_LIMITED = (429, 430)


def require_up(response: object, name: str) -> None:
    """HTTP 502, 503 or 504 at a step of a login is the portal (or its SSO) down, and 429/430 the portal blocking
    this server for too many requests: not a refusal, not a changed flow."""
    status = getattr(response, "status_code", None)
    if status in RATE_LIMITED:
        raise LoginFailed(
            f"{name} is blocking this server for too many requests (HTTP {status}); try again later",
            reason="portal_unavailable",
        )
    if status in GATEWAY_ERRORS:
        raise LoginFailed(f"{name} is unavailable (HTTP {status}); try again later", reason="portal_unavailable")


def login_reason(error: BaseException) -> str:
    """The ``REASONS`` code of a failed login: the one the connector set, else what the exception type tells."""
    reason = getattr(error, "reason", None)
    if reason in REASONS:
        return reason
    from curl_cffi.requests import exceptions

    if isinstance(error, (exceptions.ConnectionError, exceptions.Timeout, ConnectionError, TimeoutError)):
        return "portal_unavailable"
    return "unexpected"


def _env_number(name, default, convert: Callable = float):
    try:
        return convert(os.environ.get(name) or default)
    except ValueError:
        return default


# ``on_login(portal, error, duration_ms)`` after every login a pool tries (hosted telemetry); error is None on success.
on_login = None


def _report_login(portal, error, began):
    if on_login is None:
        return
    try:
        on_login(portal, error, round((time.monotonic() - began) * 1000))
    except Exception:
        log.debug("login telemetry failed", exc_info=True)  # Telemetry never costs a login.


# Where every pool keeps what follows a refused login, by tenant and portal (portal keys are unique across systems).
# The hosted server replaces it with one kept in its store, which survives a restart.
refusals = login_refusals.Memory()
_refusals_guard = threading.Lock()


def _ledger(action, *args, failed=None):
    """A call on ``refusals`` that never costs a login: a store that cannot be read or written is logged, not raised,
    and the call answers ``failed``."""
    try:
        return getattr(refusals, action)(*args)
    except Exception:
        log.warning("the login refusal state could not be read or written (%s)", action, exc_info=True)
        return failed


def _suspend(portal: str, reason: str, counted: tuple[float, ...], shared: bool) -> LoginDeferred:
    # The account's last refusal may be another portal's that spent nothing (an expired password): what holds these
    # credentials back is a wrong answer.
    reason = reason if login_refusals.SPENDS.get(reason) else "credentials_refused"
    where = " on the SSO account this portal shares with others" if shared else ""
    error = LoginDeferred(
        f"{portal}: no new login was attempted: {len(counted)} wrong answers of these credentials were counted{where} "
        f"(last: {reason}) and attempts with them are suspended so the court does not lock the account; new "
        "credentials end it at once",
        reason=reason,
    )
    error.refusals, error.shared_account = len(counted), shared
    return error


def _legacy_rows(tenant: str, account: login_refusals.Account) -> list[tuple[str, login_refusals.Refusal, bool]]:
    """``(portal, row, same secret)`` of the rows kept under a portal of this account before the account's budget
    existed (the deploy): their wrong answers still count, while the portal's credentials are the same."""
    rows = []
    for owner, portal, refusal in _ledger("all") or ():
        if owner != tenant or refusal.sso or (other := login_refusals.account(portal)) is None:
            continue
        if other.key == account.key and _ledger("get", tenant, portal, login_refusals.signature(portal)) is not None:
            rows.append((portal, refusal, other.secret == account.secret))
    return rows


def _account_state(tenant: str, account: login_refusals.Account):
    """``(the account's state, the legacy rows of its portals, every wrong answer counted)``."""
    kept = _ledger("account", tenant, account.key)
    legacy = _legacy_rows(tenant, account)
    counted = (kept.counted if kept is not None else ()) + tuple(
        moment for _portal, row, _same in legacy for moment in row.counted
    )
    return kept, legacy, counted


_account_locks: dict[tuple[str, str], threading.Lock] = {}
_account_locks_guard = threading.Lock()


@contextmanager
def account_turn(portal: str, timeout: float) -> Iterator[None]:
    """One login at a time per SSO account of the office: two portals of one account checked at once would both find
    budget left and both send the same wrong password. Nothing to wait for on a portal that counts on its own."""
    account = login_refusals.account(portal)
    if account is None:
        yield
        return
    with _account_locks_guard:
        lock = _account_locks.setdefault((credentials.tenant(), account.key), threading.Lock())
    if not lock.acquire(timeout=timeout):
        raise SessionBusy(f"{portal}: another login of the same SSO account is running; try again in a few minutes")
    try:
        yield
    finally:
        lock.release()


def require_login_due(portal: str) -> bool:
    """Whether a refusal is kept for these credentials (the portal's own, or its SSO account's), or refuse the attempt
    when they spent the budget."""
    tenant, account = credentials.tenant(), login_refusals.account(portal)
    if account is not None:
        kept, legacy, counted = _account_state(tenant, account)
        refused = any(same for _portal, _row, same in legacy) or (
            kept is not None and _ledger("refused_secret", kept, account.secret, failed=False)
        )
        if refused and login_refusals.spent(counted, account.sso):
            rows = [row for _portal, row, _same in legacy] + ([kept] if kept is not None else [])
            raise _suspend(portal, max(rows, key=lambda row: row.refused_at).reason, counted, True)
        return kept is not None or bool(legacy)
    kept = _ledger("get", tenant, portal, login_refusals.signature(portal))
    if kept is not None and login_refusals.spent(kept.counted, portal):
        raise _suspend(portal, kept.reason, kept.counted, False)
    return kept is not None


def record_login_refusal(portal: str, error: LoginRejected, now: float, *, spends: int | None = None) -> None:
    """Keep what follows this refusal and tell the error whether these credentials are now suspended."""
    tenant, account = credentials.tenant(), login_refusals.account(portal)
    with _refusals_guard:
        if account is None:
            key = (tenant, portal, login_refusals.signature(portal))
            refusal = login_refusals.after(_ledger("get", *key), error.reason, now, spends=spends)
            if refusal is None or _ledger("put", *key, refusal, failed=False) is False:
                return
            error.suspended = login_refusals.spent(refusal.counted, portal)
        else:
            kept, legacy, counted = _account_state(tenant, account)
            if legacy:  # folded into the account's state
                last = max((row for _portal, row, _same in legacy), key=lambda row: row.refused_at)
                base = kept or login_refusals.Refusal(last.reason, last.count, last.refused_at)
                kept = dataclasses.replace(base, counted=counted)
            refusal = login_refusals.after(kept, error.reason, now, spends=spends)
            if refusal is None:
                return
            refusal = dataclasses.replace(refusal, sso=account.sso)
            # Only a wrong answer marks the secret as refused: an expired password, say, was the right one.
            wrong = login_refusals.login_spends(error.reason, spends) > 0
            if (
                _ledger("put_account", tenant, account.key, refusal, account.secret if wrong else None, failed=False)
                is False
            ):
                return
            for other, _row, _same in legacy:
                _ledger("clear", tenant, other)
            error.suspended = wrong and login_refusals.spent(refusal.counted, account.sso)
            error.shared_account = True
    error.refusals = len(refusal.counted) if error.suspended else refusal.count


def forget_refusals(portal: str) -> None:
    """Drop the current office's refusals of this portal, or of the SSO account its login uses: a login got in, or the
    operator decided to try now."""
    tenant, account = credentials.tenant(), login_refusals.account(portal)
    _ledger("clear", tenant, portal)
    if account is not None:
        for other, _row, _same in _legacy_rows(tenant, account):
            _ledger("clear", tenant, other)
        _ledger("clear_account", tenant, account.key)


def refused_logins() -> list[dict[str, str | int | bool]]:
    """Every refusal kept, for the operator: names, times, reasons and counts only. An SSO account shared by several
    portals is one row, under its SSO (``conta_sso``)."""
    return [
        {
            "escritorio": tenant,
            "portal": portal,
            "motivo": refusal.reason,
            "recusas": refusal.count,
            "recusado": int(refusal.refused_at),
            "respostas_erradas": len(refusal.counted),
            "cota": login_refusals.budget(portal).answers,
            "suspenso": login_refusals.spent(refusal.counted, portal),
            "conta_sso": bool(refusal.sso),
        }
        for tenant, portal, refusal in _ledger("all") or ()
    ]


class _Turn:
    __slots__ = ("lock", "__weakref__")

    def __init__(self) -> None:
        self.lock = threading.Lock()


_login_slots = None
_login_slots_guard = threading.Lock()
# One login at a time per (tenant, portal), across every pool: an attempt queued behind one the portal refuses sees
# that refusal before it sends anything. Apart from the pools' session locks, which a running call may hold.
_turns: weakref.WeakValueDictionary[tuple[str, str], _Turn] = weakref.WeakValueDictionary()


def login_slots() -> threading.BoundedSemaphore:
    """The process-wide bound on concurrent logins, shared by every pool."""
    global _login_slots
    with _login_slots_guard:
        if _login_slots is None:
            _login_slots = threading.BoundedSemaphore(
                max(1, _env_number("JURISYNC_MAX_LOGINS", DEFAULT_MAX_LOGINS, int))
            )
        return _login_slots


class SessionPool[S]:
    def __init__(
        self,
        login: Callable[[str], S],
        refresh: Callable[[str, S], S | None],
        close: Callable[[S], object],
        *,
        revalidate_after: float = 120,
        idle_ttl: float | None = DEFAULT_IDLE_TTL,
        session_wait: float | None = None,
        login_wait: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._login = login
        self._refresh = refresh
        self._close = close
        self._revalidate_after = revalidate_after
        self._idle_ttl = idle_ttl
        self._session_wait = session_wait
        self._login_wait = login_wait
        self._clock = clock
        self._wall_clock = wall_clock
        self._entries: dict[
            tuple[str, str], tuple[S, float, str]
        ] = {}  # key -> (session, last successful use; -inf after a failed call, credentials signature)
        self._used = {}  # key -> last use of any kind, for idle eviction
        self._locks = {}
        self._guard = threading.Lock()
        self._only = None  # the portals a local server offers; None logs in anywhere (hosted: the office decides)
        self._kept = set()  # (tenant, portal) whose session ``kept`` holds: no new login there while it does

    def _wait(self, configured, name, default):
        return configured if configured is not None else _env_number(name, default)

    def _lock(self, key):
        with self._guard:
            return self._locks.setdefault(key, threading.Lock())

    @contextmanager
    def _held(self, key, wait=True):
        """Hold the key's lock. Eviction may drop an idle lock between lookup and acquire: then take the new one.

        With ``wait`` the lock is awaited at most the session wait, then ``SessionBusy``; without, indefinitely.
        """
        deadline = time.monotonic() + self._wait(
            self._session_wait, "JURISYNC_SESSION_WAIT_SECONDS", DEFAULT_SESSION_WAIT
        )
        while True:
            lock = self._lock(key)
            if not wait:
                lock.acquire()
            elif not lock.acquire(timeout=max(0, deadline - time.monotonic())):
                raise SessionBusy(
                    f"{key[1]}: another call of this office on the portal is still running; try again in a few minutes"
                )
            with self._guard:
                current = self._locks.get(key) is lock
            if current:
                break
            lock.release()
        try:
            yield
        finally:
            lock.release()

    def _touch(self, key):
        with self._guard:
            self._used[key] = self._clock()

    def _discard(self, key):
        with self._guard:
            self._used.pop(key, None)
            entry = self._entries.pop(key, None)
        if entry is not None:
            try:
                self._close(entry[0])
            except Exception:
                log.debug("closing a stale session failed", exc_info=True)  # It must not block a fresh login.

    def _evict_idle(self, keep=None):
        """Close sessions unused for ``idle_ttl`` and drop their locks. A key whose lock is held is in use: skipped."""
        if self._idle_ttl is None:
            return
        now = self._clock()
        with self._guard:
            idle = [key for key, used in self._used.items() if key != keep and now - used > self._idle_ttl]
        for key in idle:
            with self._guard:
                lock = self._locks.get(key)
                if lock is None or not lock.acquire(blocking=False):
                    continue
            try:
                with self._guard:
                    still_idle = key in self._used and self._clock() - self._used[key] > self._idle_ttl
                if still_idle:
                    self._discard(key)
                    with self._guard:
                        self._locks.pop(key, None)
            finally:
                lock.release()

    def only(self, portals: Iterable[str]) -> None:
        """Refuse a login outside ``portals``: the account has no login configured there."""
        self._only = tuple(portals)

    def _require_login_allowed(self, key: tuple[str, str], portal: str) -> None:
        with self._guard:
            held = key in self._kept
        if held:
            raise LoginFailed(f"{portal}: the kept session is gone; no new login while it is kept")
        if self._only is not None and portal not in self._only:
            raise PortalNotAllowed(
                f"No login is configured for {portal} on this account; configured: {', '.join(self._only)}"
            )

    def _new_login(self, key: tuple[str, str], portal: str, login: Callable[[str], S] | None = None) -> S:
        self._require_login_allowed(key, portal)
        require_login_due(portal)  # credentials that spent the budget never queue for a turn
        with self._login_turn(portal):
            # Checked again with the turn held: an attempt queued meanwhile may have been refused.
            kept = require_login_due(portal)
            with self._counted(portal):
                try:
                    value = (login or self._login)(portal)
                except LoginRejected as error:
                    record_login_refusal(portal, error, self._wall_clock())
                    raise
            if kept:
                forget_refusals(portal)
            return value

    @contextmanager
    def _login_turn(self, portal: str) -> Iterator[None]:
        """This office's turn to log in to the portal (one at a time, in every pool), then the turn of its SSO account
        (``account_turn``), then a login slot of the process; ``SessionBusy`` when any is not had within the login
        wait."""
        wait = self._wait(self._login_wait, "JURISYNC_LOGIN_WAIT_SECONDS", DEFAULT_LOGIN_WAIT)
        deadline = time.monotonic() + wait
        key = (credentials.tenant(), portal)
        with _login_slots_guard:
            turn = _turns.get(key)
            if turn is None:
                turn = _Turn()
                _turns[key] = turn
        if not turn.lock.acquire(timeout=wait):
            raise SessionBusy(f"{portal}: another login of this office on the portal is still running; try again soon")
        try:
            with account_turn(portal, max(0, deadline - time.monotonic())):
                slots = login_slots()
                if not slots.acquire(timeout=max(0, deadline - time.monotonic())):
                    raise SessionBusy(
                        f"{portal}: every login slot of the server stayed busy; try again in a few minutes"
                    )
                try:
                    yield
                finally:
                    slots.release()
        finally:
            turn.lock.release()

    @contextmanager
    def _counted(self, portal: str) -> Iterator[None]:
        began = time.monotonic()
        try:
            service.count_login()
            yield
        except Exception as error:
            _report_login(portal, error, began)
            raise
        else:
            _report_login(portal, None, began)

    @contextmanager
    def _login_attempt(self, portal: str) -> Iterator[None]:
        with self._login_turn(portal), self._counted(portal):
            yield

    def complete_login(self, portal: str, finish: Callable[[], S]) -> None:
        """Keep a session authenticated by a second step. ``finish`` owns the challenge and its refusal accounting."""
        key = (credentials.tenant(), portal)
        signature = credentials.signature()
        with self._held(key):
            self._require_login_allowed(key, portal)
            with self._login_attempt(portal):
                value = finish()
                forget_refusals(portal)  # before the turn is released: a queued attempt sees the login that got in
            self._discard(key)
            self._entries[key] = (value, self._clock(), signature)
            self._touch(key)

    def fresh_login(self, portal: str, login: Callable[[str], S] | None = None) -> S:
        """A new login under the pool's rules (the budget of wrong answers, login slots) that the pool does not keep;
        the caller closes it."""
        return self._new_login((credentials.tenant(), portal), portal, login)

    def check(self, portal: str) -> None:
        """Prove the current credentials with a fresh login under the pool's rules; nothing is kept."""
        self._close(self.fresh_login(portal))

    def verify(self, portal: str, login: Callable[[str], S] | None = None) -> None:
        """A fresh login under the pool's rules, then the pool's own liveness check on it; nothing is kept. Raises
        ``LoginFailed`` when the login went through but the portal does not treat the session as logged in."""
        value = self.fresh_login(portal, login)
        try:
            if self._refresh(portal, value) is None:
                raise LoginFailed(f"{portal}: the login finished but the portal does not show a logged-in session")
        finally:
            self._close(value)

    @contextmanager
    def kept(self, portal: str, login: Callable[[str], S] | None = None) -> Iterator[None]:
        """``verify``, then that session serves the block's calls on the portal. While the block runs the pool makes
        no new login for this office and portal, whatever ``only`` says: a call that finds the session gone fails
        instead of sending the credentials (or a code) again. Other offices and portals log in as always. The session
        is closed at the end. For ``jurisync-smoke --read``, never for a running server."""
        value = self.fresh_login(portal, login)
        try:
            checked = self._refresh(portal, value)
            if checked is None:
                raise LoginFailed(f"{portal}: the login finished but the portal does not show a logged-in session")
        except BaseException:
            self._close(value)
            raise
        key = (credentials.tenant(), portal)
        with self._held(key):
            self._discard(key)
            self._entries[key] = (checked, self._clock(), credentials.signature())
            with self._guard:
                self._kept.add(key)
        self._touch(key)
        try:
            yield
        finally:
            with self._held(key):
                with self._guard:
                    self._kept.discard(key)
                self._discard(key)

    @contextmanager
    def session(self, portal: str) -> Iterator[S]:
        key = (credentials.tenant(), portal)
        signature = credentials.signature()
        self._evict_idle(keep=key)
        with self._held(key):
            self._touch(key)
            entry = self._entries.get(key)
            if entry is not None and entry[2] != signature:
                self._discard(key)
            elif entry is not None and self._clock() - entry[1] > self._revalidate_after:
                try:
                    value = self._refresh(portal, entry[0])
                except Exception:
                    log.debug("refreshing a pooled session failed; logging in again", exc_info=True)
                    value = None
                if value is None:
                    self._discard(key)
                else:
                    self._entries[key] = (value, self._clock(), signature)
            if key not in self._entries:
                self._entries[key] = (self._new_login(key, portal), self._clock(), signature)
            value = self._entries[key][0]
            try:
                yield value
            except ValueError:
                raise  # Refused input says nothing about the session: keep it as it was.
            except BaseException:
                # The failure may be an expired session: verify before next reuse.
                self._entries[key] = (value, float("-inf"), signature)
                raise
            finally:
                self._touch(key)
            self._entries[key] = (value, self._clock(), signature)

    def run[T](self, portal: str, read: Callable[[S], T]) -> T:
        """``read(session)`` on the pooled session; if it raises ``SessionExpired``, log in again once and repeat.

        Reads must be safe to repeat (every connector read is). A second expiry is reported to the caller, and
        ``LoginRejected`` always is: the call never sends refused credentials a second time.
        """
        for attempt in (1, 2):
            try:
                with self.session(portal) as session:
                    return read(session)
            except SessionExpired:
                self._drop(portal)
                if attempt == 2:
                    raise
                service.count_session_retry()
        raise AssertionError("unreachable")  # pragma: no cover

    def _drop(self, portal):
        key = (credentials.tenant(), portal)
        with self._held(key):
            self._discard(key)
        return key

    def forget(self, portal: str) -> None:
        """Drop the current tenant's login for this portal, e.g. after its credentials changed.

        This also drops the portal's own count of refused logins. The state of an SSO account several portals share
        stays: new credentials are another secret, sent at once.
        """
        key = self._drop(portal)
        _ledger("clear", *key)

    def snapshot(self) -> list[dict[str, str | int]]:
        """The open sessions of every tenant, for the operator: names, times and states only (``refused_logins`` lists the
        refused logins of every pool)."""
        now = self._clock()
        with self._guard:
            entries, used = dict(self._entries), dict(self._used)
        return [
            {
                "escritorio": tenant,
                "portal": portal,
                "sem_uso_ha_s": round(now - used.get((tenant, portal), now)),
                # After a failed call the next use checks the session first.
                "estado": "a verificar" if last_ok == float("-inf") else "ativa",
            }
            for (tenant, portal), (_value, last_ok, _signature) in entries.items()
        ]

    def close(self) -> None:
        with self._guard:
            keys = list(self._entries)
        for key in keys:
            with self._held(key, wait=False):
                self._discard(key)
