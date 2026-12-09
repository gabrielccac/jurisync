"""What follows a refused login: no call ever waits for a time, and only wrong passwords and codes spend a budget below
the portal's lock limit, which suspends those credentials until they change or a login gets in."""

import sqlite3
import time

import pytest

from jurisync import portals
from jurisync.core import credentials, errors, login_refusals, session_pool
from jurisync.core.login_refusals import DEFAULT_BUDGET, SPENDS, Memory, Refusal, after
from jurisync.core.session_pool import REFUSALS, LoginDeferred, LoginFailed, LoginRejected, SessionPool

START = time.mktime((2026, 11, 9, 14, 5, 0, 0, 0, -1))
HOUR = 3600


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
        """One check that the portal (or the spent budget) refuses: the error."""
        with pytest.raises(LoginRejected) as raised:
            self.check(portal)
        return raised.value

    def suspensions(self, times, portal="tjsp-esaj"):
        """Check ``times`` in a row, a moment apart: whether each one was held back (nothing sent)."""
        found = []
        for _ in range(times):
            found.append(isinstance(self.refused(portal), LoginDeferred))
            self.now += 1
        return found


# --- What each refusal spends -----------------------------------------------------------------------------------------


def test_every_refusal_is_kept_and_only_wrong_answers_spend():
    assert set(SPENDS) == {*REFUSALS, "unexpected"}
    assert {reason for reason, spends in SPENDS.items() if spends} == {"credentials_refused", "otp_refused"}


@pytest.mark.parametrize(
    "reason", ["password_expired", "certificate_refused", "not_registered", "blocked", "unexpected"]
)
def test_a_refusal_that_locks_nothing_is_tried_again_on_every_call(reason):
    portal = Portal()
    portal.reason = reason
    assert portal.suspensions(6) == [False] * 6
    assert len(portal.sent) == 6  # no wait: every call logs in for real
    for error in (portal.refused(),):
        assert (error.reason, error.suspended, error.refusals) == (reason, False, 7)


def test_wrong_passwords_spend_the_budget_and_then_the_same_password_is_not_sent_again():
    portal = Portal()
    portal.reason = "credentials_refused"
    assert DEFAULT_BUDGET.answers == 3
    first, second, third = portal.refused(), portal.refused(), portal.refused()
    assert (first.suspended, second.suspended, third.suspended) == (False, False, True)
    assert third.refusals == 3
    # No window: a day or a month later the same wrong password is still not sent.
    for later in (HOUR, 24 * HOUR, 30 * 24 * HOUR):
        portal.now = START + later
        held = portal.refused()
        assert isinstance(held, LoginDeferred) and held.suspended
    assert len(portal.sent) == 3


def test_refused_codes_spend_two_answers_each():
    portal = Portal()
    portal.reason = "otp_refused"
    first, second = portal.refused(), portal.refused()
    assert (first.suspended, second.suspended) == (False, True)  # two logins = four codes, one below a limit of five
    assert isinstance(portal.refused(), LoginDeferred)
    assert len(portal.sent) == 2


def test_a_known_lock_limit_sets_the_portals_budget():
    assert login_refusals.BUDGETS["tjrr-1g"].answers == 3  # Projudi TJRR locks at 5: two are the lawyer's own
    first = after(None, "credentials_refused", START)
    second = after(first, "credentials_refused", START + 60)
    assert not login_refusals.spent(second.counted, "um-portal")
    with pytest.MonkeyPatch.context() as patched:
        patched.setitem(login_refusals.BUDGETS, "um-portal", login_refusals.Budget(2))
        assert login_refusals.spent(second.counted, "um-portal")
        assert not login_refusals.spent(second.counted, "outro-portal")


def test_another_kind_of_refusal_starts_its_own_count_and_keeps_the_budget():
    first = after(None, "credentials_refused", START)
    second = after(first, "password_expired", START + 200)
    assert second == Refusal("password_expired", 1, START + 200, (START,))
    third = after(second, "credentials_refused", START + 5000)
    assert (third.count, third.counted) == (1, (START, START + 5000))
    assert after(third, "otp_refused", START + 6000, spends=1).counted == (START, START + 5000, START + 6000)


