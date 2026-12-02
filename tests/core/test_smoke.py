import itertools
import json
from pathlib import Path

import pytest

from jurisync import portals
from jurisync.core import session_pool, totp
from jurisync.core.session_pool import REASONS, LoginFailed, LoginRejected, SessionPool
from jurisync.install import smoke


def targets(*keys):
    return [smoke.Target("pje", key, "password_totp") for key in keys]


ACCOUNT = {"secret": "JBSWY3DPEHPK3PXP", "period": 30}  # the public example secret


def test_refusal_policies_are_checked_under_optimization(monkeypatch):
    monkeypatch.setattr(session_pool, "REFUSALS", (*session_pool.REFUSALS, "new_refusal"))
    source = Path(smoke.__file__)
    code = compile(source.read_text(encoding="utf-8"), str(source), "exec", optimize=1)

    with pytest.raises(RuntimeError, match="Smoke credential policies must cover all login refusals"):
        exec(code, {"__name__": smoke.__name__})


def test_otp_account_logs_only_the_exception_type(monkeypatch, caplog):
    def unreadable(*_args):
        raise ValueError("P1")

    monkeypatch.setattr(totp, "configured_account", unreadable)
    with caplog.at_level("DEBUG", logger=smoke.__name__):
        assert smoke.otp_account(portals.get("trf1-1g")) is None

    assert caplog.messages == ["Could not read the authenticator account: ValueError"]
    assert "P1" not in caplog.text


class Clock:
    """A fake clock; ``attempt(target)`` makes a login that sends a real code (``core.totp``) at the current time."""

    def __init__(self, now=0.0, takes=0.0, account=ACCOUNT):
        self.now, self.takes, self.account, self.waits, self.tried = now, takes, account, [], []

    def __call__(self):
        return self.now

    def attempt(self, target):
        self.tried.append(target.key)
        if target.method.endswith("_totp"):
            totp.totp(self.account).at(self.now)
        self.now += self.takes

    def wait(self, _say, period=30):
        self.waits.append(self.now)
        self.now += period - self.now % period + 1


def test_one_attempt_each_and_a_wait_between_portal_logins():
    clock = Clock()
    results = smoke.run(
        [*targets("trf1-1g", "trf1-2g"), smoke.Target("advbox", "advbox", "password")],
        say=lambda _line: None,
        attempt=clock.attempt,
        wait=clock.wait,
        clock=clock,
    )
    assert clock.tried == ["trf1-1g", "trf1-2g", "advbox"]
    assert len(clock.waits) == 1  # before the second authenticator login; a service asks no code
    assert [result.status for result in results] == ["ok", "ok", "ok"]


def test_only_a_second_code_of_the_same_account_in_the_same_window_waits():
    clock = Clock(takes=5)
    found = [
        shared("trf1-1g", "otp:a"),
        shared("tjto-1g", "otp:b"),  # another account: no wait
        shared("tjmg-1g", "certificate:c", method="certificate_mtls"),  # no code: no wait
        shared("trf1-2g", "otp:a"),  # account a again in the same window: waits
        shared("trf5-1g", "otp:a"),  # account a again, its last code was in the new window: waits again
    ]
    results = smoke.run(found, say=lambda _line: None, attempt=clock.attempt, wait=clock.wait, clock=clock)
    assert [result.status for result in results] == ["ok"] * 5
    assert clock.waits == [15.0, 36.0]


def test_the_window_is_the_one_the_code_was_made_in_not_the_one_the_login_ended_in():
    # The code goes at 25 s (window 0) and the login ends at 35 s (window 1): the next login of the same account, at
    # 35 s, sends a code of window 1, which no one used, so it does not wait.
    clock = Clock(now=25.0, takes=10)
    smoke.run(
        targets("trf1-1g", "trf1-2g"), say=lambda _line: None, attempt=clock.attempt, wait=clock.wait, clock=clock
    )
    assert clock.waits == []


def test_the_wait_follows_the_accounts_own_period():
    # A 60 s account: 40 s is still the window of the code sent at 10 s; a 30 s rule would have gone straight on.
    clock = Clock(now=10.0, takes=30, account={**ACCOUNT, "period": 60})
    found = [smoke.Target("pje", key, "password_totp", ("otp:a",), 60) for key in ("trf1-1g", "trf1-2g")]
    smoke.run(found, say=lambda _line: None, attempt=clock.attempt, wait=clock.wait, clock=clock)
    assert clock.waits == [40.0]
    assert clock.now == 61.0 + 30


def test_a_clock_moving_back_never_sends_a_code_of_a_used_window_again():
    sent = []
    clock = Clock(now=40.0)  # the first code goes in window 1

    def attempt(target):
        with totp.generated_windows() as windows:
            clock.attempt(target)
        sent.extend(windows)
        clock.now = 28.0  # then the clock moves back to the end of window 0

    smoke.run(
        targets("trf1-1g", "trf1-2g", "trf5-1g"), say=lambda _line: None, attempt=attempt, wait=clock.wait, clock=clock
    )
    assert len(sent) == len(set(sent)) == 3


