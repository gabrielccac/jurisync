"""What follows a refused login: short growing waits per kind of refusal, a budget below the portal's lock limit, and
nothing that lasts for good or needs someone to tell the server."""

import sqlite3
import time

import pytest

from jurisync import portals
from jurisync.core import credentials, errors, login_refusals, session_pool
from jurisync.core.login_refusals import DEFAULT_BUDGET, HOUR, MINUTE, TREATMENTS, Memory, Refusal, after, duration
from jurisync.core.session_pool import REFUSALS, LoginDeferred, LoginFailed, LoginRejected, SessionPool

START = time.mktime((2026, 11, 9, 14, 5, 0, 0, 0, -1))


class Portal:
    """A fake portal that refuses with ``reason`` while it is set, counting what it was sent."""

    def __init__(self):
        self.now, self.sent, self.reason, self.error = START, [], None, LoginRejected
        self.pool = SessionPool(
            self.login, lambda portal, value: value, lambda value: None, wall_clock=lambda: self.now
        )

    def login(self, portal):
        self.sent.append((credentials.tenant(), portal, credentials.env("TJSP_ESAJ_PASSWORD")))
        if self.reason:
            raise self.error(f"{portal} said no", reason=self.reason)
        return object()

    def check(self, portal="tjsp-esaj"):
        self.pool.check(portal)

    def refused(self, portal="tjsp-esaj"):
        """One check that the portal (or the wait) refuses: the error."""
        with pytest.raises(LoginRejected) as raised:
            self.check(portal)
        return raised.value

    def waits(self, times, portal="tjsp-esaj"):
        """Refuse ``times`` in a row, each at the moment the wait before it ends: the waits, in seconds."""
        found = []
        for _ in range(times):
            error = self.refused(portal)
            assert not isinstance(error, LoginDeferred)
            found.append(round(error.retry_at - self.now))
            self.now = error.retry_at
        return found


# --- The treatments ---------------------------------------------------------------------------------------------------


def test_every_refusal_has_a_treatment_and_nothing_else_has():
    assert set(TREATMENTS) == {*REFUSALS, "unexpected"}
    for reason, treatment in TREATMENTS.items():
        assert list(treatment.waits) == sorted(treatment.waits), reason  # they only grow
        assert treatment.waits[-1] <= 6 * HOUR, reason  # and stay short
    assert {reason for reason, treatment in TREATMENTS.items() if treatment.spends} == {
        "credentials_refused",
        "otp_refused",
    }


@pytest.mark.parametrize(
    ("reason", "waits"),
    [
        ("password_expired", [15 * MINUTE, HOUR, 6 * HOUR, 6 * HOUR]),
        ("certificate_refused", [5 * MINUTE, 30 * MINUTE, 2 * HOUR, 2 * HOUR]),
        ("not_registered", [30 * MINUTE, 2 * HOUR, 6 * HOUR, 6 * HOUR]),
        ("blocked", [30 * MINUTE, 2 * HOUR, 6 * HOUR, 6 * HOUR]),
        ("unexpected", [15 * MINUTE, HOUR, 6 * HOUR, 6 * HOUR]),
    ],
)
def test_a_refusal_that_locks_nothing_is_tried_again_a_few_times_a_day(reason, waits):
    portal = Portal()
    portal.reason = reason
    assert portal.waits(4) == waits
    assert len(portal.sent) == 4


def test_a_wrong_password_spends_the_budget_and_then_waits_for_the_window():
    portal = Portal()
    portal.reason = "credentials_refused"
    window = DEFAULT_BUDGET.window
    # Third refusal: three wrong answers in the window, so the next attempt waits for the first one to leave it.
    assert portal.waits(3) == [2 * MINUTE, 15 * MINUTE, window - 17 * MINUTE]
    assert portal.now == START + window
    # Never for good: half a day later the pool tries again by itself, and again at most three times in the window.
    assert portal.waits(3) == [HOUR, HOUR, window - 2 * HOUR]
    assert portal.now == START + 2 * window
    assert len(portal.sent) == 6


def test_refused_codes_spend_two_answers_each():
    portal = Portal()
    portal.reason = "otp_refused"
    window = DEFAULT_BUDGET.window
    assert portal.waits(2) == [5 * MINUTE, window - 5 * MINUTE]  # two logins = four codes, one below a limit of five
    assert len(portal.sent) == 2


def test_a_known_lock_limit_sets_the_portals_budget():
    assert login_refusals.BUDGETS["tjrr-1g"].answers == 3  # Projudi TJRR locks at 5: two are the lawyer's own
    known = login_refusals.Budget(2, HOUR)
    first = after(None, "credentials_refused", "um-portal", START)
    assert first.next_at == START + 2 * MINUTE
    with pytest.MonkeyPatch.context() as patched:
        patched.setitem(login_refusals.BUDGETS, "um-portal", known)
        second = after(first, "credentials_refused", "um-portal", START + 2 * MINUTE)
        assert second.next_at == START + HOUR  # two answers spent within the hour
        other = after(first, "credentials_refused", "outro-portal", START + 2 * MINUTE)
        assert other.next_at == START + 17 * MINUTE