@pytest.mark.parametrize("reason", ["captcha", "portal_unavailable", "code_required", "login_missing"])
def test_what_is_not_a_refusal_of_the_credentials_leaves_no_state(reason):
    assert after(None, reason, START) is None
    for error in (LoginFailed, LoginRejected):
        portal = Portal()
        portal.reason, portal.error = reason, error
        for _ in range(3):  # sent every time: the next call simply tries again
            with pytest.raises(LoginFailed) as raised:
                portal.check()
            assert raised.value.suspended is False
        assert len(portal.sent) == 3
        assert session_pool.refused_logins() == []


def test_a_network_failure_leaves_no_state():
    pool = SessionPool(lambda portal: (_ for _ in ()).throw(ConnectionError("reset")), None, lambda value: None)
    for _ in range(2):
        with pytest.raises(ConnectionError):
            pool.check("tjsp-esaj")
    assert session_pool.refused_logins() == []


# --- What lifts a suspension ------------------------------------------------------------------------------------------


def test_a_suspension_sends_nothing_and_the_error_says_why():
    portal = Portal()
    portal.reason = "credentials_refused"
    for _ in range(3):
        portal.refused()
    held = portal.refused()
    assert isinstance(held, LoginDeferred)
    assert (held.reason, held.refusals, held.suspended) == ("credentials_refused", 3, True)
    assert "no new login was attempted" in str(
        held
    ) and "3 wrong answers of these credentials were counted (last: credentials_refused)" in str(held)
    assert "suspended so the court does not lock the account" in str(held)
    assert len(portal.sent) == 3


def test_only_the_portals_own_credentials_lift_its_suspension():
    """Reproduces the review's case: three wrong passwords on tjrr-1g, then only another portal's password changes."""
    portal = Portal()
    portal.reason = "credentials_refused"
    tjrr = {"TJRR_1G_USERNAME": "00000000191", "TJRR_1G_PASSWORD": "errada", "PJE_A1_PIN": "0000"}
    with credentials.scope("office-a", {**tjrr, "TJSP_PASSWORD": "a"}):
        for _ in range(3):
            portal.refused("tjrr-1g")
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
        assert (error.refusals, error.suspended) == (1, False)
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


def test_changed_credentials_lift_the_suspension_at_once_and_start_the_count_again():
    portal = Portal()
    portal.reason = "credentials_refused"
    with credentials.scope("office-a", {"TJSP_ESAJ_PASSWORD": "errada"}):
        assert portal.suspensions(4) == [False, False, False, True]
    with credentials.scope("office-a", {"TJSP_ESAJ_PASSWORD": "outra-errada"}):
        error = portal.refused()  # sent at once: these credentials were never refused
        assert (error.refusals, error.suspended) == (1, False)
    portal.reason = None
    with credentials.scope("office-a", {"TJSP_ESAJ_PASSWORD": "certa"}):
        portal.check()
    assert [password for _tenant, _portal, password in portal.sent] == ["errada"] * 3 + ["outra-errada", "certa"]
    assert session_pool.refused_logins() == []


def test_a_login_that_gets_in_starts_the_count_again():
    portal = Portal()
    portal.reason = "credentials_refused"
    assert portal.suspensions(2) == [False, False]
    portal.reason = None
    portal.check()  # the portal let it in (the lawyer fixed the account there): nobody told the server
    assert session_pool.refused_logins() == []
    portal.reason = "credentials_refused"
    assert portal.suspensions(4) == [False, False, False, True]


def test_a_refusal_that_spends_nothing_keeps_the_count_but_never_suspends():
    portal = Portal()
    portal.reason = "credentials_refused"
    assert portal.suspensions(2) == [False, False]
    portal.reason = "password_expired"  # the password was right after all, and expired
    assert portal.suspensions(3) == [False, False, False]
    (row,) = session_pool.refused_logins()
    assert (row["motivo"], row["respostas_erradas"], row["suspenso"]) == ("password_expired", 2, False)