def test_a_clock_moving_back_after_the_check_sends_no_code_of_a_used_window():
    # The first code goes at 40 s (window 1) and the login ends at 61 s (window 2, free); the second login starts,
    # the clock moves back to 45 s and its code would be of window 1 again: it is not made and the target is skipped.
    clock = Clock(now=40.0)

    def attempt(target):
        if clock.tried:
            clock.now = 45.0
        clock.attempt(target)
        clock.now = 61.0

    with totp.generated_windows() as made:
        results = smoke.run(
            targets("trf1-1g", "trf1-2g"), say=lambda _line: None, attempt=attempt, wait=clock.wait, clock=clock
        )
    assert made == [1]
    assert [(result.status, result.category) for result in results] == [("ok", "ok"), ("nao_testado", "não testado")]
    assert "janela" in results[1].detail


def test_a_clock_still_in_a_used_window_after_the_waits_skips_the_target():
    clock = Clock(now=40.0)

    def wait(_say, _period=30):
        clock.waits.append(clock.now)
        clock.now = 45.0  # every wait ends back in window 1

    results = smoke.run(
        targets("trf1-1g", "trf1-2g"), say=lambda _line: None, attempt=clock.attempt, wait=wait, clock=clock
    )
    assert clock.tried == ["trf1-1g"]
    assert len(clock.waits) == smoke.WAITS
    assert results[1].status == "nao_testado"


def test_a_jpe_on_the_pdpj_route_shares_the_pdpj_pair_even_with_its_own_login_set(monkeypatch):
    portal = portals.get("tjmg-jpe-2g")
    monkeypatch.delenv("JURISYNC_CUSTOMER", raising=False)
    for name, value in (("AUTH", "pdpj"), ("USERNAME", "00000000191"), ("PASSWORD", "Fict1cia-pdpj")):
        monkeypatch.setenv(portal.env_name(name), value)
    monkeypatch.setenv(portal.env_name("LOGIN"), "p1")
    monkeypatch.setenv(portal.env_name("LOGIN_PASSWORD"), "Fict1cia-jpe")
    pdpj = smoke.fingerprint("account", "00000000191", "Fict1cia-pdpj")
    assert pdpj in smoke.credential_ids("jpe", "tjmg-jpe-2g", "password_totp")
    monkeypatch.setenv(portal.env_name("AUTH"), "jpe")
    ids = smoke.credential_ids("jpe", "tjmg-jpe-2g", "password")
    assert smoke.fingerprint("account", "p1", "Fict1cia-jpe") in ids
    assert pdpj not in ids


def test_one_secret_written_two_ways_is_one_authenticator_account(monkeypatch):
    portal = portals.get("trf1-1g")
    monkeypatch.delenv(portal.env_name("2FA_QR"), raising=False)
    ids = []
    for data in ("JBSWY3DPEHPK3PXP", "otpauth://totp/PDPJ?secret=jbswy3dpehpk3pxp"):
        monkeypatch.setenv(portal.env_name("2FA_DATA"), data)
        ids.append(smoke.otp_id(portal))
    assert ids[0] == ids[1]
    monkeypatch.setenv(portal.env_name("2FA_DATA"), "otpauth://totp/PDPJ?secret=jbswy3dpehpk3pxp&period=60")
    assert smoke.otp_id(portal) != ids[0]  # another period makes other codes
    assert smoke.period_of("pje", "trf1-1g", "password_totp") == 60


@pytest.mark.parametrize(
    ("auth", "declared", "expected"),
    [
        ("pdpj", "certificate_mtls", "password_totp"),  # AUTH decides before the method portals.toml declares
        ("certificado", None, "certificate_challenge"),  # the A1 asks no code
        ("jpe", None, "password"),
    ],
)
def test_the_jpe_method_is_the_one_its_login_takes(monkeypatch, auth, declared, expected):
    portal = portals.get("tjmg-jpe-2g")
    monkeypatch.setenv(portal.env_name("AUTH"), auth)
    monkeypatch.setattr(smoke.customers, "declared_method", lambda _portal: declared)
    method = smoke.method_of("jpe", "tjmg-jpe-2g")
    assert method == expected
    assert bool(smoke.otp_accounts(smoke.Target("jpe", "tjmg-jpe-2g", method))) == (expected == "password_totp")


