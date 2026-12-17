"""Authenticator codes another service gives (``otp-source://``): fictitious accounts and codes only."""

from types import SimpleNamespace

import pytest

from jurisync import portals, registry
from jurisync.connectors.juridiq import authenticator
from jurisync.connectors.juridiq.api import JuridiqError, JuridiqLoginMissing
from jurisync.core import credentials, login_refusals, totp
from jurisync.core.session_pool import LoginFailed, LoginRejected

URI = "otp-source://juridiq?account=TJMG%20%28EPROC%29"
ACCOUNT = totp.parse_accounts(URI)[0]
NOW = 1_800_000_000.0  # the start of a 30 s window


class Source:
    def __init__(self, monkeypatch, *answers):
        self.answers, self.asked = list(answers), []
        monkeypatch.setattr(totp, "external_code", self)

    def __call__(self, source, account):
        self.asked.append((source, account))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_the_value_names_the_source_and_the_account():
    assert (ACCOUNT["source"], ACCOUNT["name"], ACCOUNT["secret"], ACCOUNT["type"]) == (
        "juridiq",
        "TJMG (EPROC)",
        "",
        "totp",
    )
    for wrong in ("otp-source://juridiq", "otp-source://?account=PJE", "otp-source://juridiq?account="):
        with pytest.raises(ValueError, match="otp-source"):
            totp.parse_accounts(wrong)
    with pytest.raises(ValueError, match="not its key"):
        totp.totp(ACCOUNT)


def test_a_profile_choice_left_from_the_old_export_does_not_matter():
    env = {"OTP_PROFILE_INDEX": "0", "OTP_PROFILE_MATCH": "Eproc/TJMG", "2FA_DATA": URI}
    portal = SimpleNamespace(env_prefix="X", env=lambda name: env.get(name, ""), env_name=lambda name: f"X_{name}")
    assert totp.configured_account(portal)["source"] == "juridiq"


def test_the_current_code_is_asked_once_and_its_window_is_seen(monkeypatch):
    source = Source(monkeypatch, ("123456", 25))
    with totp.generated_windows() as windows:
        assert totp.fresh_code(ACCOUNT, clock=lambda: NOW + 5, sleep=pytest.fail) == "123456"
    assert source.asked == [("juridiq", "TJMG (EPROC)")]
    assert windows == [NOW // 30]


def test_a_code_about_to_expire_waits_for_the_next(monkeypatch):
    slept = []
    Source(monkeypatch, ("222222", 29))
    assert totp.fresh_code(ACCOUNT, clock=lambda: NOW + 27, sleep=slept.append) == "222222"
    assert slept == [4]
    # The service's clock runs ahead: here the window looks fresh, there it is ending.
    Source(monkeypatch, ("111111", 3), ("222222", 29))
    assert totp.fresh_code(ACCOUNT, clock=lambda: NOW + 15, sleep=slept.append) == "222222"
    assert slept == [4, 4]


def test_a_source_that_fails_sends_nothing_to_the_court(monkeypatch):
    Source(monkeypatch, LoginFailed("down", reason="portal_unavailable"))
    sent = []
    with pytest.raises(LoginFailed) as caught:
        totp.answer_code("form", ACCOUNT, lambda page: page, lambda *args: sent.append(args), label="X")
    assert not sent
    assert not isinstance(caught.value, LoginRejected)
    assert not login_refusals.SPENDS.get(caught.value.reason)
    Source(monkeypatch, ("<html>", 20))
    with pytest.raises(LoginFailed, match="did not answer"):
        totp.current_code(ACCOUNT)


def test_the_source_is_another_secret_for_the_accounts_budget():
    def secret(data):
        values = {"PJE_1G_USERNAME": "00000000191", "PJE_1G_PASSWORD": "fake", "PJE_1G_2FA_DATA": data}
        values["PJE_1G_AUTH"] = "password_totp"
        with credentials.scope("office", values, {}):
            account = portals.login_account("trf1-1g")
        assert account is not None
        return account

    old, new = secret("JBSWY3DPEHPK3PXP"), secret("otp-source://juridiq?account=PJE")
    assert old != new


def test_the_registry_finds_the_source(monkeypatch):
    monkeypatch.setattr(authenticator, "current_code", lambda account: (account, 9.0))
    assert portals.totp.external_code is not None
    assert portals.totp.external_code("juridiq", "PJE") == ("PJE", 9.0)
    for other in ("advbox", "desconhecido"):
        with pytest.raises(LoginFailed, match="not a source") as caught:
            registry.external_code(other, "PJE")
        assert caught.value.reason == "login_missing"


class Api:
    accounts = [
        {"id": "a1", "issuer": "PJE", "label": "PJE"},
        {"id": "b2", "issuer": "TRF 2 (EPROC)", "label": "TRF 2 (EPROC)"},
        {"id": "c3", "issuer": "Repetida", "label": "x"},
        {"id": "d4", "issuer": "Repetida", "label": "y"},
    ]
    code = {"code": "012345", "secondsRemaining": 17}

    def __init__(self):
        self.paths = []

    def json(self, path):
        self.paths.append(path)
        answer = self.accounts if path == "/authenticator/accounts" else self.code
        if isinstance(answer, Exception):
            raise answer
        return answer

    def close(self):
        self.paths.append("closed")


def test_juridiq_gives_the_code_of_the_named_account(monkeypatch):
    api = Api()
    monkeypatch.setattr(authenticator, "JuridiqApi", lambda: api)
    assert authenticator.current_code("pje") == ("012345", 17.0)
    assert api.paths == ["/authenticator/accounts", "/authenticator/accounts/a1/code", "closed"]


@pytest.mark.parametrize("name", ["PJ", "Repetida", "nenhuma"])
def test_juridiq_never_guesses_the_account(monkeypatch, name):
    api = Api()
    monkeypatch.setattr(authenticator, "JuridiqApi", lambda: api)
    with pytest.raises(LoginFailed, match="no code was sent") as caught:
        authenticator.current_code(name)
    assert caught.value.reason == "login_missing"
    assert api.paths == ["/authenticator/accounts", "closed"]


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (JuridiqError("x", 401), "login_missing"),
        (JuridiqError("x", 429), "portal_unavailable"),
        (JuridiqError("x", 500), "portal_unavailable"),
        (JuridiqLoginMissing("x"), "login_missing"),
        ({"code": "1"}, "portal_unavailable"),
        ("<html>", "portal_unavailable"),
    ],
)
def test_juridiq_failures_are_not_the_courts(monkeypatch, answer, reason):
    api = Api()
    api.code = answer
    monkeypatch.setattr(authenticator, "JuridiqApi", lambda: api)
    with pytest.raises(LoginFailed, match="Juridiq") as caught:
        authenticator.current_code("PJE")
    assert caught.value.reason == reason
    assert api.paths[-1] == "closed"