def test_offices_and_portals_are_counted_on_their_own():
    portal = Portal()
    portal.reason = "credentials_refused"
    with credentials.scope("office-a", {}):
        for _ in range(3):
            portal.refused("tjsp-esaj")
        assert isinstance(portal.refused("tjsp-esaj"), LoginDeferred)
        assert not isinstance(portal.refused("tjms-esaj"), LoginDeferred)
    with credentials.scope("office-b", {}):
        assert not isinstance(portal.refused("tjsp-esaj"), LoginDeferred)
    assert sorted((row["escritorio"], row["portal"], row["suspenso"]) for row in session_pool.refused_logins()) == [
        ("office-a", "tjms-esaj", False),
        ("office-a", "tjsp-esaj", True),
        ("office-b", "tjsp-esaj", False),
    ]


def test_every_pool_of_the_process_shares_the_refusals():
    first, second = Portal(), Portal()
    first.reason = "credentials_refused"
    for _ in range(3):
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
    assert portal.refused().suspended is False
    assert session_pool.refused_logins() == []
    assert len(portal.sent) == 2


def test_the_operators_list_names_no_credential():
    portal = Portal()
    portal.reason = "otp_refused"
    with credentials.scope("office-a", {"TJSP_ESAJ_PASSWORD": "segredo-ficticio"}):
        portal.refused()
    (row,) = session_pool.refused_logins()
    assert row == {
        "escritorio": "office-a",
        "portal": "tjsp-esaj",
        "motivo": "otp_refused",
        "recusas": 1,
        "recusado": int(START),
        "respostas_erradas": 2,
        "cota": 3,
        "suspenso": False,
        "conta_sso": False,
    }


def test_the_memory_keeps_a_state_only_for_its_credentials():
    kept, refusal = Memory(), Refusal("blocked", 1, START)
    kept.put("office-a", "p", "assinatura-1", refusal)
    assert kept.get("office-a", "p", "assinatura-1") == refusal
    assert kept.get("office-b", "p", "assinatura-1") is None
    assert kept.get("office-a", "p", "assinatura-2") is None  # other credentials: forgotten
    assert kept.get("office-a", "p", "assinatura-1") is None
    kept.put("office-a", "p", "assinatura-1", refusal)
    kept.clear("office-a", "p")
    assert kept.all() == []


# --- One account at a shared SSO, one budget ----------------------------------------------------------------------------

# One lawyer (fictitious CPF) with the same wrong password stored for three PJe behind the PDPJ's national SSO, written
# as each court's form takes it.
PDPJ = {
    "TRF1_1G_USERNAME": "000.000.001-91",
    "TRF1_1G_PASSWORD": "senha-ficticia-errada",
    "TRF3_1G_USERNAME": "00000000191",
    "TRF3_1G_PASSWORD": "senha-ficticia-errada",
    "TJBA_1G_USERNAME": "000.000.001-91",
    "TJBA_1G_PASSWORD": "senha-ficticia-errada",
}


def test_wrong_answers_on_portals_of_one_pdpj_account_spend_one_budget():
    portal = Portal()
    portal.reason = "credentials_refused"
    with credentials.scope("office-a", PDPJ):
        assert len({login_refusals.account(key) for key in ("trf1-1g", "trf3-1g", "tjba-1g")}) == 1  # one CPF
        first, second, third = portal.refused("trf1-1g"), portal.refused("trf3-1g"), portal.refused("tjba-1g")
        assert (first.suspended, second.suspended, third.suspended) == (False, False, True)
        assert third.shared_account and third.refusals == 3
        for key in ("trf1-1g", "trf3-1g", "tjba-1g"):  # not one more wrong password on that account
            held = portal.refused(key)
            assert isinstance(held, LoginDeferred), key
            assert held.shared_account and held.refusals == 3
        said = step(held)
        assert said.startswith(
            "a senha guardada para esta conta do SSO nacional do PDPJ, a mesma nos outros PJe que entram por ele, foi "
            "recusada, e a conta já soma 3 respostas erradas; novas tentativas com ela foram suspensas para o tribunal "
            "não travar a conta"
        )
        (row,) = session_pool.refused_logins()  # one account, one row, named by its SSO and not by the CPF
        assert (row["portal"], row["respostas_erradas"], row["suspenso"], row["conta_sso"]) == (
            "sso.cloud.pje.jus.br/realms/pje",
            3,
            True,
            True,
        )
        assert "00000000191" not in str(row) and "000.000.001-91" not in str(row)
    assert len(portal.sent) == 3