def test_another_kind_of_refusal_starts_its_own_count_and_keeps_the_budget():
    first = after(None, "credentials_refused", "p", START)
    second = after(first, "password_expired", "p", START + 200)
    assert (second.count, second.next_at, second.counted) == (1, START + 200 + 15 * MINUTE, (START,))
    third = after(second, "credentials_refused", "p", START + 5000)
    assert (third.count, third.counted) == (1, (START, START + 5000))


@pytest.mark.parametrize("reason", ["captcha", "portal_unavailable", "code_required", "login_missing"])
def test_what_is_not_a_refusal_of_the_credentials_leaves_no_wait(reason):
    assert after(None, reason, "p", START) is None
    for error in (LoginFailed, LoginRejected):
        portal = Portal()
        portal.reason, portal.error = reason, error
        for _ in range(3):  # sent every time: the next call simply tries again
            with pytest.raises(LoginFailed) as raised:
                portal.check()
            assert raised.value.retry_at is None
        assert len(portal.sent) == 3
        assert session_pool.waits() == []


def test_a_network_failure_leaves_no_wait():
    pool = SessionPool(lambda portal: (_ for _ in ()).throw(ConnectionError("reset")), None, lambda value: None)
    for _ in range(2):
        with pytest.raises(ConnectionError):
            pool.check("tjsp-esaj")
    assert session_pool.waits() == []


# --- What ends a wait -------------------------------------------------------------------------------------------------


def test_while_the_wait_runs_nothing_is_sent_and_the_error_says_when():
    portal = Portal()
    portal.reason = "credentials_refused"
    first = portal.refused()
    assert (first.reason, first.refusals, first.retry_at) == ("credentials_refused", 1, START + 2 * MINUTE)
    portal.now += 60
    held = portal.refused()
    assert isinstance(held, LoginDeferred)
    assert (held.reason, held.refusals, held.retry_at) == ("credentials_refused", 1, START + 2 * MINUTE)
    assert "no new login was attempted" in str(held) and "due in 60 s" in str(held)
    assert len(portal.sent) == 1


def test_only_the_portals_own_credentials_end_its_wait():
    """Reproduces the review's case: three wrong passwords on tjrr-1g, then only another portal's password changes."""
    portal = Portal()
    portal.reason = "credentials_refused"
    tjrr = {"TJRR_1G_USERNAME": "00000000191", "TJRR_1G_PASSWORD": "errada", "PJE_A1_PIN": "0000"}
    with credentials.scope("office-a", {**tjrr, "TJSP_PASSWORD": "a"}):
        for _ in range(3):
            portal.now = portal.refused("tjrr-1g").retry_at
        portal.now -= 5 * HOUR  # inside the budget's wait
        assert isinstance(portal.refused("tjrr-1g"), LoginDeferred)
    for others in ({"TJSP_PASSWORD": "b"}, {"TJSP_PASSWORD": "b", "TRF1_1G_PASSWORD": "nova"}, {"PJE_A1_PIN": "1"}, {}):
        with credentials.scope("office-a", {**tjrr, **others}):
            held = portal.refused("tjrr-1g")
            assert isinstance(held, LoginDeferred), others  # the same wrong password is not sent again
            assert held.refusals == 3
    assert len(portal.sent) == 3
    with credentials.scope("office-a", {**tjrr, "TJRR_1G_PASSWORD": "outra"}):
        error = portal.refused("tjrr-1g")  # what this portal logs in with changed: sent at once
        assert not isinstance(error, LoginDeferred)
        assert error.refusals == 1
    assert len(portal.sent) == 4


def test_the_shared_a1_counts_only_where_the_login_takes_the_certificate():
    """The second review's case: a password portal (tjrr-1g) keeps its signature when only the shared A1 changes; a
    certificate portal, or one that opts in with <PREFIX>_CERT, does not."""
    a1 = {"TJRR_1G_USERNAME": "00000000191", "TJRR_1G_PASSWORD": "errada", "PJE_A1_P12": "a1", "PJE_A1_PIN": "0000"}

    def signatures(values):
        with credentials.scope("office-a", values):
            return {key: login_refusals.signature(key) for key in ("tjrr-1g", "trf5-1g", "stj", "tjgo-1g")}

    for name, value in (("PJE_A1_PIN", "1111"), ("PJE_A1_P12", "outro"), ("JURISYNC_CUSTOMER", "outro")):
        before, after_change = signatures(a1), signatures({**a1, name: value})
        assert before["tjrr-1g"] == after_change["tjrr-1g"], name
        for key in ("trf5-1g", "stj", "tjgo-1g"):
            assert before[key] != after_change[key], (name, key)
    opted = {**a1, "TJRR_1G_CERT": "true"}
    assert signatures(opted)["tjrr-1g"] != signatures({**opted, "PJE_A1_PIN": "1111"})["tjrr-1g"]


