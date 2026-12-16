"""The paced court hosts keep their cooldown and the requests of the last hour in the hosted store: a block survives a
restart of the server, and the operator sees, sets and clears it with ``jurisync-hosted portal throttle``. Offline,
with a fake clock; no request leaves the test."""

import pytest

from jurisync.core import throttle
from jurisync.core.throttle import Cooldown, Pacer, PortalPaced, Throttle
from jurisync.hosted import access, cli
from jurisync.hosted.store import Store

TRT1 = "pje.trt1.jus.br"
START = throttle.parse_when("2026-12-12T10:00:00-03:00")


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    pacer = Pacer(clock=clock, sleep=clock.sleep)
    for host, (settings, label) in throttle.pacer.hosts().items():
        pacer.configure(host, settings, label)
    monkeypatch.setattr(throttle, "pacer", pacer)
    return clock


def test_a_block_kept_in_the_store_survives_a_restart(tmp_path, clock):
    path = tmp_path / "store.sqlite"
    with Store(path) as store, access.stored_throttle(store):
        with pytest.raises(PortalPaced), throttle.pacer.turn(TRT1):
            throttle.pacer.answered(TRT1, 430)
        assert throttle.pacer.sent(TRT1, START - 3600) == [START]

    restarted = Pacer(clock=clock, sleep=clock.sleep)
    restarted.configure(TRT1, Throttle(), "TRT1")
    with Store(path) as store:
        restarted.state = access.StoredThrottle(store)
        clock.now += 24 * 3600
        with pytest.raises(PortalPaced, match=r"TRT1 bloqueou .* \(HTTP 430\) em 2026-12-12T10:00:00-03:00"):
            with restarted.turn(TRT1):
                raise AssertionError("must not send")
        assert store.portal_cooldown(TRT1) == {"host": TRT1, "until": START + 72 * 3600, "since": START, "status": 430}
        clock.now = START + 72 * 3600 + 1
        with restarted.turn(TRT1):
            pass  # over: requests resume


def test_the_store_keeps_an_hour_of_requests(tmp_path):
    with Store(tmp_path / "store.sqlite") as store:
        paced = access.StoredThrottle(store)
        for moment in (START - 3 * 3600, START - 1800, START):
            paced.record(TRT1, moment)
        assert paced.sent(TRT1, START - 3600) == [START - 1800, START]
        assert paced.sent("pje.trt2.jus.br", 0) == []
        assert len(store._run("select * from portal_requests")) == 2  # older than two hours is dropped


@pytest.fixture
def hosted_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("JURISYNC_HOSTED_DIR", str(tmp_path / "hosted"))
    return tmp_path / "hosted"


def run(*argv):
    said = []
    assert cli.main(["portal", "throttle", *argv], say=said.append) == 0
    return said


def test_the_operator_sets_sees_and_clears_the_cooldown(hosted_dir, clock):
    said = run("set", "trt1-1g", "--until", "2026-12-15T14:00:00-03:00")
    assert said == [f"{TRT1}: nenhuma requisição sai deste servidor até 2026-12-15T14:00:00-03:00."]
    with Store(hosted_dir / "store.sqlite") as store:
        assert access.StoredThrottle(store).cooldown(TRT1) == Cooldown(
            throttle.parse_when("2026-12-15T14:00:00-03:00"), START, 0
        )
        with access.stored_throttle(store):
            with pytest.raises(PortalPaced, match="o suporte suspendeu"), throttle.pacer.turn(TRT1):
                raise AssertionError("the server must not send")
            with throttle.pacer.turn("pje.trt2.jus.br"):
                pass  # another court goes on

    status = run("status")
    assert status[0].startswith(f"{TRT1} (TRT1): uma requisição por vez, 1s entre elas, 0/300 na última hora")
    assert status[1] == ("  pausado até 2026-12-15T14:00:00-03:00 (definida pelo suporte em 2026-12-12T10:00:00-03:00)")
    assert run("status", TRT1) == status

    assert run("clear", "trt1-2g") == [
        f"{TRT1}: pausa removida; o acesso volta a seguir só o ritmo e o limite por hora."
    ]
    assert run("status", "trt1-1g")[1] == "  sem pausa"


def test_the_cli_refuses_a_court_not_paced_and_a_past_instant(hosted_dir, clock):
    with pytest.raises(SystemExit, match="não é um tribunal com acesso dosado"):
        run("set", "trf1-1g", "--until", "2026-12-15T14:00:00-03:00")
    with pytest.raises(SystemExit, match="já passou"):
        run("set", TRT1, "--until", "2026-12-01T00:00:00-03:00")
    with pytest.raises(SystemExit, match="--until inválido"):
        run("set", TRT1, "--until", "15/12/2026")
