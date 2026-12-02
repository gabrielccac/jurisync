"""Keycloak, the SSO in front of the PDPJ (PJe, JPe), the Keycloak Eproc portals and Projudi TJPR/TJRR: what its
pages look like, in one place. The form ids of each step, where each theme puts the message of a refused step, which
wording is a refusal (password, expired password, blocked account) and which is only a broken flow, and the username
the PDPJ theme expects. Connectors keep their own requests and their own route checks; they read the pages here.

It also holds the step every one of those logins shares (the end of this module): answer the code form
(``kc-otp-login-form``) with one code, or with two in two windows. A connector hands in how a step is sent (``post``:
its own client, fingerprint, redirect following and what it checks on the answer) and which addresses a form may post
to (``check``); what differs per court stays in the connector, beside its comments.
"""

import re
import time
from collections.abc import Callable, Mapping
from html import unescape as html_unescape
from types import SimpleNamespace
from typing import Any, Literal, Protocol, cast
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

from jurisync.core.session_pool import LoginFailed, LoginRejected
from jurisync.core.totp import answer_code

PDPJ_SSO_HOST = "sso.cloud.pje.jus.br"  # the national SSO of the PDPJ (realm pje)
LOGIN_FORM = "kc-form-login"  # user and password (PDPJ, Eproc, Projudi themes)
TRF_LOGIN_FORM = "loginForm"  # the TRF-style theme of the PDPJ login
OTP_FORM = "kc-otp-login-form"  # the authenticator code
LOGIN_BUTTON = "kc-login"  # the submit button of the login and code forms
ERROR_MESSAGE = "kc-error-message"  # the error page's message
FEEDBACK_TEXT = "kc-feedback-text"  # the feedback alert of the pje-v2 theme
X509_FORM = "kc-x509-login-info"  # "continue with this certificate" after the mutual-TLS handshake
CERTIFICATE_BUTTON = "kc-login-certificate"  # the login page's "Certificado Digital" button (Eproc themes)
# Required actions Keycloak may put before the login ends (set up the authenticator, new password, terms, profile):
# a connector stops there, it never acts on the account.
ACCOUNT_ACTION_FORMS = ("kc-totp-settings-form", "kc-passwd-update-form", "kc-terms-form", "kc-update-profile-form")


def find_form(html: str | bytes | None, form_id: str) -> Tag | None:
    """The ``form`` with this id in a page, or None."""
    return BeautifulSoup(html or "", "html.parser").find("form", id=form_id)


def resolve_form_action(form: Tag, page_url: str, *, unescape: bool = False) -> str:
    """Resolve a form's action against its page. Callers decide which actions and destinations to accept."""
    action = form.attrs.get("action")
    if not isinstance(action, str) or not action:
        return page_url
    return urljoin(page_url, html_unescape(action) if unescape else action)


def has_account_action_form(soup: BeautifulSoup) -> bool:
    """Whether Keycloak asks the user to complete a recognized account action."""
    return soup.find("form", id=ACCOUNT_ACTION_FORMS) is not None


# Where the Keycloak themes of the PDPJ SSO put the message of a refused step: the field error (#input-error), the
# feedback alert (pje-v2: span.kc-feedback-text inside .alert-error) and the error page (pdpj: #kc-error-message).
ALERT_SELECTORS = (
    "#input-error",
    "#input-error-username",
    "#input-error-password",
    ".kc-feedback-text",
    "#kc-error-message",
    ".alert-error",
    ".alert-danger",
    ".alert-warning",
    ".pf-c-alert__title",
)
# A CPF/CNPJ (with or without punctuation) or an e-mail the SSO may echo back never leaves this module.
IDENTIFIERS = re.compile(r"\d[\d.\-/]{9,}\d|[\w.+-]+@[\w-]+\.[\w.-]+")
# The exact wording of each refusal, in Portuguese and English: a bare "invalid" also matches "sessão inválida".
WRONG_CREDENTIALS = (
    "usuário ou senha inválid",
    "usuário e/ou senha inválid",
    "nome de usuário ou senha inválid",
    "senha inválida",
    "senha incorreta",
    "credenciais inválidas",
    "invalid username or password",
    "invalid username, email or password",
    "invalid password",
)
EXPIRED_PASSWORD = ("senha expirada", "password expired", "expired password")
# The PJe-JT SSO accepts the CPF and password of a lawyer the court has no user for, then shows, inside its own error
# alert, the court's JBoss status page ("JBWEB000065: HTTP Status 401 ... This request requires HTTP authentication")
# instead of the code form. The Keycloak response itself is HTTP 200. Learned from a single negative case (one account
# with no registration in TRT4 2G, TRT9 2G and TRT11/14/21 1G/2G, 30/11/2026): no registered account was seen to get it.
JBOSS_401 = re.compile(r"jbweb\d+:\s*http status 401\b.*requires http authentication", re.S)
ACCOUNT_BLOCKED = ("conta desativada", "conta bloqueada", "temporariamente", "account is disabled", "account disabled")
# Keycloak's own flow messages (pt-BR and en): the login session or its cookie was lost or timed out, the request
# was out of step ("Invalid Request", "Você já está autenticado"). None says anything about the password.
FLOW_ERRORS = (
    "cookie",
    "expirou",
    "expirad",
    "expired",
    "tempo esgotado",
    "timeout",
    "timed out",
    "sessão",
    "sessao",
    "session",
    "requisição inválida",
    "solicitação inválida",
    "invalid request",
    "já está autenticado",
    "já está logado",
    "already logged in",
    "erro inesperado",
    "unexpected error",
)