def test_spread_spaces_one_accounts_logins_between_the_others():
    found = [shared(f"a{index}", "otp:a") for index in range(4)] + [
        shared("b0", "otp:b"),
        shared("m0", "certificate:c", method="certificate_mtls"),
        shared("m1", "certificate:c", method="certificate_mtls"),
    ]
    order = [target.key for target in smoke.spread(found)]
    assert sorted(order) == sorted(target.key for target in found)
    assert [key for key in order if key.startswith("a")] == ["a0", "a1", "a2", "a3"]  # registry order kept
    assert all(not (first.startswith("a") and second.startswith("a")) for first, second in itertools.pairwise(order))


def test_spread_interleaves_whenever_an_order_allows_it():
    found = [shared(key, f"otp:{key[0]}") for key in ("a0", "a1", "a2", "b0", "c0", "d0")]
    assert [target.key for target in smoke.spread(found)] == ["a0", "b0", "a1", "c0", "a2", "d0"]


def test_a_refusal_stops_the_run_and_the_rest_is_not_tried():
    tried = []

    def attempt(target):
        tried.append(target.key)
        if target.key == "trf1-1g":
            raise LoginRejected("password Fict1cia-123 refused at https://pje1g.example/login", reason="otp_refused")

    results = smoke.run(targets("trf1-1g", "trf1-2g"), say=lambda _line: None, attempt=attempt, wait=lambda *_: None)
    assert tried == ["trf1-1g"]
    assert [(result.status, result.reason) for result in results] == [("falha", "otp_refused"), ("nao_testado", "")]
    assert "https://" not in results[0].detail


def test_the_detail_carries_no_secret_cpf_or_e_mail(monkeypatch):
    monkeypatch.setenv("TRF1_1G_PASSWORD", "Fict1cia-123")

    def attempt(_target):
        raise LoginRejected("password Fict1cia-123 user 12345678909 (ficticia@example.com) refused")

    (result,) = smoke.run(targets("trf1-1g"), say=lambda _line: None, attempt=attempt, wait=lambda *_: None)
    for value in ("Fict1cia-123", "12345678909", "ficticia@example.com"):
        assert value not in result.detail


def shared(key, *ids, method="password_totp"):
    return smoke.Target("pje", key, method, ids)


def run_with(found, failures):
    """Run ``found`` with ``failures`` (key -> exception); returns ``(tried keys, results by key)``."""
    tried = []

    def attempt(target):
        tried.append(target.key)
        if target.key in failures:
            raise failures[target.key]

    results = smoke.run(found, say=lambda _line: None, attempt=attempt, wait=lambda *_: None)
    return tried, {result.target: result for result in results}


def test_no_registration_a_portal_down_and_an_unexpected_failure_stop_nothing():
    found = [shared(key, "account:a", "otp:b") for key in ("trt4-2g", "trt9-2g", "trt2-1g", "trt18-1g")]
    tried, results = run_with(
        found,
        {
            "trt4-2g": LoginRejected("no user", reason="not_registered"),
            "trt9-2g": LoginFailed("down", reason="portal_unavailable"),
            "trt2-1g": RuntimeError("page not recognized"),
        },
    )
    assert tried == ["trt4-2g", "trt9-2g", "trt2-1g", "trt18-1g"]
    assert [result.category for result in results.values()] == [
        "sem cadastro",
        "portal fora do ar",
        "falha inesperada",
        "ok",
    ]


@pytest.mark.parametrize(
    ("reason", "kind", "expected"),
    [
        ("credentials_refused", "account", "credencial recusada"),
        ("blocked", "account", "credencial recusada"),
        ("otp_refused", "otp", "TOTP recusado"),
        ("certificate_refused", "certificate", "credencial recusada"),
    ],
)
def test_a_refusal_leaves_out_only_the_logins_with_the_same_credential(reason, kind, expected):
    found = [
        shared("trf6-1g", f"{kind}:refused", "host:a"),
        shared("trf6-2g", f"{kind}:refused", "host:b"),
        shared("trf2-1g-rj", f"{kind}:other", "host:c"),
        shared("trf2-1g-es", "host:d"),
    ]
    tried, results = run_with(found, {"trf6-1g": LoginRejected("refused", reason=reason)})
    assert tried == ["trf6-1g", "trf2-1g-rj", "trf2-1g-es"]
    assert (results["trf6-1g"].status, results["trf6-1g"].category) == ("falha", expected)
    assert (results["trf6-2g"].status, results["trf6-2g"].category) == ("nao_testado", "não testado")
    assert results["trf6-2g"].detail == f"mesma credencial de trf6-1g [{reason}]"
    assert results["trf2-1g-rj"].status == results["trf2-1g-es"].status == "ok"


def test_a_refused_code_does_not_hold_back_a_login_with_the_same_password_and_another_authenticator():
    found = [shared("tjap-tucujuris", "account:a", "otp:x"), shared("tjpa-1g", "account:a", "otp:y")]
    tried, _ = run_with(found, {"tjap-tucujuris": LoginRejected("code", reason="otp_refused")})
    assert tried == ["tjap-tucujuris", "tjpa-1g"]


