import threading
import time

import pytest

from jurisync.core import credentials, session_pool
from jurisync.core.session_pool import LoginDeferred, LoginRejected, SessionPool


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Portal:
    """A fake portal: counts logins per tenant and rejects the ones listed in ``rejecting``."""

    def __init__(self, **options):
        self.clock, self.logins, self.closed, self.rejecting = Clock(), [], [], set()
        self.wall = Clock()
        self.wall.now = time.mktime((2026, 11, 9, 14, 5, 0, 0, 0, -1))
        self.pool = SessionPool(
            self.login,
            lambda portal, value: value,
            self.closed.append,
            clock=self.clock,
            wall_clock=self.wall,
            **options,
        )

    def login(self, portal):
        self.logins.append((credentials.tenant(), portal))
        if portal in self.rejecting:
            raise LoginRejected("wrong password")
        return f"{credentials.tenant()}/{portal}/{len(self.logins)}"

    def use(self, portal):
        with self.pool.session(portal) as session:
            return session


@pytest.fixture(autouse=True)
def fresh_login_slots(monkeypatch):
    monkeypatch.setattr(session_pool, "_login_slots", None)
    monkeypatch.delenv("JURISYNC_MAX_LOGINS", raising=False)


def test_refused_credentials_are_not_sent_again_before_the_wait_is_over():
    portal = Portal()
    portal.rejecting.add("trf1-1g")
    with pytest.raises(LoginRejected, match="wrong password"):
        portal.use("trf1-1g")
    portal.rejecting.clear()
    portal.wall.now += 119
    with pytest.raises(
        LoginDeferred, match=r"no new login was attempted: the portal refused this login at 14:05 "
    ) as held:
        portal.use("trf1-1g")
    assert "due in 1 s" in str(held.value)
    assert portal.logins == [("", "trf1-1g")]
    assert portal.use("trf5-1g") == "/trf5-1g/2"  # another portal does not wait
    portal.wall.now += 2
    assert portal.use("trf1-1g") == "/trf1-1g/3"  # the wait is over: a real login, with nobody telling the pool


def test_run_never_repeats_a_rejected_login():
    portal = Portal()
    portal.rejecting.add("tjsp")
    with pytest.raises(LoginRejected):
        portal.pool.run("tjsp", lambda session: session)
    assert len(portal.logins) == 1


def test_forget_ends_the_wait():
    portal = Portal()
    portal.rejecting.add("trf1-1g")
    with pytest.raises(LoginRejected):
        portal.use("trf1-1g")
    portal.rejecting.clear()
    portal.pool.forget("trf1-1g")
    assert portal.use("trf1-1g") == "/trf1-1g/2"


def test_other_login_errors_do_not_start_a_wait():
    attempts = []

    def login(portal):
        attempts.append(portal)
        if len(attempts) == 1:
            raise RuntimeError("portal offline")
        return "session"

    pool = SessionPool(login, lambda portal, value: value, lambda value: None)
    with pytest.raises(RuntimeError), pool.session("jfsc"):
        pass
    with pool.session("jfsc") as session:
        assert session == "session"


def test_two_tenants_on_one_portal_are_independent():
    portal = Portal()
    portal.rejecting.add("trf1-1g")
    with credentials.scope("office-a"), pytest.raises(LoginRejected):
        portal.use("trf1-1g")
    portal.rejecting.clear()
    with credentials.scope("office-b"):
        assert portal.use("trf1-1g") == "office-b/trf1-1g/2"
        assert portal.use("trf1-1g") == "office-b/trf1-1g/2"
    with credentials.scope("office-a"), pytest.raises(LoginRejected, match="no new login"):
        portal.use("trf1-1g")
    with credentials.scope("office-b"):
        portal.pool.forget("trf1-1g")  # one office changing its credentials does not unblock the other
    with credentials.scope("office-a"), pytest.raises(LoginRejected):
        portal.use("trf1-1g")
    assert portal.closed == ["office-b/trf1-1g/2"]


