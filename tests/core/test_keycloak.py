"""core.keycloak and core.a3 are the one place the Keycloak pages and the A3 token are known; every connector that
logs in through Keycloak (PJe, JPe, Eproc, Projudi) or with the A3 (PJe, Eproc) reads them from there."""

import ast
import pathlib
import re

import pytest
from bs4 import BeautifulSoup

from jurisync.core import keycloak
from jurisync.core.session_pool import LoginFailed, LoginRejected

CONNECTORS = pathlib.Path(__file__).resolve().parents[2] / "src" / "jurisync" / "connectors"
KEYCLOAK_USERS = ("pje", "jpe", "eproc", "projudi")


def page(form_id, body=""):
    return f'<html><form id="{form_id}" action="/auth/realms/pje/login-actions/x">{body}</form></html>'


def test_form_ids_of_each_step():
    assert keycloak.find_form(page(keycloak.OTP_FORM), keycloak.OTP_FORM) is not None
    assert keycloak.find_form(page(keycloak.LOGIN_FORM), keycloak.OTP_FORM) is None
    assert keycloak.find_form(None, keycloak.OTP_FORM) is None


@pytest.mark.parametrize(
    ("attrs", "unescape", "expected"),
    [
        ("", False, "https://sso.example/realm/login"),
        ('action=""', False, "https://sso.example/realm/login"),
        ('action="step?a=1&amp;b=2"', False, "https://sso.example/realm/step?a=1&b=2"),
        ('action="/step?a=1&amp;amp;b=2"', False, "https://sso.example/step?a=1&amp;b=2"),
        ('action="/step?a=1&amp;amp;b=2"', True, "https://sso.example/step?a=1&b=2"),
    ],
)
def test_resolve_form_action(attrs, unescape, expected):
    form = keycloak.find_form(f'<form id="loginForm" {attrs}></form>', "loginForm")
    assert keycloak.resolve_form_action(form, "https://sso.example/realm/login", unescape=unescape) == expected


@pytest.mark.parametrize("form_id", keycloak.ACCOUNT_ACTION_FORMS)
def test_account_action_form_requires_manual_completion(form_id):
    html = page(form_id)
    assert keycloak.has_account_action_form(BeautifulSoup(html, "html.parser"))
    error = keycloak.credential_refusal(html)
    assert not isinstance(error, LoginRejected)
    assert not error.flow_error
    assert "manual account action" in str(error)


def test_login_form_is_not_an_account_action():
    assert not keycloak.has_account_action_form(BeautifulSoup(page(keycloak.LOGIN_FORM), "html.parser"))


@pytest.mark.parametrize(
    ("html", "form_id"),
    [(page("loginForm"), "loginForm"), (page("kc-form-login"), "kc-form-login"), ("<p>other</p>", "kc-form-login")],
)
def test_login_form_of_the_trf_and_pdpj_themes(html, form_id):
    assert keycloak.login_form_id(html) == form_id


def test_pdpj_theme_gets_the_cpf_as_digits_and_the_trf_theme_as_configured():
    form = keycloak.credentials_form("000.000.001-91", "Fict1cia", keycloak.LOGIN_FORM)
    assert form == {"username": "00000000191", "password": "Fict1cia", "pjeoffice-code": "", "phrase": ""}
    assert keycloak.credentials_form("000.000.001-91", "x", keycloak.TRF_LOGIN_FORM)["username"] == "000.000.001-91"


@pytest.mark.parametrize(
    ("alert", "reason"),
    [
        ("Usuário ou senha inválidos.", "credentials_refused"),
        ("Invalid username or password.", "credentials_refused"),
        ("Senha expirada.", "password_expired"),
        ("Conta desativada.", "blocked"),
    ],
)
def test_refusals_of_each_theme_are_login_rejected(alert, reason):
    for theme in (
        '<span id="input-error">{}</span>',
        '<div class="alert-error"><span class="kc-feedback-text">{}</span></div>',
    ):
        error = keycloak.credential_refusal(theme.format(alert))
        assert isinstance(error, LoginRejected)
        assert error.reason == reason