def test_a_captcha_leaves_out_only_the_same_host():
    found = [
        shared("tjes-1g", "host:pje.tjes.example", "certificate:a"),
        shared("tjes-2g", "host:pje.tjes.example", "certificate:a"),
        shared("tjba-1g", "host:pje.tjba.example", "certificate:a"),
    ]
    tried, results = run_with(found, {"tjes-1g": LoginFailed("challenge", reason="captcha")})
    assert tried == ["tjes-1g", "tjba-1g"]
    assert results["tjes-1g"].category == "CAPTCHA sem chave"
    assert results["tjes-2g"].status == "nao_testado"
    # Without the host of a target nothing else is known to be behind that CAPTCHA: the others are tried.
    tried, _ = run_with(targets("trf1-1g", "trf1-2g"), {"trf1-1g": LoginFailed("challenge", reason="captcha")})
    assert tried == ["trf1-1g", "trf1-2g"]


def test_a_pin_the_token_refuses_leaves_out_the_other_a3_logins_and_needs_a_person():
    from jurisync.core.a3 import PinError

    found = [
        shared("trf1-1g", "certificate:a3", "otp:a", method="a3_totp"),
        shared("trf3-1g", "certificate:a3", "otp:b", method="a3_totp"),
        shared("tjmg-1g", "account:c", "otp:d"),
    ]
    tried, results = run_with(found, {"trf1-1g": PinError("authorisation cancelled")})
    assert tried == ["trf1-1g", "tjmg-1g"]
    assert results["trf1-1g"].category == "requer humano"
    assert results["trf3-1g"].status == "nao_testado"
    # A PIN the token itself refused is a refused credential; no stored PIN is a missing one. Both burn the token.
    for reason, expected in (("certificate_refused", "credencial recusada"), ("login_missing", "credencial faltando")):
        tried, results = run_with(found, {"trf1-1g": PinError("pin", reason=reason)})
        assert tried == ["trf1-1g", "tjmg-1g"]
        assert (results["trf1-1g"].reason, results["trf1-1g"].category) == (reason, expected)
        assert results["trf3-1g"].status == "nao_testado"


def test_a_code_sent_by_e_mail_needs_a_person_and_stops_nothing():
    found = [shared("tjse-portaladv", "account:a", method="password_email"), shared("tjse-1g", "account:a")]
    tried, results = run_with(found, {"tjse-portaladv": LoginFailed("code sent", reason="code_required")})
    assert tried == ["tjse-portaladv", "tjse-1g"]
    assert results["tjse-portaladv"].category == "requer humano"


def test_logins_with_the_same_values_under_other_names_share_a_credential(monkeypatch):
    for name in list(smoke.os.environ):
        if name.startswith(("TRT", "TRF", "PJE_", "JURISYNC_CUSTOMER")):
            monkeypatch.delenv(name)
    export = "otpauth://totp/PDPJ?secret=JBSWY3DPEHPK3PXP"  # the public example secret
    other = "otpauth://totp/TRF6?secret=GEZDGNBVGY3TQOJQ"
    for key, password, otp in (
        ("trt4-2g", "Fict1cia-123", export),
        ("trt9-2g", "Fict1cia-123", export),
        ("trf6-1g", "Outra-Fict1cia", other),
        ("trt2-1g", "Fict1cia-123", other),
    ):
        prefix = portals.get(key).env_prefix
        monkeypatch.setenv(f"{prefix}_USERNAME", "000.000.001-91")
        monkeypatch.setenv(f"{prefix}_PASSWORD", password)
        monkeypatch.setenv(f"{prefix}_2FA_DATA", otp)
    ids = {
        key: set(smoke.credential_ids(system, key, "password_totp"))
        for system, key in (("pje", "trt4-2g"), ("pje", "trt9-2g"), ("eproc", "trf6-1g"), ("pje", "trt2-1g"))
    }
    kinds = {key: {item.split(":")[0] for item in found} for key, found in ids.items()}
    assert all(found == {"host", "account", "otp"} for found in kinds.values())
    assert len(ids["trt4-2g"] & ids["trt9-2g"]) == 2  # the same account and authenticator; another host
    assert {item.split(":")[0] for item in ids["trt4-2g"] & ids["trt2-1g"]} == {"account"}
    assert {item.split(":")[0] for item in ids["trf6-1g"] & ids["trt2-1g"]} == {"otp"}
    assert not ids["trf6-1g"] & ids["trt4-2g"]
    shown = repr(sorted(set().union(*ids.values()))) + repr(smoke.Target("pje", "trt4-2g", "x", tuple(ids["trt4-2g"])))
    for value in ("Fict1cia", "JBSWY3DPEHPK3PXP", "GEZDGNBVGY3TQOJQ", "00000000191", "000.000.001-91"):
        assert value not in shown


