"""The process paces every request to a configured court host (``core.throttle``): one at a time, a minimum interval,
an hourly budget that fails fast, and a cooldown after a block (HTTP 429/430) that survives in the state. Offline: a
fake clock and sleep, fake answers under the real ``curl_cffi`` session; fictitious hosts."""

import threading
import time
from types import SimpleNamespace

import pytest
from curl_cffi import requests

from jurisync import portals
from jurisync.core import errors, throttle
from jurisync.core.session_pool import LoginFailed, SessionBusy, login_reason
from jurisync.core.throttle import Cooldown, Memory, Pacer, PortalPaced, Throttle

HOST = "pje.trtx.exemplo.jus.br"
OTHER = "sso.exemplo.jus.br"
START = 1_800_000_000.0


class Clock:
    def __init__(self, now=START):
        self.now = now
        self.slept = []
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            return self.now

    def sleep(self, seconds):
        with self.lock:
            self.slept.append(seconds)
            self.now += seconds

    def advance(self, seconds):
        with self.lock:
            self.now += seconds


def pacer_for(clock, state=None, **settings):
    pacer = Pacer(state or Memory(), clock=clock, sleep=clock.sleep)
    pacer.configure(
        HOST, Throttle(**{"min_interval": 1.0, "hourly_budget": 5, "cooldown_hours": 72, **settings}), "TRTX"
    )
    return pacer


def send(pacer, host=HOST, status=200, took=0.0, clock=None):
    with pacer.turn(host):
        if clock is not None:
            clock.advance(took)
        pacer.answered(host, status)


def test_min_interval_counts_from_the_end_of_the_previous_request():
    clock = Clock()
    pacer = pacer_for(clock)
    send(pacer, took=0.3, clock=clock)
    send(pacer, took=0.3, clock=clock)
    assert clock.slept == [pytest.approx(1.0)]
    clock.advance(5)
    send(pacer)
    assert clock.slept == [pytest.approx(1.0)]  # enough time passed on its own