def test_a_name_belongs_to_the_portal_with_the_longest_prefix():
    assert portals.login_reads("tjrr-1g", "TJRR_1G_PASSWORD")
    assert not portals.login_reads("tjrr-1g", "TJSP_PASSWORD")
    assert not portals.login_reads("trf6-1g", "TRF6_PJE_1G_PASSWORD")  # another portal's, despite the TRF6_ start
    assert portals.login_reads("trf1-1g", "PJE_AUTH") and portals.login_reads("tjrs-1g", "EPROC_AUTH")
    assert portals.login_reads("tjsp-esaj", "ESAJ_A1_P12") and not portals.login_reads("tjsp-esaj", "PJE_AUTH")
    with credentials.scope("office-a", {}):
        assert all(portals.login_names("stj")(name) for name in portals.SHARED_LOGIN_NAMES)
        assert not any(portals.login_names("tjrr-1g")(name) for name in portals.SHARED_LOGIN_NAMES)
    with credentials.scope("office-a", {"X": "1"}):
        assert login_refusals.signature("nao-e-portal") == credentials.signature()  # unknown key: everything


def test_changed_credentials_end_the_wait_at_once_and_start_the_count_again():
    portal = Portal()
    portal.reason = "credentials_refused"
    with credentials.scope("office-a", {"TJSP_ESAJ_PASSWORD": "errada"}):
        for _ in range(3):
            portal.now = portal.refused().retry_at
        portal.now -= 5 * HOUR  # deep inside the window's wait
        assert isinstance(portal.refused(), LoginDeferred)
    with credentials.scope("office-a", {"TJSP_ESAJ_PASSWORD": "outra-errada"}):
        error = portal.refused()  # sent at once: these credentials were never refused
        assert (error.refusals, round(error.retry_at - portal.now)) == (1, 2 * MINUTE)
    portal.reason = None
    with credentials.scope("office-a", {"TJSP_ESAJ_PASSWORD": "certa"}):
        portal.check()
    assert [password for _tenant, _portal, password in portal.sent] == ["errada"] * 3 + ["outra-errada", "certa"]
    assert session_pool.waits() == []


def test_a_login_that_gets_in_starts_the_count_again():
    portal = Portal()
    portal.reason = "credentials_refused"
    assert portal.waits(2) == [2 * MINUTE, 15 * MINUTE]
    portal.reason = None
    portal.check()  # the portal let it in (the lawyer fixed the account there): nobody told the server
    assert session_pool.waits() == []
    portal.reason = "credentials_refused"
    assert portal.waits(1) == [2 * MINUTE]


def test_offices_and_portals_wait_on_their_own():
    portal = Portal()
    portal.reason = "blocked"
    with credentials.scope("office-a", {}):
        portal.refused("tjsp-esaj")
        assert isinstance(portal.refused("tjsp-esaj"), LoginDeferred)
        assert not isinstance(portal.refused("tjms-esaj"), LoginDeferred)
    with credentials.scope("office-b", {}):
        assert not isinstance(portal.refused("tjsp-esaj"), LoginDeferred)
    assert sorted((row["escritorio"], row["portal"]) for row in session_pool.waits()) == [
        ("office-a", "tjms-esaj"),
        ("office-a", "tjsp-esaj"),
        ("office-b", "tjsp-esaj"),
    ]


def test_every_pool_of_the_process_shares_the_refusals():
    first, second = Portal(), Portal()
    first.reason = "credentials_refused"
    first.refused()
    assert isinstance(second.refused(), LoginDeferred)
    assert second.sent == []


def test_a_state_that_cannot_be_kept_never_costs_a_login(monkeypatch):
    class Broken:
        def __getattr__(self, name):
            raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(session_pool, "refusals", Broken())
    portal = Portal()
    portal.check()
    portal.reason = "credentials_refused"
    assert portal.refused().retry_at is None
    assert session_pool.waits() == []
    assert len(portal.sent) == 2