def test_refused_codes_on_two_portals_of_one_pdpj_account_spend_its_budget():
    portal = Portal()
    portal.reason = "otp_refused"
    with credentials.scope("office-a", PDPJ):
        assert not portal.refused("trf1-1g").suspended
        assert portal.refused("trf3-1g").suspended  # four codes on one account
        assert isinstance(portal.refused("tjba-1g"), LoginDeferred)
    assert len(portal.sent) == 2


def test_a_new_password_on_one_portal_is_sent_and_the_refused_one_stays_held():
    portal = Portal()
    portal.reason = "credentials_refused"
    with credentials.scope("office-a", PDPJ):
        for key in ("trf1-1g", "trf3-1g", "tjba-1g"):
            portal.refused(key)
    with credentials.scope("office-a", {**PDPJ, "TJBA_1G_PASSWORD": "senha-ficticia-nova"}):
        fresh = portal.refused("tjba-1g")  # a secret the account never refused: sent at once
        assert not isinstance(fresh, LoginDeferred) and fresh.suspended  # wrong too: now held as well
        assert isinstance(portal.refused("tjba-1g"), LoginDeferred)
        assert isinstance(portal.refused("trf1-1g"), LoginDeferred)  # still the first refused password
    assert len(portal.sent) == 4


def test_two_refused_passwords_of_one_account_are_never_sent_in_turns():
    """Two portals holding two different wrong passwords for one account: each is sent until the budget is spent,
    then neither again, instead of one releasing the other."""
    portal = Portal()
    portal.reason = "credentials_refused"
    with credentials.scope("office-a", {**PDPJ, "TJBA_1G_PASSWORD": "outra-senha-ficticia"}):
        portal.refused("trf1-1g")
        portal.refused("tjba-1g")
        assert portal.refused("trf1-1g").suspended
        assert portal.suspensions(6, "tjba-1g") == [True] * 6
        assert isinstance(portal.refused("trf3-1g"), LoginDeferred)
    assert len(portal.sent) == 3


def test_the_updated_password_that_gets_in_ends_the_account_state():
    portal = Portal()
    portal.reason = "credentials_refused"
    with credentials.scope("office-a", PDPJ):
        for key in ("trf1-1g", "trf3-1g", "tjba-1g"):
            portal.refused(key)
    portal.reason = None
    with credentials.scope("office-a", {**PDPJ, "TJBA_1G_PASSWORD": "senha-ficticia-certa"}):
        portal.check("tjba-1g")  # updated in the office's credentials: sent at once, and it gets in
        assert session_pool.refused_logins() == []
        portal.check("trf1-1g")  # the account's state is over for every portal
    assert len(portal.sent) == 5


def test_a_login_that_gets_in_ends_the_count_of_its_account():
    portal = Portal()
    portal.reason = "credentials_refused"
    with credentials.scope("office-a", PDPJ):
        portal.refused("trf1-1g")
        portal.refused("trf3-1g")
        portal.reason = None
        portal.check("tjba-1g")  # the same password got in: the account's count is over
        assert session_pool.refused_logins() == []
        portal.reason = "credentials_refused"
        assert not portal.refused("trf1-1g").suspended