def mask(text: str) -> str:
    """The text with every CPF/CNPJ and e-mail replaced by […]: what the SSO echoes back never leaves in a message."""
    return IDENTIFIERS.sub("[…]", text)


def alert_text(soup: BeautifulSoup) -> str:
    """The SSO's own alert on the page (one line, at most 200 characters, identifiers masked), else ""."""
    for selector in ALERT_SELECTORS:
        for tag in soup.select(selector):
            for link in tag.find_all("a"):
                link.decompose()  # "Voltar para login"
            text = " ".join(" ".join(tag.stripped_strings).split())
            if text:
                return mask(text)[:200]
    return ""


def credential_failure(html: str | bytes) -> tuple[str, str]:
    """Return ``(kind, reason)`` for a credential POST that did not reach the OTP step, without dumping HTML.

    ``kind`` is ``"credentials"`` (the SSO said the username or password is wrong), ``"expired"``, ``"blocked"``
    (disabled or locked account), ``"flow"`` (a session/cookie/timeout error: another attempt may work), ``"waf"``,
    ``"unregistered"`` (the court's JBoss HTTP 401 page inside the SSO alert, checked last) or ``"unknown"``. The reason quotes the SSO's own alert so a refusal can be told from any other error.
    """
    soup = BeautifulSoup(html, "html.parser")
    otp_fields = soup.find_all("input", attrs={"name": "otp"})
    if otp_fields:
        parent = otp_fields[0].find_parent("form")
        form_id = parent.get("id") if parent else None
        return "unknown", f"OTP field was returned under unexpected form {form_id!r}"
    alert = alert_text(soup)
    quoted = f' (SSO message: "{alert}")' if alert else " (the page carried no SSO alert)"
    text = (alert or " ".join(soup.stripped_strings)).lower()
    if any(marker in text for marker in EXPIRED_PASSWORD):
        return "expired", (
            "The portal reports an expired password; reset it through the portal and update the configured password"
            + quoted
        )
    if any(marker in text for marker in ACCOUNT_BLOCKED):
        return "blocked", "The SSO refused the account itself (disabled or locked); ask the court's support" + quoted
    if any(marker in text for marker in WRONG_CREDENTIALS):
        return "credentials", "The portal rejected the username/password" + quoted
    if any(marker in text for marker in ("captcha", "aws waf", "access denied")):
        return "waf", "The credential response looks like a WAF/challenge page" + quoted
    if alert and any(marker in text for marker in FLOW_ERRORS):
        return "flow", "The SSO interrupted the login flow, not the credentials" + quoted
    if alert and JBOSS_401.search(" ".join(soup.stripped_strings).lower()):
        return "unregistered", (
            "The SSO took the password but the court answered with its JBoss HTTP 401 page: the lawyer is probably not "
            "registered in this PJe; ask the court for the registration. Retrying will not help" + quoted
        )
    if has_account_action_form(soup):
        return "unknown", "The SSO requires a manual account action before the login can finish" + quoted
    if alert:
        return "unknown", "The SSO answered with an error that is not a password refusal" + quoted
    return "unknown", "The portal returned no OTP form and no SSO alert; the login page may have changed"


# What each refused ``credential_failure`` kind is in the shared login vocabulary (``session_pool.REASONS``).
REFUSED_KINDS = {
    "credentials": "credentials_refused",
    "expired": "password_expired",
    "blocked": "blocked",
    "unregistered": "not_registered",
}


def credential_refusal(html: str | bytes, other: type[Exception] = LoginFailed, detail: str = "") -> Exception:
    """The exception for a credential POST that did not reach the OTP step (PJe and JPe share this SSO).

    A refusal is ``LoginRejected`` with its reason; anything else is ``other`` (``captcha`` for a WAF page). A
    Keycloak flow error (lost login session or cookie, timeout, out-of-step request) is marked ``flow_error``:
    nothing was refused, so one fresh login may follow.
    """
    kind, message = credential_failure(html)
    message = f"{message} ({detail})" if detail else message
    if kind in REFUSED_KINDS:
        return LoginRejected(message, reason=REFUSED_KINDS[kind])
    error: Any = other(message)
    error.reason = "captcha" if kind == "waf" else "unexpected"
    error.flow_error = kind == "flow"
    return error


def sso_username(username: str, form_id: str) -> str:
    """The username as the PDPJ theme of the PJe-JT login (``kc-form-login``) expects it: a CPF/CNPJ as digits.

    Its page asks for "CPF/CNPJ" and its own submit script strips ``.``, ``-`` and ``/``; the TRF-style theme
    (``loginForm``) gets the value as configured, which those portals already accept.
    """
    value = username.strip()
    if form_id == LOGIN_FORM and re.fullmatch(r"[\d.\-/ ]+", value):
        digits = re.sub(r"\D", "", value)
        if len(digits) in (11, 14):
            return digits
    return value