def test_a_broken_flow_is_not_a_refusal_and_identifiers_never_leave():
    error = keycloak.credential_refusal('<p id="kc-error-message">Cookie não encontrado para 000.000.001-91</p>')
    assert not isinstance(error, LoginRejected)
    assert isinstance(error, LoginFailed)
    assert error.flow_error
    assert "000.000.001-91" not in str(error)


JBOSS_401 = (
    "JBWEB000065: HTTP Status 401 - JBWEB000065: HTTP Status 401 - JBWEB000064: type JBWEB000067: Status report "
    "JBWEB000068: message JBWEB000069: description JBWEB000120: This request requires HTTP authentication."
)


def test_the_court_jboss_401_page_inside_the_sso_alert_is_not_registered():
    error = keycloak.credential_refusal(f'<p id="kc-error-message">{JBOSS_401} 000.000.001-91</p>')
    assert isinstance(error, LoginRejected)
    assert error.reason == "not_registered"
    assert "000.000.001-91" not in str(error)


def test_the_same_words_without_the_jboss_status_page_are_not_a_refusal():
    page = '<p id="kc-error-message">This request requires HTTP authentication.</p>'
    error = keycloak.credential_refusal(page)
    assert not isinstance(error, LoginRejected)
    assert error.reason == "unexpected"
    assert keycloak.credential_failure(f"<html><body><p>{JBOSS_401}</p></body></html>")[0] == "unknown"


def test_a_lost_session_on_the_way_back_to_pje_stays_a_flow_error():
    error = keycloak.credential_refusal(
        f'<p id="kc-error-message">Cookie não encontrado. Sessão expirou ao voltar ao PJe. {JBOSS_401}</p>'
    )
    assert not isinstance(error, LoginRejected)
    assert error.flow_error


def test_a_password_refusal_wins_over_the_jboss_page():
    error = keycloak.credential_refusal(f'<p id="kc-error-message">Usuário ou senha inválidos. {JBOSS_401}</p>')
    assert error.reason == "credentials_refused"


def test_a_waf_page_is_a_captcha():
    assert keycloak.credential_refusal("<p>AWS WAF captcha</p>").reason == "captcha"


def sources():
    for path in CONNECTORS.rglob("*.py"):
        yield path, path.read_text(encoding="utf-8")


def code_strings(text):
    """The string literals of a module that are not docstrings."""
    tree = ast.parse(text)
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            yield node.value


def test_no_connector_repeats_a_keycloak_id():
    ids = re.compile(r"\bkc-[a-z0-9-]+")
    copies = [
        f"{path.relative_to(CONNECTORS)}: {found}"
        for path, text in sources()
        for value in code_strings(text)
        for found in ids.findall(value)
    ]
    assert not copies, "use the constants of jurisync.core.keycloak:\n" + "\n".join(copies)


def test_the_a3_token_is_only_read_from_core():
    found = []
    for path, text in sources():
        if path.relative_to(CONNECTORS).as_posix() == "pje/auth/a3.py":
            continue  # the old command and names, kept for installs
        for node in ast.walk(ast.parse(text)):
            modules = []
            if isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module + "." + alias.name for alias in node.names]
            elif isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            if any(module.startswith("jurisync.connectors.pje.auth.a3") for module in modules):
                found.append(str(path.relative_to(CONNECTORS)))
    assert not found, found


@pytest.mark.parametrize("system", KEYCLOAK_USERS)
def test_each_keycloak_connector_reads_the_pages_from_core(system):
    text = "\n".join(path.read_text(encoding="utf-8") for path in (CONNECTORS / system).rglob("*.py"))
    assert re.search(r"jurisync\.core\.keycloak|from jurisync\.core import [^\n]*\bkeycloak\b", text)


# eproc/auth.py is the browser login (CSS selectors, no payload); every other connector answers through answer_otp.
NOT_YET_ON_ANSWER_OTP: set[str] = set()