def test_other_users_and_portals_outside_the_sso_count_on_their_own():
    portal = Portal()
    portal.reason = "credentials_refused"
    other = {**PDPJ, "TJBA_1G_USERNAME": "000.000.002-72"}
    with credentials.scope("office-a", {**other, "TRF6_PJE_1G_USERNAME": "000.000.001-91", "TJSP_ESAJ_PASSWORD": "x"}):
        assert login_refusals.account("trf6-pje-1g") is None  # its own login page, no SSO
        assert login_refusals.account("trf5-legacy") is None  # PJe 1.x
        assert login_refusals.account("tjsp-esaj") is None
        portal.refused("trf1-1g")
        portal.refused("trf3-1g")
        for key in ("tjba-1g", "tjsp-esaj", "trf6-pje-1g"):
            assert not portal.refused(key).suspended, key
    with credentials.scope("office-b", PDPJ):  # another office: its own count
        assert not portal.refused("trf1-1g").suspended


def test_the_account_of_a_certificate_login_without_a_user_is_its_certificate():
    a1 = {"PJE_A1_P12": "certificado-ficticio", "PJE_A1_PIN": "0000"}
    with credentials.scope("office-a", {**a1, "TRF5_1G_2FA_DATA": "x", "TRF5_TRU_2FA_DATA": "x"}):
        trf5, tru = login_refusals.account("trf5-1g"), login_refusals.account("trf5-tru")
        assert trf5 is not None and trf5 == tru
    with credentials.scope("office-a", {**a1, "PJE_A1_P12": "outro", "TRF5_1G_2FA_DATA": "x"}):
        other = login_refusals.account("trf5-1g")
        assert other is not None and other.key != trf5.key
    with credentials.scope("office-a", {"TRF1_1G_PASSWORD": "x"}):
        assert login_refusals.account("trf1-1g") is None  # neither a user nor a certificate: the portal's own


# --- What the agent reads ---------------------------------------------------------------------------------------------


def step(error):
    return errors.login_step(error.reason, False, error.suspended, error.refusals, shared_account=error.shared_account)


def test_no_next_step_ever_says_to_wait():
    for reason in (*REFUSALS, "unexpected"):
        for suspended in (False, True):
            said = errors.login_step(reason, False, suspended, 3)
            assert "aguarde" not in said and "horário de Brasília" not in said and "até " not in said, said


def test_a_suspension_says_how_many_refusals_why_and_what_lifts_it():
    portal = Portal()
    portal.reason = "credentials_refused"
    for _ in range(3):
        error = portal.refused()
    said = step(error)
    assert said.startswith(
        "a senha guardada para este portal foi recusada 3 vezes e novas tentativas com ela foram suspensas para o "
        "tribunal não travar a conta; o portal recusou o usuário ou a senha"
    )
    assert "Atualizar o usuário ou a senha no cadastro do escritório libera na hora." in said
    assert said.endswith("o suporte libera na hora com um novo teste do login.")
    assert step(portal.refused()) == said  # held back: the same words

    codes = Portal()
    codes.reason = "otp_refused"
    codes.refused("tjms-esaj")
    said = step(codes.refused("tjms-esaj"))
    assert said.startswith("o código do autenticador guardado para este portal foi recusado 4 vezes e novas tentativas")
    assert "com ele foram suspensas" in said and "Atualizar o autenticador no cadastro do escritório" in said


def test_a_refusal_before_the_suspension_says_what_resolves_it():
    portal = Portal()
    portal.reason = "credentials_refused"
    said = step(portal.refused())
    assert said == (
        "não repita agora; o portal recusou o usuário ou a senha: confira o login configurado. "
        "Um usuário ou senha corrigido no cadastro do escritório vale já na próxima chamada."
    )