def test_a_certificate_login_shares_the_a1_and_not_an_account(monkeypatch):
    monkeypatch.delenv("JURISYNC_CUSTOMER", raising=False)
    monkeypatch.setenv("PJE_A1_P12", "/ficticio/a1.pfx")
    monkeypatch.setenv("PJE_A1_PIN", "synthetic")
    one = set(smoke.credential_ids("pje", "tjmt-1g", "certificate_mtls"))
    two = set(smoke.credential_ids("jpe", "tjmg-jpe-2g", "certificate_challenge"))
    assert {item.split(":")[0] for item in one} == {"host", "certificate"}
    assert {item.split(":")[0] for item in one & two} == {"certificate"}
    assert {item for item in smoke.credential_ids("pje", "tjmt-1g", "a3_totp") if "certificate" in item} == {
        "certificate:a3"
    }


def test_a_certificate_login_on_a_portal_with_an_authenticator_shares_its_account(monkeypatch):
    """The Eproc asks a code after the A1 too (TJSC): two portals of one authenticator wait for a new window whatever
    the method is called."""
    monkeypatch.delenv("JURISYNC_CUSTOMER", raising=False)
    monkeypatch.setenv("PJE_A1_P12", "/ficticio/a1.pfx")
    monkeypatch.setenv("PJE_A1_PIN", "synthetic")
    for key in ("tjsc-1g", "tjsc-2g"):
        for name in ("2FA_DATA", "2FA_QR", "OTP_PROFILE_MATCH", "OTP_PROFILE_INDEX"):
            monkeypatch.delenv(portals.get(key).env_name(name), raising=False)
    assert not [
        item for item in smoke.credential_ids("eproc", "tjsc-1g", "certificate_mtls") if item.startswith("otp:")
    ]
    for key in ("tjsc-1g", "tjsc-2g"):
        monkeypatch.setenv(
            portals.get(key).env_name("2FA_DATA"), "otpauth://totp/TJSC?secret=JBSWY3DPEHPK3PXP&period=60"
        )
    one = smoke.Target(
        "eproc", "tjsc-1g", "certificate_mtls", smoke.credential_ids("eproc", "tjsc-1g", "certificate_mtls")
    )
    two = smoke.Target(
        "eproc", "tjsc-2g", "certificate_mtls", smoke.credential_ids("eproc", "tjsc-2g", "certificate_mtls")
    )
    assert smoke.otp_accounts(one) == smoke.otp_accounts(two) != ()
    assert smoke.period_of("eproc", "tjsc-1g", "certificate_mtls") == 60


def test_jpe_own_password_login_does_not_share_totp_even_with_2fa_data_set(monkeypatch):
    """JPe with AUTH=jpe uses its own password login (never TOTP): an otp_refused on PJe with the same _2FA_DATA must
    not leave JPe untried."""
    for name in list(smoke.os.environ):
        if name.startswith(("TRF1_", "TJMG_JPE_2G_", "PJE_", "JURISYNC_CUSTOMER")):
            monkeypatch.delenv(name)
    export = "otpauth://totp/PDPJ?secret=JBSWY3DPEHPK3PXP&period=60"
    monkeypatch.setenv("TRF1_1G_USERNAME", "000.000.001-91")
    monkeypatch.setenv("TRF1_1G_PASSWORD", "Fict1cia-123")
    monkeypatch.setenv("TRF1_1G_2FA_DATA", export)
    monkeypatch.setenv("TJMG_JPE_2G_AUTH", "jpe")
    monkeypatch.setenv("TJMG_JPE_2G_LOGIN", "mg123456")
    monkeypatch.setenv("TJMG_JPE_2G_LOGIN_PASSWORD", "SenhaJpe-123")
    monkeypatch.setenv("TJMG_JPE_2G_2FA_DATA", export)

    pje_method = smoke.method_of("pje", "trf1-1g")
    jpe_method = smoke.method_of("jpe", "tjmg-jpe-2g")
    assert pje_method == "password_totp"
    assert jpe_method == "password"

    pje_target = smoke.Target(
        "pje",
        "trf1-1g",
        pje_method,
        smoke.credential_ids("pje", "trf1-1g", pje_method),
        smoke.period_of("pje", "trf1-1g", pje_method),
    )
    jpe_target = smoke.Target(
        "jpe",
        "tjmg-jpe-2g",
        jpe_method,
        smoke.credential_ids("jpe", "tjmg-jpe-2g", jpe_method),
        smoke.period_of("jpe", "tjmg-jpe-2g", jpe_method),
    )
    assert smoke.otp_accounts(pje_target) != ()
    assert smoke.otp_accounts(jpe_target) == ()
    assert not [item for item in jpe_target.shares if item.startswith("otp:")]
    assert jpe_target.period == smoke.TOTP_PERIOD

    tried, results = run_with([pje_target, jpe_target], {"trf1-1g": LoginFailed("otp", reason="otp_refused")})
    assert tried == ["trf1-1g", "tjmg-jpe-2g"]
    assert results["trf1-1g"].status == "falha"
    assert results["trf1-1g"].reason == "otp_refused"
    assert results["tjmg-jpe-2g"].status == "ok"

    # Switching JPe to PDPJ/SSO selects password_totp and shares the authenticator account with PJe.
    monkeypatch.setenv("TJMG_JPE_2G_AUTH", "pdpj")
    monkeypatch.setenv("TJMG_JPE_2G_USERNAME", "000.000.001-91")
    monkeypatch.setenv("TJMG_JPE_2G_PASSWORD", "Fict1cia-123")
    jpe_sso_method = smoke.method_of("jpe", "tjmg-jpe-2g")
    assert jpe_sso_method == "password_totp"
    jpe_sso_target = smoke.Target(
        "jpe", "tjmg-jpe-2g", jpe_sso_method, smoke.credential_ids("jpe", "tjmg-jpe-2g", jpe_sso_method)
    )
    assert smoke.otp_accounts(jpe_sso_target) == smoke.otp_accounts(pje_target) != ()