def test_no_connector_posts_the_keycloak_code_itself():
    """The code form is answered by ``keycloak.answer_otp`` only: no connector builds the ``otp`` payload of its own."""
    found = [
        path.relative_to(CONNECTORS).as_posix()
        for path, text in sources()
        if path.relative_to(CONNECTORS).as_posix() not in {"eproc/auth.py", *NOT_YET_ON_ANSWER_OTP}
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.Dict) and any(isinstance(k, ast.Constant) and k.value == "otp" for k in node.keys)
    ]
    assert not found, found


class Answer:
    def __init__(self, text="", url="https://sso.example/auth/realms/x/login-actions/authenticate"):
        self.text, self.url = text, url


OTP_PAGE = (
    f'<form id="{keycloak.OTP_FORM}" action="/auth/realms/x/login-actions/authenticate?execution=e">'
    '<input type="hidden" name="credentialId" value="c1"><input type="hidden" name="rememberDevice" value="on">'
    '<input name="otp"></form>'
)
ACCOUNT = {"type": "totp", "secret": "JBSWY3DPEHPK3PXP"}


def test_answer_otp_posts_the_code_to_the_checked_action_with_the_themes_button():
    sent, checked = [], []
    landed = Answer(url="https://portal.example/")
    result = keycloak.answer_otp(
        Answer(OTP_PAGE),
        ACCOUNT,
        lambda url, data: sent.append((url, data)) or landed,
        check=lambda url: checked.append(url) or url,
        label="x",
        button="Validar",
        first=lambda account: "123456",
    )
    assert result is landed
    url = "https://sso.example/auth/realms/x/login-actions/authenticate?execution=e"
    assert checked == [url] and sent == [(url, {"otp": "123456", "login": "Validar"})]


def test_answer_otp_hidden_fields_never_carry_a_persistent_choice():
    sent = []
    keycloak.answer_otp(
        Answer(OTP_PAGE),
        ACCOUNT,
        lambda url, data: sent.append(data) or Answer(),
        check=lambda url: url,
        label="x",
        hidden=True,
        first=lambda account: "123456",
    )
    assert sent == [{"credentialId": "c1", "otp": "123456"}]


def test_answer_otp_sends_one_code_when_asked_and_refuses_after_it():
    sent = []
    with pytest.raises(LoginRejected, match="x rejected the OTP") as raised:
        keycloak.answer_otp(
            Answer(OTP_PAGE),
            ACCOUNT,
            lambda url, data: sent.append(data) or Answer(OTP_PAGE),
            check=lambda url: url,
            label="x",
            attempts=1,
            first=lambda account: "123456",
        )
    assert raised.value.reason == "otp_refused" and len(sent) == 1


def test_answer_otp_without_a_code_form_sends_nothing():
    page = Answer("<html>painel</html>")
    reading = pytest.fail  # the account is read only when a code is asked
    assert keycloak.answer_otp(page, reading, pytest.fail, check=pytest.fail, label="x") is page


def test_answer_otp_checks_the_destination_before_making_the_code():
    def refuse(url):
        raise RuntimeError("unsafe")

    with pytest.raises(RuntimeError, match="unsafe"):
        keycloak.answer_otp(Answer(OTP_PAGE), ACCOUNT, pytest.fail, check=refuse, label="x", first=pytest.fail)


def test_answer_otp_final_says_what_is_a_refusal_after_the_last_code():
    bare = Answer(f'<form id="{keycloak.OTP_FORM}"><input name="otp"></form>')

    def answer(final, after, check=lambda url: url):
        return keycloak.answer_otp(
            Answer(OTP_PAGE),
            ACCOUNT,
            lambda url, data: after,
            check=check,
            label="x",
            attempts=1,
            first=lambda account: "1",
            final=final,
        )

    with pytest.raises(LoginRejected, match="otp_refused|rejected"):
        answer("form", bare)  # the form shown again, even without a destination
    assert answer("target", bare) is bare  # no destination: nothing to post to, the caller reads the page
    assert answer(None, Answer(OTP_PAGE)).text == OTP_PAGE  # post already decided

    seen = []

    def once(url):
        if seen:
            raise RuntimeError("unsafe")
        seen.append(url)
        return url

    with pytest.raises(RuntimeError, match="unsafe"):
        answer("target", Answer(OTP_PAGE), check=once)  # a refused destination keeps its own error