def test_the_operators_list_names_no_credential():
    portal = Portal()
    portal.reason = "otp_refused"
    with credentials.scope("office-a", {"TJSP_ESAJ_PASSWORD": "segredo-ficticio"}):
        portal.refused()
    (row,) = session_pool.waits(START + 60)
    assert row == {
        "escritorio": "office-a",
        "portal": "tjsp-esaj",
        "motivo": "otp_refused",
        "recusas": 1,
        "recusado": int(START),
        "proxima_tentativa": int(START + 5 * MINUTE),
        "libera_em_s": 4 * MINUTE,
    }
    assert session_pool.waits(START + HOUR)[0]["libera_em_s"] == 0


def test_the_memory_keeps_a_state_only_for_its_credentials():
    kept, refusal = Memory(), Refusal("blocked", 1, START, START + 60)
    kept.put("office-a", "p", "assinatura-1", refusal)
    assert kept.get("office-a", "p", "assinatura-1") == refusal
    assert kept.get("office-b", "p", "assinatura-1") is None
    assert kept.get("office-a", "p", "assinatura-2") is None  # other credentials: forgotten
    assert kept.get("office-a", "p", "assinatura-1") is None
    kept.put("office-a", "p", "assinatura-1", refusal)
    kept.clear("office-a", "p")
    assert kept.all() == []


# --- What the agent reads ---------------------------------------------------------------------------------------------


def step(error, now):
    return errors.login_step(error.reason, False, error.retry_at, now)


def test_the_next_step_says_how_long_why_and_what_ends_the_wait():
    portal = Portal()
    portal.reason = "credentials_refused"
    error = portal.refused()
    said = step(error, portal.now)
    assert said.startswith("aguarde 2 min (até ")
    assert ", horário de Brasília) antes de nova tentativa neste portal; o portal recusou o usuário ou a senha" in said
    assert "Um usuário ou senha corrigido no cadastro do escritório libera na hora." in said
    assert said.endswith("o suporte libera na hora com um novo teste do login.")
    assert "não repita" not in said
    portal.now += 90
    assert step(portal.refused(), portal.now).startswith("aguarde 30 s (até ")
    assert errors.login_step("credentials_refused", False, START + 60, START).startswith(
        f"aguarde 60 s (até {time.strftime('%H:%M', time.gmtime(START + 60 - 3 * HOUR))}, horário de Brasília)"
    )


@pytest.mark.parametrize(
    ("reason", "ends"),
    [
        ("otp_refused", "Um autenticador corrigido no cadastro do escritório libera na hora."),
        ("password_expired", "Depois da troca no portal, a senha nova no cadastro do escritório libera na hora."),
        ("certificate_refused", "Um certificado ou PIN corrigido no cadastro do escritório libera na hora."),
        ("not_registered", "Feito o cadastro no tribunal, a tentativa seguinte entra sozinha, sem avisar o suporte."),
        ("blocked", "Feito o desbloqueio no tribunal, a tentativa seguinte entra sozinha, sem avisar o suporte."),
    ],
)
def test_each_refusal_says_what_resolves_it(reason, ends):
    portal = Portal()
    portal.reason = reason
    said = step(portal.refused(), portal.now)
    assert said.startswith("aguarde ") and ends in said
    assert session_pool.EXPLANATIONS[reason] in said


def test_the_tool_error_of_a_refusal_and_of_a_wait(monkeypatch):
    monkeypatch.setattr(errors.time, "time", lambda: START)
    portal = Portal()
    portal.reason = "password_expired"
    for kind in (LoginRejected, LoginDeferred):
        error = portal.refused()
        assert type(error) is kind
        problem = errors.describe(error)
        assert (problem.code, problem.retryable, problem.actor) == ("password_expired", False, errors.USER)
        assert problem.next_step.startswith("aguarde ") and "senha expirada" in problem.next_step
    with credentials.scope("office-a", {}):
        portal.reason = "credentials_refused"
        problem = errors.describe(portal.refused())
    assert problem.next_step.startswith("aguarde 2 min (até ")
    assert "peça ao suporte para conferir o login configurado" in problem.next_step  # hosted: support holds the vault


def test_a_login_error_the_pool_did_not_time_keeps_the_plain_step():
    problem = errors.describe(LoginRejected("code refused", reason="otp_refused"))
    assert problem.next_step.startswith("não repita agora; o código do autenticador foi recusado")
    assert errors.describe(LoginFailed("offline", reason="portal_unavailable")).next_step.startswith(
        "tente de novo em alguns minutos; "
    )


def test_durations_read_as_a_person_says_them():
    assert [duration(seconds) for seconds in (0.2, 21, 89, 90, 119.5, 15 * MINUTE, 89 * MINUTE)] == [
        "1 s",
        "21 s",
        "89 s",
        "2 min",
        "2 min",
        "15 min",
        "89 min",
    ]
    assert [duration(seconds) for seconds in (90 * MINUTE, 6 * HOUR, 12 * HOUR - 17 * MINUTE)] == [
        "1 h 30 min",
        "6 h",
        "11 h 43 min",
    ]