def test_projudi_tjgo_mtls_does_not_share_totp_even_with_2fa_data_set(monkeypatch):
    """Projudi TJGO uses A1 mutual TLS with no TOTP step: an otp_refused on PJe with the same _2FA_DATA must not
    leave tjgo-1g untried."""
    for name in list(smoke.os.environ):
        if name.startswith(("TRF1_", "TJGO_", "PJE_", "JURISYNC_CUSTOMER")):
            monkeypatch.delenv(name)
    export = "otpauth://totp/PDPJ?secret=JBSWY3DPEHPK3PXP&period=60"
    monkeypatch.setenv("TRF1_1G_USERNAME", "000.000.001-91")
    monkeypatch.setenv("TRF1_1G_PASSWORD", "Fict1cia-123")
    monkeypatch.setenv("TRF1_1G_2FA_DATA", export)
    monkeypatch.setenv("TJGO_1G_2FA_DATA", export)

    pje_target = smoke.Target(
        "pje", "trf1-1g", "password_totp", smoke.credential_ids("pje", "trf1-1g", "password_totp")
    )
    tjgo_target = smoke.Target(
        "projudi",
        "tjgo-1g",
        "certificate_mtls",
        smoke.credential_ids("projudi", "tjgo-1g", "certificate_mtls"),
        smoke.period_of("projudi", "tjgo-1g", "certificate_mtls"),
    )
    assert smoke.otp_accounts(tjgo_target) == ()
    assert tjgo_target.period == smoke.TOTP_PERIOD

    tried, results = run_with([pje_target, tjgo_target], {"trf1-1g": LoginFailed("otp", reason="otp_refused")})
    assert tried == ["trf1-1g", "tjgo-1g"]
    assert results["tjgo-1g"].status == "ok"


def test_eproc_certificate_challenge_shares_totp_when_configured(monkeypatch):
    """Eproc routes any certificate_* method (including certificate_challenge) to the A1 login, which may ask for a
    TOTP code when an authenticator is configured."""
    for key in ("tjsc-1g", "tjsc-2g"):
        monkeypatch.setenv(
            portals.get(key).env_name("2FA_DATA"), "otpauth://totp/TJSC?secret=JBSWY3DPEHPK3PXP&period=60"
        )
    one = smoke.Target(
        "eproc",
        "tjsc-1g",
        "certificate_challenge",
        smoke.credential_ids("eproc", "tjsc-1g", "certificate_challenge"),
    )
    two = smoke.Target(
        "eproc",
        "tjsc-2g",
        "certificate_challenge",
        smoke.credential_ids("eproc", "tjsc-2g", "certificate_challenge"),
    )
    assert smoke.otp_accounts(one) == smoke.otp_accounts(two) != ()
    assert smoke.period_of("eproc", "tjsc-1g", "certificate_challenge") == 60


def test_the_summary_groups_every_result_by_category():
    results = [
        smoke.Result("trf1-1g", "password_totp", "ok", category="ok"),
        smoke.Result("trf3-1g", "password_totp", "ok", category="ok"),
        smoke.Result("tjpa-1g", "password_totp", "falha", "password_expired", category="senha expirada"),
        smoke.Result("trf1-2g", "password_totp", "nao_testado", "login_missing", category="credencial faltando"),
    ]
    assert smoke.by_category(results) == {
        "ok": ["trf1-1g", "trf3-1g"],
        "credencial faltando": ["trf1-2g"],
        "senha expirada": ["tjpa-1g"],
    }
    lines = smoke.summary(results).splitlines()
    assert lines[0] == "Resumo: 4 portal(is) ou serviço(s)"
    assert [line.split()[0] for line in lines[1:]] == ["ok", "credencial", "senha"]
    assert set(smoke.CATEGORIES) >= {
        "ok", "credencial faltando", "credencial recusada", "senha expirada", "TOTP recusado", "sem cadastro",
        "CAPTCHA sem chave", "portal fora do ar", "requer humano",
    }  # fmt: skip
    for reason in REASONS:
        assert smoke.category(reason) in smoke.CATEGORIES