def test_one_request_at_a_time_across_threads():
    pacer = Pacer(Memory())
    pacer.configure(HOST, Throttle(min_interval=0, hourly_budget=1000), "TRTX")
    inside, peak, guard = [0], [0], threading.Lock()

    def request():
        with pacer.turn(HOST):
            with guard:
                inside[0] += 1
                peak[0] = max(peak[0], inside[0])
            time.sleep(0.005)
            with guard:
                inside[0] -= 1

    threads = [threading.Thread(target=request) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert peak[0] == 1
    assert len(pacer.sent(HOST, 0)) == 8


def test_a_turn_not_had_within_the_wait_is_busy_and_sends_nothing():
    pacer = Pacer(Memory())
    pacer.configure(HOST, Throttle(min_interval=0, max_wait=0.01), "TRTX")
    held, release = threading.Event(), threading.Event()

    def holder():
        with pacer.turn(HOST):
            held.set()
            release.wait(5)

    thread = threading.Thread(target=holder)
    thread.start()
    held.wait(5)
    try:
        with pytest.raises(SessionBusy), pacer.turn(HOST):
            raise AssertionError("must not send")
    finally:
        release.set()
        thread.join()
    assert len(pacer.sent(HOST, 0)) == 1


def test_the_spent_hourly_budget_fails_fast_without_sending():
    clock = Clock()
    pacer = pacer_for(clock, min_interval=0)
    for _ in range(5):
        send(pacer)
        clock.advance(60)
    sent = []
    with pytest.raises(PortalPaced) as caught, pacer.turn(HOST):
        sent.append(1)
    assert not sent and len(pacer.sent(HOST, 0)) == 5
    error = caught.value
    assert error.until == START + 3600
    assert "5 requisições por hora" in str(error) and throttle.when(START + 3600) in str(error)
    problem = errors.describe(error)
    assert problem is not None and problem.code == "portal_unavailable" and problem.retryable
    assert throttle.when(START + 3600) in problem.next_step
    clock.now = START + 3600  # the window slides: the first request is out of it
    send(pacer)


def test_a_block_starts_a_cooldown_that_refuses_every_request_until_it_ends():
    clock = Clock()
    state = Memory()
    pacer = pacer_for(clock, state)
    with pytest.raises(PortalPaced) as caught:
        send(pacer, status=430)
    assert "TRTX bloqueou o acesso automatizado deste servidor (HTTP 430)" in str(caught.value)
    assert state.cooldown(HOST) == Cooldown(START + 72 * 3600, START, 430)
    clock.advance(3600)
    sent = []
    with pytest.raises(PortalPaced) as caught, pacer.turn(HOST):
        sent.append(1)
    assert not sent
    error = caught.value
    assert throttle.when(START) in str(error) and throttle.when(START + 72 * 3600) in str(error)
    problem = errors.describe(error)
    assert problem is not None and problem.code == "portal_unavailable" and not problem.retryable
    assert problem.next_step.startswith(f"não repita antes de {throttle.when(START + 72 * 3600)}")
    # A login that meets it fails as the portal unavailable, never as refused credentials.
    assert isinstance(error, LoginFailed) and login_reason(error) == "portal_unavailable"

    clock.now = START + 72 * 3600 + 1
    send(pacer)  # the cooldown is over: requests resume
    assert pacer.status(HOST)["active"] is False


def test_the_cooldown_is_read_from_the_state_by_a_new_process():
    clock = Clock()
    state = Memory()
    with pytest.raises(PortalPaced):
        send(pacer_for(clock, state), status=429)
    restarted = pacer_for(clock, state)
    with pytest.raises(PortalPaced, match="HTTP 429"), restarted.turn(HOST):
        raise AssertionError("must not send")
    restarted.set_cooldown(HOST, None)  # the operator cleared it
    send(restarted)


def test_a_cooldown_set_by_the_operator_says_so():
    clock = Clock()
    pacer = pacer_for(clock)
    pacer.set_cooldown(HOST, Cooldown(START + 600, START, 0))
    with pytest.raises(PortalPaced, match="o suporte suspendeu o acesso deste servidor ao TRTX"), pacer.turn(HOST):
        pass


class BrokenState(Memory):
    def cooldown(self, host):
        raise OSError("disk")

    def set_cooldown(self, host, cooldown):
        raise OSError("disk")


def test_a_state_that_cannot_be_read_keeps_the_block_this_process_saw():
    clock = Clock()
    pacer = pacer_for(clock, BrokenState())
    with pytest.raises(PortalPaced):
        send(pacer, status=430)
    with pytest.raises(PortalPaced), pacer.turn(HOST):
        pass


def test_hosts_not_configured_go_straight_through():
    clock = Clock()
    pacer = pacer_for(clock, hourly_budget=1)
    pacer.set_cooldown(HOST, Cooldown(START + 600, START, 430))
    for _ in range(10):
        send(pacer, host=OTHER, status=430)
    assert clock.slept == [] and pacer.sent(OTHER, 0) == []


def test_an_iso_instant_without_offset_is_brasilia_time():
    assert throttle.parse_when("2026-12-15T14:00:00-03:00") == throttle.parse_when("2026-12-15T14:00:00")
    assert throttle.when(throttle.parse_when("2026-12-15T17:00:00+00:00")) == "2026-12-15T14:00:00-03:00"


def test_trt1_is_paced_by_host_for_both_degrees():
    assert portals.pje("trt1-1g").throttle == portals.pje("trt1-2g").throttle == Throttle(1.0, 300, 72)
    assert portals.pje("trt2-1g").throttle is None and portals.pje("trf1-1g").throttle is None
    assert throttle.pacer.hosts()["pje.trt1.jus.br"][1] == "TRT1"
    assert all(portal.throttle is not None for portal in portals.PORTALS.values() if portal.host == "pje.trt1.jus.br")


class Answers:
    """The transport under ``Session.request``: records each request and answers with ``status``."""

    def __init__(self):
        self.urls = []
        self.status = 200

    def __call__(self, session, *, method, url, **options):
        self.urls.append(url)
        return SimpleNamespace(status_code=self.status, url=url, headers={})


@pytest.fixture
def wire(monkeypatch):
    clock = Clock()
    pacer = pacer_for(clock)
    monkeypatch.setattr(throttle, "pacer", pacer)
    answers = Answers()
    monkeypatch.setattr(requests.Session, "_request_once", lambda session, **options: answers(session, **options))
    throttle.install()
    return SimpleNamespace(clock=clock, pacer=pacer, answers=answers)


def test_the_hook_paces_every_curl_session_and_module_call(wire):
    session = requests.Session()
    session.get(f"https://{HOST}/primeirograu/login.seam", allow_redirects=False)
    session.post(f"https://{HOST.upper()}/pje-comum-api/api/x", data={"a": "1"})
    requests.get(f"https://{HOST}/", allow_redirects=False)
    assert len(wire.answers.urls) == 3 and len(wire.pacer.sent(HOST, 0)) == 3
    assert wire.clock.slept == [pytest.approx(1.0), pytest.approx(1.0)]
    for _ in range(3):
        session.get(f"https://{OTHER}/auth", allow_redirects=False)
    assert len(wire.answers.urls) == 6 and len(wire.clock.slept) == 2  # another host is not paced


def test_the_hook_starts_the_cooldown_on_a_block_and_sends_nothing_after_it(wire):
    session = requests.Session()
    wire.answers.status = 430
    with pytest.raises(PortalPaced, match="HTTP 430"):
        session.get(f"https://{HOST}/primeirograu/login.seam", allow_redirects=False)
    wire.answers.status = 200
    with pytest.raises(PortalPaced):
        requests.Session().get(f"https://{HOST}/pje-comum-api/api/painel", allow_redirects=False)
    assert len(wire.answers.urls) == 1
    session.get(f"https://{OTHER}/auth", allow_redirects=False)
    assert len(wire.answers.urls) == 2