def test_answer_otp_without_an_action_posts_to_the_page_itself_when_asked():
    sent = []
    page = Answer(f'<form id="{keycloak.OTP_FORM}" action=""><input name="otp"></form>')
    assert keycloak.answer_otp(page, ACCOUNT, pytest.fail, check=pytest.fail, label="x") is page
    keycloak.answer_otp(
        page,
        ACCOUNT,
        lambda url, data: sent.append(url) or Answer(),
        check=lambda url: url,
        label="x",
        empty_action=True,
        first=lambda account: "1",
    )
    assert sent == [page.url]


def test_answer_otp_undoes_a_twice_escaped_action_when_asked():
    sent = []
    page = Answer(f'<form id="{keycloak.OTP_FORM}" action="/auth?a=1&amp;amp;b=2"><input name="otp"></form>')
    for unescape in (False, True):
        keycloak.answer_otp(
            page,
            ACCOUNT,
            lambda url, data: sent.append(url) or Answer(),
            check=lambda url: url,
            label="x",
            unescape=unescape,
            first=lambda account: "1",
        )
    assert sent == ["https://sso.example/auth?a=1&amp;b=2", "https://sso.example/auth?a=1&b=2"]


def test_the_eproc_keycloak_message_masks_identifiers():
    from jurisync.connectors.eproc.a3 import eproc_message

    page = '<span id="input-error">Usuário 000.000.001-91 (ficticia@example.com) sem cadastro</span>'
    assert eproc_message("https://eproc.example/login", page) == "Usuário […] ([…]) sem cadastro"
    url = "https://eproc.example/login?msg=CPF+00000000191+bloqueado"
    assert eproc_message(url, "") == "CPF […] bloqueado"
    # A maintenance notice in a generic alert box is not a Keycloak message and stays out.
    assert eproc_message("https://eproc.example/", '<div class="alert">Manutenção às 22h</div>') == ""


def test_the_old_a3_module_keeps_its_names():
    from jurisync.connectors.pje.auth import a3 as old
    from jurisync.core import a3

    for name in ("A3Signer", "PinError", "token_lock", "stored_pin", "held_token", "main"):
        assert getattr(old, name) is getattr(a3, name)


class FakeToken:
    closed = 0
    cloud = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        FakeToken.closed += 1


def test_held_token_closes_the_token_and_releases_the_lock_on_error(monkeypatch):
    from contextlib import contextmanager

    from jurisync.core import a3

    events = []

    @contextmanager
    def lock():
        events.append("locked")
        try:
            yield
        finally:
            events.append("released")

    monkeypatch.setattr(a3, "token_lock", lock)
    monkeypatch.setattr(a3, "A3Signer", FakeToken)
    FakeToken.closed = 0
    with pytest.raises(RuntimeError), a3.held_token() as token:
        assert isinstance(token, FakeToken)
        raise RuntimeError("portal down")
    assert FakeToken.closed == 1
    assert events == ["locked", "released"]


def test_held_token_with_a_signer_takes_no_lock(monkeypatch):
    from jurisync.core import a3

    monkeypatch.setattr(a3, "token_lock", lambda: (_ for _ in ()).throw(AssertionError("locked")))
    signer = object()
    with a3.held_token(signer) as token:
        assert token is signer


def test_credential_failure_keeps_waf_and_flow_precedence_over_account_action_form():
    action_form = '<form id="kc-passwd-update-form" action="/update"></form>'
    flow_html = f'<span class="kc-feedback-text">Session expired. Please login again.</span>{action_form}'
    waf_html = f'<span class="kc-feedback-text">Access denied</span>{action_form}'
    plain_action_html = f"<html><body>{action_form}</body></html>"

    assert keycloak.credential_failure(flow_html)[0] == "flow"
    assert keycloak.credential_failure(waf_html)[0] == "waf"
    kind, message = keycloak.credential_failure(plain_action_html)
    assert kind == "unknown"
    assert "manual account action" in message