def login_form_id(html: str | bytes) -> str:
    """The SSO theme's login form: ``loginForm`` (TRF-style) or ``kc-form-login`` (PDPJ)."""
    return TRF_LOGIN_FORM if find_form(html, TRF_LOGIN_FORM) else LOGIN_FORM


def credentials_form(username: str, password: str, form_id: str) -> dict[str, str]:
    """What the SSO's login form posts: the user and password, the PJeOffice fields empty."""
    return {"username": sso_username(username, form_id), "password": password, "pjeoffice-code": "", "phrase": ""}


# --- The steps of a Keycloak login -----------------------------------------------------------------------------------


# A field that would make the court remember the device or the choice ("remember me", "trust this device", eproc's
# "liberar dispositivo", "definir como padrão"): a login never sends it.
PERSISTENT_CHOICE = re.compile(r"remember|trust|device|liberar|padrao|padr[aã]o", re.I)


def hidden_fields(form: Tag) -> dict[str, Any]:
    """The hidden inputs of a form (what a browser posts besides the fields the user fills), never a persistent
    choice (``PERSISTENT_CHOICE``)."""
    return {
        cast(str, field["name"]): field.get("value", "")
        for field in form.find_all("input", attrs={"type": "hidden"})
        if field.get("name") and not PERSISTENT_CHOICE.search(cast(str, field["name"]))
    }


def otp_form(page: object) -> Tag | None:
    """The code form (``kc-otp-login-form``) of a response, when it carries one with an action; else None."""
    form = find_form(getattr(page, "text", "") or "", OTP_FORM)
    return form if form is not None and form.get("action") else None


def any_otp_form(page: object) -> Tag | None:
    """The code form of a response, with or without an action; else None."""
    return find_form(getattr(page, "text", "") or "", OTP_FORM)


class _OtpPage(Protocol):
    @property
    def url(self) -> str: ...


def answer_otp[P: _OtpPage | SimpleNamespace](
    page: P,
    account: Mapping[str, Any] | Callable[[], Mapping[str, Any] | None] | None,
    post: Callable[[str, dict[str, Any]], P],
    *,
    check: Callable[[str], str],
    label: str,
    button: str | None = None,
    hidden: bool = False,
    attempts: int = 2,
    pause: float | None = 0,
    first: Callable[[Mapping[str, Any]], str] | None = None,
    then: Callable[[Mapping[str, Any]], str] | None = None,
    refused: Callable[[P, P], BaseException] | None = None,
    on_retry: Callable[[P], object] | None = None,
    empty_action: bool | Literal["blank"] = False,
    unescape: bool = False,
    final: Literal["form", "target", False] | None = "form",
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> P:
    """Answer Keycloak's code form and return the response after it (``page`` itself when no code is asked).

    The code is posted as ``otp`` to the form's own action (resolved against the page and passed through ``check``)
    with ``post(url, data)``, which sends it the connector's way and may raise on the answer. The destination is
    checked before the code is made or waited for. ``button`` is the value of the form's ``login`` submit, as the
    court's theme names it ("Validar", "Entrar", "Sign In"; None: not sent); ``hidden`` adds the form's hidden inputs.
    ``empty_action`` posts a form without an action to the page's own URL (as a browser does) instead of leaving it
    unanswered; ``"blank"`` does so only for an action attribute present but empty (``action=""``); ``unescape`` undoes an action escaped twice by the theme (``&amp;amp;``).

    ``attempts=1`` sends one code only; with two, a form shown again gets the next window's code
    (``core.totp.answer_code``, which also takes ``pause``, ``first``, ``then``, ``refused`` and ``on_retry``).
    After the last code, ``final`` says what is a refusal (``LoginRejected``, ``otp_refused``): ``"form"`` the code
    form still shown, with or without an action; ``"target"`` the form still shown with an action that passes
    ``check`` (a destination ``check`` refuses raises its own error); ``False`` skips the final check when ``post`` already decided.
    """

    def form_of(current):
        form = any_otp_form(current)
        if form is None:
            return None
        action = form.get("action")
        if action or empty_action is True or (empty_action == "blank" and action is not None):
            return form
        return None

    def target(current, form):
        return form, check(resolve_form_action(form, current.url, unescape=unescape))

    def checked(current):
        form = form_of(current)
        if form is not None:
            target(current, form)
        return form

    def submit(current, aimed, code):
        form, url = aimed
        data = hidden_fields(form) if hidden else {}
        data["otp"] = code
        if button is not None:
            data["login"] = button
        return post(url, data)

    return answer_code(
        page,
        account,
        form_of,
        submit,
        label=label,
        pause=pause,
        attempts=attempts,
        first=first,
        then=then,
        refused=refused,
        on_retry=on_retry,
        target=target,
        # Preserve the PJe caller's legacy None value.
        final={"form": any_otp_form, "target": checked, False: False, None: False}[final],
        clock=clock,
        sleep=sleep,
    )
