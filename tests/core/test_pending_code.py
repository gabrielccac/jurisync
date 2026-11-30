import threading

import pytest

from jurisync.core.pending_code import Pending, PendingCodes


class Login(Pending):
    def __init__(self, started):
        super().__init__(started=started)
        self.closed = False

    def close(self):
        self.closed = True


class Expired(RuntimeError):
    pass


OFFICE_A = ("office-a", "portal-exemplo")
OFFICE_B = ("office-b", "portal-exemplo")


def test_a_held_login_waits_for_its_code_until_the_ttl():
    codes = PendingCodes(600)
    login = Login(1000.0)
    codes.hold(OFFICE_A, login)
    assert OFFICE_A in codes and OFFICE_B not in codes
    assert codes.get(OFFICE_A, lambda: 1600.0) is login
    assert codes.get(OFFICE_B, lambda: 1600.0) is None
    login.code = "4321"
    assert codes.get(OFFICE_A, lambda: 1000.0) is login and login.code == "4321"
    assert not login.closed


def test_a_login_past_the_ttl_is_dropped_closed_and_reported_once():
    codes = PendingCodes(600)
    login = Login(1000.0)
    codes.hold(OFFICE_A, login)
    with pytest.raises(Expired):
        codes.get(OFFICE_A, lambda: 1601.0, Expired("expirado"))
    assert login.closed and OFFICE_A not in codes
    assert codes.get(OFFICE_A, lambda: 1601.0, Expired("expirado")) is None


def test_without_an_error_an_expired_login_is_only_dropped():
    codes = PendingCodes(600)
    login = Login(1000.0)
    codes.hold(OFFICE_A, login)
    assert codes.get(OFFICE_A, lambda: 1601.0) is None
    assert login.closed and codes.entries == {}


def test_the_clock_defaults_to_the_time_module_read_at_each_call(monkeypatch):
    codes = PendingCodes(600)
    codes.hold(OFFICE_A, Login(1000.0))
    monkeypatch.setattr("time.time", lambda: 1601.0)
    assert codes.get(OFFICE_A) is None


def test_a_dropped_login_is_handed_back_and_not_closed():
    codes = PendingCodes(600)
    login = Login(1000.0)
    codes.hold(OFFICE_A, login)
    assert codes.drop(OFFICE_A) is login
    assert codes.drop(OFFICE_A) is None
    assert not login.closed


def test_drop_expired_drops_every_office_past_the_ttl_and_keeps_the_others():
    codes = PendingCodes(600)
    old, recent = Login(1000.0), Login(1500.0)
    codes.hold(OFFICE_A, old)
    codes.hold(OFFICE_B, recent)
    codes.drop_expired(lambda: 1601.0)
    assert list(codes.entries) == [OFFICE_B]
    assert old.closed and not recent.closed


def test_retries_are_counted_on_the_held_login():
    codes = PendingCodes(600)
    login = Login(1000.0)
    codes.hold(OFFICE_A, login)
    login.tries += 1
    assert codes.get(OFFICE_A, lambda: 1000.0) is login and login.tries == 1


def test_offices_holding_at_once_each_keep_their_own_login():
    codes = PendingCodes(600)
    logins = {(f"office-{index}", "portal-exemplo"): Login(1000.0) for index in range(20)}
    threads = [threading.Thread(target=codes.hold, args=item) for item in logins.items()]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert codes.entries == logins