def test_logins_are_bounded_across_pools_but_calls_are_not(monkeypatch):
    monkeypatch.setenv("JURISYNC_MAX_LOGINS", "2")
    active, peaks, calls = [], [], []
    gate = threading.Lock()

    def login(portal):
        with gate:
            active.append(portal)
            peaks.append(len(active))
        time.sleep(0.03)
        with gate:
            active.remove(portal)
        return portal

    pools = [SessionPool(login, lambda portal, value: value, lambda value: None) for _ in range(2)]
    barrier = threading.Barrier(6)

    def work(pool, portal):
        with pool.session(portal):
            calls.append(portal)
            barrier.wait(timeout=5)  # all six tool bodies run together: the bound is on logins only

    threads = [threading.Thread(target=work, args=(pools[n % 2], f"portal-{n}")) for n in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert len(calls) == 6
    assert max(peaks) == 2


def test_idle_sessions_are_closed_with_their_locks_when_the_pool_is_used():
    portal = Portal(idle_ttl=1800)
    portal.use("trf1-1g")
    portal.clock.now += 1000
    portal.use("trf5-1g")
    portal.clock.now += 1000
    portal.use("tjpe-1g")
    assert portal.closed == ["/trf1-1g/1"]
    assert set(portal.pool._locks) == {("", "trf5-1g"), ("", "tjpe-1g")}
    assert portal.use("trf1-1g") == "/trf1-1g/4"


def test_a_session_in_use_is_never_evicted():
    portal = Portal(idle_ttl=1800)
    entered, release = threading.Event(), threading.Event()

    def long_call():
        with portal.pool.session("trf1-1g"):
            entered.set()
            release.wait(5)

    thread = threading.Thread(target=long_call)
    thread.start()
    entered.wait(5)
    portal.clock.now += 5000
    portal.use("trf5-1g")
    assert portal.closed == []
    release.set()
    thread.join(5)
    assert portal.use("trf1-1g") == "/trf1-1g/1"


def test_an_input_error_keeps_the_session_but_other_errors_mark_it_stale():
    refreshed = []
    pool = SessionPool(
        lambda portal: "session", lambda portal, value: refreshed.append(value) or value, lambda value: None
    )
    with pytest.raises(ValueError), pool.session("jfsc"):
        raise ValueError("invalid process number")
    with pool.session("jfsc"):
        pass
    assert refreshed == []
    with pytest.raises(RuntimeError), pool.session("jfsc"):
        raise RuntimeError("unexpected page")
    with pool.session("jfsc"):
        pass
    assert refreshed == ["session"]


def test_changed_credentials_drop_the_session_and_the_wait():
    portal = Portal()
    with credentials.scope("office", {"TRF1_1G_PASSWORD": "old"}):
        first = portal.use("trf1-1g")
    with credentials.scope("office", {"TRF1_1G_PASSWORD": "old"}):
        assert portal.use("trf1-1g") == first  # same credentials: the login is kept
    with credentials.scope("office", {"TRF1_1G_PASSWORD": "new"}):
        assert portal.use("trf1-1g") != first
    assert portal.closed == [first]
    portal.rejecting.add("trf1-1g")
    with (
        credentials.scope("office", {"TRF1_1G_PASSWORD": "wrong"}),
        pytest.raises(LoginRejected, match="wrong password"),
    ):
        portal.pool.check("trf1-1g")
    with credentials.scope("office", {"TRF1_1G_PASSWORD": "wrong"}), pytest.raises(LoginRejected, match="no new login"):
        portal.pool.check("trf1-1g")
    portal.rejecting.clear()
    with credentials.scope("office", {"TRF1_1G_PASSWORD": "fixed"}):
        portal.pool.check("trf1-1g")  # the operator stored a new password: the wait is over at once
    assert len(portal.logins) == 4


def test_a_call_waits_for_the_offices_session_only_so_long():
    portal = Portal(session_wait=0.2)
    inside, release = threading.Event(), threading.Event()

    def hold():
        with portal.pool.session("tjx"):
            inside.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    assert inside.wait(5)
    began = time.monotonic()
    with pytest.raises(session_pool.SessionBusy, match="another call of this office"):
        portal.use("tjx")
    assert time.monotonic() - began < 3
    release.set()
    holder.join(5)
    assert portal.use("tjx") == "/tjx/1"


def test_the_session_wait_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("JURISYNC_SESSION_WAIT_SECONDS", "0.1")
    portal = Portal()
    with portal.pool.session("tjx"):
        failed = []
        thread = threading.Thread(
            target=lambda: failed.append(pytest.raises(session_pool.SessionBusy, portal.use, "tjx"))
        )
        thread.start()
        thread.join(5)
    assert failed and not thread.is_alive()


def test_a_login_waits_for_a_slot_only_so_long_and_sends_nothing(monkeypatch):
    monkeypatch.setenv("JURISYNC_MAX_LOGINS", "1")
    inside, release = threading.Event(), threading.Event()

    def stuck_login(portal):
        inside.set()
        release.wait(5)
        return portal

    busy = SessionPool(stuck_login, lambda portal, value: value, lambda value: None)
    waiting = Portal(login_wait=0.2)
    holder = threading.Thread(target=lambda: busy.check("tjx"))
    holder.start()
    assert inside.wait(5)
    with pytest.raises(session_pool.SessionBusy, match="login slot"):
        waiting.use("tjy")
    assert waiting.logins == []
    release.set()
    holder.join(5)
    assert waiting.use("tjy") == "/tjy/1"


def test_a_failed_login_gives_back_its_slot_and_the_session_lock(monkeypatch):
    monkeypatch.setenv("JURISYNC_MAX_LOGINS", "1")
    attempts = []

    def failing(portal):
        attempts.append(portal)
        raise session_pool.LoginFailed("captcha", reason="captcha")

    pool = SessionPool(failing, lambda portal, value: value, lambda value: None, session_wait=0.2, login_wait=0.2)
    for _ in range(3):
        with pytest.raises(session_pool.LoginFailed):
            with pool.session("tjx"):
                pass
    assert attempts == ["tjx"] * 3


def test_a_login_queued_behind_a_refused_one_waits_instead_of_sending(monkeypatch):
    """Two jobs of one office and portal, one login slot: the second passed the first check while the first was
    logging in; the first is refused, and the second, given its turn, sees that refusal and sends nothing."""
    from jurisync.core import login_refusals

    monkeypatch.setenv("JURISYNC_MAX_LOGINS", "1")
    monkeypatch.setattr(session_pool, "_login_slots", None)
    monkeypatch.setattr(session_pool, "refusals", login_refusals.Memory())
    inside, refuse = threading.Event(), threading.Event()
    calls = []

    def refused(portal):
        calls.append(portal)
        inside.set()
        refuse.wait(5)
        raise LoginRejected("wrong password", reason="credentials_refused")

    # Two pools (a fill and a resume, say): the turn belongs to the office and the portal, not to a pool.
    pools = [SessionPool(refused, lambda portal, value: value, lambda value: None, login_wait=5) for _ in range(2)]
    failures = {}

    def job(index):
        try:
            pools[index].fresh_login("tjx", refused)
        except Exception as error:  # noqa: BLE001 - kept for the assertions below
            failures[index] = error

    first = threading.Thread(target=job, args=(0,))
    first.start()
    assert inside.wait(5)
    second = threading.Thread(target=job, args=(1,))
    second.start()
    time.sleep(0.3)  # the second is past the first check, queued for its turn
    assert second.is_alive() and calls == ["tjx"]
    refuse.set()
    first.join(5)
    second.join(5)
    assert calls == ["tjx"]  # the authenticator ran once
    assert type(failures[0]) is LoginRejected
    assert isinstance(failures[1], LoginDeferred) and failures[1].reason == "credentials_refused"