def office(tmp_path, monkeypatch, shared_lines):
    """A customer ``acme`` that declares trf1-1g and has no .env, beside a shared env file with ``shared_lines``."""
    for name in list(smoke.os.environ):
        if name.startswith(("PJE_", "TRF1_", "JURISYNC_CUSTOMER", "JURISYNC_ENV_FILE")):
            monkeypatch.delenv(name)
    (tmp_path / "acme").mkdir()
    (tmp_path / "acme" / "portals.toml").write_text(
        '[trf1-1g]\nmethod = "password_totp"\n'
        'secrets = ["PJE_1G_USERNAME", "PJE_1G_PASSWORD", "PJE_1G_2FA_DATA|PJE_1G_2FA_QR"]\n',
        encoding="utf-8",
    )
    (tmp_path / "shared.env").write_text(shared_lines, encoding="utf-8")
    monkeypatch.setenv("JURISYNC_CUSTOMERS_DIR", str(tmp_path))
    monkeypatch.setenv("JURISYNC_ENV_FILE", str(tmp_path / "shared.env"))


ANOTHER_ACCOUNT = (
    "PJE_1G_USERNAME=000.000.001-91\nPJE_1G_PASSWORD=Fict1cia-123\n"
    "PJE_1G_2FA_DATA=otpauth://totp/PDPJ?secret=JBSWY3DPEHPK3PXP\n"
)


def test_a_customer_without_credentials_is_listed_as_missing_and_never_logs_in_as_someone_else(tmp_path, monkeypatch):
    # JURI-36: the shared file held another lawyer's TRF1 login and the smoke of an office without a .env would have
    # logged in with it.
    office(tmp_path, monkeypatch, ANOTHER_ACCOUNT)
    monkeypatch.setattr(smoke, "login", lambda target: pytest.fail(f"tried {target.key}"))
    said, saved = [], tmp_path / "acme.json"
    try:
        assert smoke.main(["acme", "--save", str(saved)], say=said.append) == 1
    finally:
        for name in ("JURISYNC_CUSTOMER", "PJE_1G_USERNAME", "PJE_1G_PASSWORD", "PJE_1G_2FA_DATA"):
            smoke.os.environ.pop(name, None)
    text = "\n".join(said)
    assert "1 sem credencial (não serão tentados): trf1-1g" in text
    assert "credencial faltando" in text and "Fict1cia" not in text
    payload = json.loads(saved.read_text(encoding="utf-8"))
    assert payload["summary"] == {"credencial faltando": ["trf1-1g"]}
    (result,) = payload["results"]
    assert (result["status"], result["reason"]) == ("nao_testado", "login_missing")
    assert "TRF1_1G_PASSWORD|PJE_1G_PASSWORD" in result["missing"] and "detail" not in result


def test_missing_lists_only_what_was_asked_and_nothing_without_a_customer(tmp_path, monkeypatch):
    office(tmp_path, monkeypatch, "")
    assert smoke.missing("", []) == []
    assert [result.target for result in smoke.missing("acme", [])] == ["trf1-1g"]
    assert smoke.missing("acme", [], {"trf3-1g"}) == []
    assert smoke.missing("acme", targets("trf1-1g")) == []


def test_verify_closes_the_session_and_fails_when_it_is_not_logged_in():
    closed = []
    pool = SessionPool(login=lambda _portal: "session", refresh=lambda _portal, _session: None, close=closed.append)
    try:
        pool.verify("trf1-1g")
    except LoginFailed as error:
        assert "logged-in" in str(error)
    else:
        raise AssertionError("verify accepted a session the portal does not show as logged in")
    assert closed == ["session"]


def test_verify_uses_the_given_login_instead_of_the_pools():
    pool = SessionPool(
        login=lambda _portal: "cached", refresh=lambda _portal, session: session, close=lambda _session: None
    )
    used = []
    pool.verify("trf1-1g", lambda portal: used.append(portal) or "fresh")
    assert used == ["trf1-1g"]


def test_compare_lists_only_changes():
    before = {"results": [{"target": "trf1-1g", "method": "password_totp", "status": "ok", "reason": ""}]}
    after = {"results": [{"target": "trf1-1g", "method": "password_totp", "status": "falha", "reason": "captcha"}]}
    assert smoke.compare(before, before) == ["sem diferenças de método ou resultado"]
    assert smoke.compare(before, after) == ["trf1-1g: password_totp ok  -> password_totp falha captcha"]