@pytest.mark.parametrize(
    ("reason", "resolves"),
    [
        ("otp_refused", "Um autenticador corrigido no cadastro do escritório vale já na próxima chamada."),
        (
            "password_expired",
            "Depois da troca no portal, a senha nova no cadastro do escritório vale já na próxima chamada.",
        ),
        (
            "certificate_refused",
            "Um certificado ou PIN corrigido no cadastro do escritório vale já na próxima chamada.",
        ),
        ("not_registered", "Feito o cadastro no tribunal, a próxima chamada entra sozinha, sem avisar o suporte."),
        ("blocked", "Feito o desbloqueio no tribunal, a próxima chamada entra sozinha, sem avisar o suporte."),
    ],
)
def test_each_refusal_says_what_resolves_it(reason, resolves):
    portal = Portal()
    portal.reason = reason
    said = step(portal.refused())
    assert resolves in said
    assert session_pool.EXPLANATIONS[reason] in said


def test_the_tool_error_of_a_refusal_and_of_a_suspension():
    portal = Portal()
    portal.reason = "password_expired"
    for _ in range(4):  # never held back
        error = portal.refused()
        assert type(error) is LoginRejected
        problem = errors.describe(error)
        assert (problem.code, problem.retryable, problem.actor) == ("password_expired", False, errors.USER)
        assert problem.next_step.startswith("não repita agora; senha expirada")
    with credentials.scope("office-a", {}):
        portal.reason = "credentials_refused"
        for _ in range(3):
            portal.refused()
        held = portal.refused()
        assert type(held) is LoginDeferred
        problem = errors.describe(held)
    assert problem.code == "credentials_refused" and not problem.retryable
    assert problem.next_step.startswith("a senha guardada para este portal foi recusada 3 vezes")
    assert "peça ao suporte para conferir o login configurado" in problem.next_step  # hosted: support holds the vault


def test_a_login_error_the_pool_did_not_count_keeps_the_plain_step():
    problem = errors.describe(LoginRejected("code refused", reason="otp_refused"))
    assert problem.next_step.startswith("não repita agora; o código do autenticador foi recusado")
    assert errors.describe(LoginFailed("offline", reason="portal_unavailable")).next_step.startswith(
        "tente de novo em alguns minutos; "
    )


def test_two_portals_of_one_account_checked_at_once_send_one_login_at_a_time():
    import threading

    inside, release, order = threading.Event(), threading.Event(), []

    def login(portal):
        order.append(("in", portal))
        if portal == "trf1-1g":
            inside.set()
            release.wait(5)
        order.append(("out", portal))
        raise LoginRejected(f"{portal} said no", reason="credentials_refused")

    pool = SessionPool(login, lambda portal, value: value, lambda value: None)

    def check(portal):
        with credentials.scope("office-a", PDPJ), pytest.raises(LoginRejected):
            pool.check(portal)

    first = threading.Thread(target=check, args=("trf1-1g",))
    first.start()
    assert inside.wait(5)
    second = threading.Thread(target=check, args=("trf3-1g",))
    second.start()
    second.join(0.3)
    assert order == [("in", "trf1-1g")]  # the other portal of the account waits for this login's answer
    release.set()
    first.join(5)
    second.join(5)
    assert order == [("in", "trf1-1g"), ("out", "trf1-1g"), ("in", "trf3-1g"), ("out", "trf3-1g")]


def test_a_portal_row_written_before_the_account_budget_still_counts():
    """Before the deploy a PJe's wrong answers were kept under the portal; they count towards its account's budget,
    and fold into it at the next refusal."""
    portal = Portal()
    portal.reason = "credentials_refused"
    with credentials.scope("office-a", PDPJ):
        old = Refusal("credentials_refused", 2, START, (START, START + 1))
        session_pool.refusals.put("office-a", "trf1-1g", login_refusals.signature("trf1-1g"), old)
        third = portal.refused("trf3-1g")  # the same account: 2 + 1
        assert third.suspended
        assert isinstance(portal.refused("trf1-1g"), LoginDeferred)
        (row,) = session_pool.refused_logins()  # folded: the portal's row is gone, the account holds the three
        assert (row["portal"], row["respostas_erradas"]) == ("sso.cloud.pje.jus.br/realms/pje", 3)
    assert len(portal.sent) == 1