def test_targets_follow_the_configured_portals(monkeypatch):
    for name in ("ADVBOX_EMAIL", "ADVBOX_PASSWORD", "JURIDIQ_EMAIL", "JURIDIQ_PASSWORD", "JURISYNC_CUSTOMER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ADVBOX_EMAIL", "ficticio@example.com")
    monkeypatch.setenv("ADVBOX_PASSWORD", "Fict1cia")
    assert "advbox" not in {target.key for target in smoke.targets()}  # a login may e-mail the lawyer a code
    found = {target.key: target for target in smoke.targets(services=True)}
    assert found["advbox"].system == "advbox"
    assert "juridiq" not in found
    assert set(smoke.targets({"advbox"})) == {found["advbox"]}


def test_a_device_code_needs_a_person_stops_nothing_and_no_e_mail_is_shown():
    from jurisync.connectors.advbox.session import AdvboxDeviceVerification

    def attempt(target):
        if target.key == "advbox":
            raise AdvboxDeviceVerification("advogada.ficticia@example.com")

    results = smoke.run(
        [smoke.Target("advbox", "advbox", "password"), smoke.Target("juridiq", "juridiq", "password")],
        say=lambda _line: None,
        attempt=attempt,
        wait=lambda *_: None,
    )
    assert [(result.status, result.category) for result in results] == [("falha", "requer humano"), ("ok", "ok")]
    assert "@" not in results[0].detail


class FakeAdvbox:
    writes = True

    def ensure_session(self):
        import os
        from pathlib import Path

        path = Path(os.environ["ADVBOX_SESSION_FILE"])
        assert not path.exists()  # starts from an empty session, never the server's cache
        if FakeAdvbox.writes:
            path.write_text("{}", encoding="utf-8")

    def close(self):
        pass


def test_a_service_logs_in_from_a_scratch_session_file(monkeypatch, tmp_path):
    from jurisync.connectors.advbox import client

    server_file = tmp_path / "advbox-server.json"
    server_file.write_text('{"cookies": []}', encoding="utf-8")
    monkeypatch.setenv("ADVBOX_SESSION_FILE", str(server_file))
    monkeypatch.setattr(client, "AdvboxClient", FakeAdvbox)
    FakeAdvbox.writes = True
    smoke.login(smoke.Target("advbox", "advbox", "password"))
    assert server_file.read_text(encoding="utf-8") == '{"cookies": []}'
    assert smoke.os.environ["ADVBOX_SESSION_FILE"] == str(server_file)
    FakeAdvbox.writes = False  # the check passed on something other than a new login: not ok
    try:
        smoke.login(smoke.Target("advbox", "advbox", "password"))
    except RuntimeError as error:
        assert "no login was proven" in str(error)
    else:
        raise AssertionError("an ADVBOX check without a new session counted as a login")


def test_main_runs_the_targets_and_saves_without_values(monkeypatch, tmp_path):
    loaded = []
    monkeypatch.setattr(smoke, "load_env", loaded.append)
    monkeypatch.setattr(smoke, "targets", lambda only, services=False: targets("trf1-1g"))
    monkeypatch.setattr(smoke, "missing", lambda customer, found, only: [])
    monkeypatch.setattr(
        smoke, "run", lambda found, say, attempt: [smoke.Result("trf1-1g", "password_totp", "ok", seconds=1.0)]
    )
    saved = tmp_path / "antes.json"
    assert smoke.main(["victor", "--save", str(saved)], say=lambda _line: None) == 0
    assert loaded == ["victor"]
    assert '"status": "ok"' in saved.read_text(encoding="utf-8")
    assert "customer" not in json.loads(saved.read_text(encoding="utf-8"))  # the office's name may be the customer's
    assert "victor" not in saved.read_text(encoding="utf-8")


def test_load_env_reads_the_shared_file(monkeypatch):
    from jurisync import customers

    calls = []
    monkeypatch.setattr(customers, "load_env_file", lambda: calls.append("loaded"))
    monkeypatch.delenv("JURISYNC_CUSTOMER", raising=False)
    smoke.load_env("")
    assert calls == ["loaded"]


def test_an_expired_password_stops_nothing():
    """The portal accepted the password and asks for a new one: no refused attempt, so the run goes on."""
    found = [
        shared("tjrj-eproc-1g", "account:same", "host:a"),
        shared("tjrj-eproc-2g", "account:same", "host:b"),
        shared("trt5-1g", "host:c"),
    ]
    tried, results = run_with(found, {"tjrj-eproc-1g": LoginRejected("expired", reason="password_expired")})
    assert tried == ["tjrj-eproc-1g", "tjrj-eproc-2g", "trt5-1g"]
    assert results["tjrj-eproc-1g"].category == "senha expirada"
