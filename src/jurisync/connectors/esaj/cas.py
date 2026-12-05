"""Login through the e-SAJ CAS (``/sajcas``) and the pool's liveness check.

The login page carries a SHA-256 challenge, the A1 certificate signs it (RSA PKCS#1 v1.5 over the digest) and the form
is posted with the signature and the certificate. There is no mutual TLS and no authenticator. Accounts without an A1
use the login/password tab. The session is the CAS ticket cookie plus the application's own cookie.

An account with "duplo fator" on gets, after the password (or the certificate), the same login form again with a
6-digit code mailed to it: the login waits for that code (``EsajCodeRequired``, ``submit_code``) without posting the
password again, and the next login posts the form as the page draws it with the code in its ``token`` field.
"""

import base64
import re
import threading
import time
import unicodedata
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from weakref import WeakValueDictionary

from bs4 import BeautifulSoup, Tag
from curl_cffi import requests

from jurisync import customers, portals
from jurisync.connectors.esaj import common
from jurisync.connectors.esaj.parsers import text_attribute
from jurisync.core import calls, certificate, credentials, errors, login_refusals
from jurisync.core.http import IMPERSONATE, TIMEOUT, follow_redirects, log_request
from jurisync.core.session_pool import LoginFailed, LoginRejected, MissingLogin, record_login_refusal, require_login_due

SERVICE_PATH = "tarefas-adv/j_spring_cas_security_check"


CHALLENGE = re.compile(r"hashDesafio\s*=\s*'([A-Za-z0-9+/=]+)'")


# The login form fields the browser submits for a certificate login. Nothing else goes: an unchecked
# "magistrado" box or the submit buttons make the CAS refuse a login it would otherwise accept.
FORM_FIELDS = ("lt", "execution", "_eventId", "token")


def has_certificate():
    """Whether the account sets the A1 file and its PIN (``load_certificate`` reads both)."""
    return certificate.is_configured("ESAJ")


def load_certificate(*, pin=None, p12_path=None):
    return certificate.load_configured("ESAJ", pin=pin, p12_path=p12_path)


def challenge_from(html):
    """The base64 SHA-256 challenge the login page asks to be signed."""
    match = CHALLENGE.search(html or "")
    if not match:
        raise common.EsajParseError("e-SAJ login page has no certificate challenge")
    return match.group(1)


def sign_challenge(key, challenge):
    """Base64 signature of the challenge digest: RSA PKCS#1 v1.5 with SHA-256, over the digest as given."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, utils

    try:
        digest = base64.b64decode(challenge, validate=True)
    except ValueError:
        raise common.EsajParseError("e-SAJ challenge is not valid base64") from None
    if len(digest) != hashes.SHA256.digest_size:
        raise common.EsajParseError("e-SAJ challenge is not a SHA-256 digest")
    return base64.b64encode(key.sign(digest, padding.PKCS1v15(), utils.Prehashed(hashes.SHA256()))).decode("ascii")


def certificate_der_b64(cert):
    from cryptography.hazmat.primitives.serialization import Encoding

    return base64.b64encode(cert.public_bytes(Encoding.DER)).decode("ascii")


def login_form(html, page_url, config):
    """``(action_url, fields)`` of the certificate form, with only the hidden fields the browser sends."""
    form = BeautifulSoup(html, "html.parser").find("form", id="formCertificado")
    if not isinstance(form, Tag) or not (target := text_attribute(form, "action")):
        raise common.EsajParseError("e-SAJ login page has no certificate form")
    action = urllib.parse.urljoin(page_url, target)
    # The action carries a ";jsessionid=..." path parameter; the session cookie already says the same.
    action = urllib.parse.urlunsplit(
        urllib.parse.urlsplit(action)._replace(path=urllib.parse.urlsplit(action).path.split(";")[0])
    )
    common.require_portal_url(config, action, "e-SAJ login form")
    fields = {}
    for name in FORM_FIELDS:
        field = form.find("input", attrs={"name": name})
        if field is None:
            raise common.EsajParseError(f"e-SAJ login form has no {name} field")
        fields[name] = field.get("value", "")
    return action, fields


def login_page(session, config):
    """The CAS login page, reached the way a browser does: through the task panel, which names its own ``service``.

    The CAS checks the ticket against that exact string, and the courts do not all spell it alike (TJAM's panel asks
    for ``tarefas-adv//j_spring_cas_security_check``, with two slashes). A ticket issued for another spelling is refused
    by the panel, which then answers with its ``erroDesconhecido.do`` page. When the panel does not lead to the CAS
    login page, the standard service is asked for directly.
    """
    check = lambda url: common.require_portal_url(config, url)  # noqa: E731
    page = session.get(config.url("tarefas-adv/"), impersonate=IMPERSONATE, allow_redirects=False, timeout=TIMEOUT)
    page = follow_redirects(session, page, check=check, rewrite=common.upgrade_scheme(config))
    log_request("GET", page.url, page.status_code)
    if common.is_cas_login_page(page) and "service=" in (urllib.parse.urlsplit(page.url).query or ""):
        return page
    page = session.get(
        config.url("sajcas/login"),
        params={"service": config.url(SERVICE_PATH)},
        impersonate=IMPERSONATE,
        allow_redirects=False,
        timeout=TIMEOUT,
    )
    page = follow_redirects(session, page, check=check, rewrite=common.upgrade_scheme(config))
    log_request("GET", page.url, page.status_code)
    return page


class EsajCodeRequired(LoginFailed):
    """The CAS took the credentials and mailed a code; the login is waiting for the initiating user."""

    reason = "code_required"

    def __init__(self, message: str, *, emails: tuple[str, ...] = (), owned: bool = True) -> None:
        super().__init__(message)
        self.emails = emails
        self.owned = owned


class EsajCodeExpired(LoginFailed):
    """The CAS login needs a new code."""

    reason = "code_expired"


TWO_FACTOR_ON = re.compile(r"\$\.saj\.cas\.DuploFatorHabilitado\s*=\s*true\b")
MAILED_TO = re.compile(r"\$\.saj\.cas\.DeEmail(?:Alternativo)?\s*=\s*\"([^\"]*)\"")
EMAIL = re.compile(r"([\w.%+-]+)@([^\W_]+(?:-[^\W_]+)*(?:\.[^\W_]+(?:-[^\W_]+)*)+)")
CODE = re.compile(r"[0-9]{6}")
CODE_TTL = 600  # maximum seconds to wait for a mailed code
EXPIRED_TTL = 300  # seconds to report local expiry to the initiating user
CODE_TIME = re.compile(
    r"""\$\.saj\.cas\.TempoConfiguracaoDuploFator\s*=\s*(?:"([0-9]{0,10})"|'([0-9]{0,10})'|([0-9]{1,10}))"""
    r"\s*(?:\|\|\s*([0-9]{1,10})\b|;)"
)
CODE_EXPIRED = re.compile(
    r"\b(?:c[oó]digo|token|tempo)\b[^.!?]{0,100}\b(?:expirad[oa]|vencid[oa]|expirou|venceu)\b", re.I
)
CODE_INCORRECT = re.compile(
    r"\b(?:c[oó]digo|token)\b[^.!?]{0,100}\b"
    r"(?:inv[aá]lid[oa]|incorret[oa]|n[aã]o (?:confere|corresponde|[ée] v[aá]lid[oa]))\b",
    re.I,
)
LOGIN_FEEDBACK = "#mensagemRetorno, .mensagemRetorno, .alert, .erro, .msgErro, span.error"
# Controls a browser never posts when a script submits the form: buttons, and files it has none of.
NOT_POSTED = frozenset({"submit", "button", "image", "reset", "file"})


@dataclass
class Pending:
    session: requests.Session
    page: str  # the CAS page asking for the code: its form is posted again with the code
    url: str
    signer: tuple | None  # (key, certificate) when the login signs the challenge, else None
    emails: tuple[str, ...]
    owner: tuple[str, str]  # credentials signature, OAuth subject
    deadline: float
    marker: object
    timer: threading.Timer


type AccountKey = tuple[str, str]  # tenant, portal


@dataclass
class Expired:
    owner: tuple[str, str]
    deadline: float
    marker: object


_pending: dict[AccountKey, Pending] = {}
_expired: dict[AccountKey, Expired] = {}
_locks: WeakValueDictionary[AccountKey, threading.Lock] = WeakValueDictionary()
_guard = threading.Lock()


def _account_lock(key: AccountKey) -> threading.Lock:
    with _guard:
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = threading.Lock()
        return lock


PASSWORD_BUTTON = "pbEntrar"


def password_credentials(config):
    """``(username, password)`` from ``<PREFIX>_USERNAME``/``_PASSWORD``, or None when the account has none."""
    username, password = config.env("USERNAME").strip(), config.env("PASSWORD")
    if len(username) == 11 and username.isdigit():
        # The CAS field is masked: a bare CPF is refused as a wrong password, the formatted one is accepted.
        username = f"{username[:3]}.{username[3:6]}.{username[6:9]}-{username[9:]}"
    return (username, password) if username and password else None


def uses_password(config):
    """Password login when the customer's ``portals.toml`` declares a method other than a ``certificate_*`` one for the
    portal; without a declaration, when the account has no A1 certificate and sets ``<PREFIX>_USERNAME``/``_PASSWORD``."""
    declared = customers.declared_method(config)
    if declared:
        return not declared.startswith("certificate")
    file_name, _pin = certificate.credential_names("ESAJ")
    return not credentials.has(file_name) and password_credentials(config) is not None


def password_form(html, page_url, config, username, password):
    """``(action_url, fields)``: the fields a browser posts when "Entrar" is clicked on the login/password tab."""
    action, fields = login_form(html, page_url, config)
    button = BeautifulSoup(html, "html.parser").find("input", attrs={"name": PASSWORD_BUTTON, "type": "submit"})
    fields.update(username=username, password=password, signature="", certificadoSelecionado="")
    if button is not None:
        fields[PASSWORD_BUTTON] = button.get("value", "")
    return action, fields


def login_refusal(html):
    """The CAS's own message for a refused login, redacted, or a generic one."""
    from jurisync.connectors.esaj.parsers import redact_text

    page = BeautifulSoup(html or "", "html.parser")
    for node in page.select(LOGIN_FEEDBACK):
        text = " ".join(node.get_text(" ").split())
        if text:
            return redact_text(text)[:200]
    return "e-SAJ did not accept the login and password"


def code_ttl(html: str) -> int:
    """Use the CAS countdown's units: up to 3 means minutes, above 3 means seconds."""
    if match := CODE_TIME.search(html):
        double, single, number, fallback = match.groups()
        value = double or single or number
        if fallback is not None and (value is None or number == "0"):
            value = fallback
        if value is not None:
            duration = int(value)
            return min(CODE_TTL, duration * 60 if duration <= 3 else duration)
    return CODE_TTL


def code_form(html, page_url, config, code):
    """``(action_url, fields)``: what the browser posts when "Enviar" is clicked on the code dialog, i.e. the form as
    the page draws it (its own values, no button) with the code in ``token``."""
    form = BeautifulSoup(html, "html.parser").find("form", id="formCertificado")
    action, _fields = login_form(html, page_url, config)
    assert isinstance(form, Tag)
    fields = {}
    for field in form.find_all("input"):
        name, kind = text_attribute(field, "name"), (text_attribute(field, "type") or "text").lower()
        if not name or kind in NOT_POSTED or (kind in ("checkbox", "radio") and not field.has_attr("checked")):
            continue
        fields[name] = (
            "" if kind == "password" or name.casefold() == "password" else text_attribute(field, "value") or ""
        )
    fields["token"] = code
    return action, fields


def mailed_to(html):
    """The masked addresses the CAS says it mailed the code to."""
    emails = []
    for value in MAILED_TO.findall(html or ""):
        if match := EMAIL.fullmatch(unicodedata.normalize("NFC", value.strip())):
            local, domain = match.groups()
            first = local[0] if len(local) > 1 and local[0].isalnum() else ""
            emails.append(f"{first}***@{domain}")
    return tuple(emails)


def normalize_code(code: object) -> str:
    if isinstance(code, str) and CODE.fullmatch(value := code.strip()):
        return value
    raise errors.InputError("Envie somente os 6 dígitos do código recebido por e-mail.")


def _drop(key: AccountKey, *, close: bool = True) -> None:
    if pending := _pending.pop(key, None):
        pending.timer.cancel()
        if close:
            pending.session.close()


def _expiry_timer(delay: float, key: AccountKey, marker: object, clock: Callable[[], float]) -> threading.Timer:
    timer = threading.Timer(delay, _expire, args=(key, marker, clock))
    timer.daemon = True
    return timer


def _expire_pending(key: AccountKey, pending: Pending, clock: Callable[[], float]) -> None:
    marker = object()
    _expired[key] = Expired(pending.owner, clock() + EXPIRED_TTL, marker)
    _expiry_timer(EXPIRED_TTL, key, marker, clock).start()
    _drop(key)


def _expire(key: AccountKey, marker: object, clock: Callable[[], float]) -> None:
    with _account_lock(key):
        pending = _pending.get(key)
        if pending is not None and pending.marker is marker:
            _expire_pending(key, pending, clock)
        elif (expired := _expired.get(key)) and expired.marker is marker:
            del _expired[key]


def _require_current_signature() -> str:
    signature = credentials.signature()
    if signature != credentials.current_signature():
        raise errors.JurisyncError(
            "As credenciais do escritório mudaram durante a chamada.",
            code="credentials_changed",
            next_step="repita a leitura com as credenciais atuais antes de confirmar o código.",
            retryable=True,
        )
    return signature


def _waiting(key: AccountKey, clock) -> Pending | None:
    owner = (_require_current_signature(), calls.user.get())
    pending = _pending.get(key)
    if pending is not None:
        if pending.owner[0] != owner[0]:
            _drop(key)
        elif clock() >= pending.deadline:
            _expire_pending(key, pending, clock)
        else:
            return pending
    if expired := _expired.get(key):
        if clock() >= expired.deadline or expired.owner[0] != owner[0]:
            del _expired[key]
        elif expired.owner == owner:
            del _expired[key]
            raise EsajCodeExpired("O código do e-SAJ expirou.")
    return None


def _code_message(config, emails, again=False):
    where = f" to {', '.join(emails)}" if emails else " to the account's e-mail"
    if again:
        head = f"{config.key} is still waiting for the code mailed{where}"
    else:
        head = f"{config.key} accepted the login and mailed a 6-digit validation code{where}"
    return f"{head}. Read it from that e-mail (or ask the user), call esaj_verify_login_code, then repeat this call."


def _post_login(session, config, action, fields):
    response = session.post(action, data=fields, impersonate=IMPERSONATE, allow_redirects=False, timeout=TIMEOUT)
    log_request("POST", action, response.status_code)
    response = follow_redirects(
        session,
        response,
        check=lambda url: common.require_portal_url(config, url, "e-SAJ login redirect"),
        rewrite=common.upgrade_scheme(config),
    )
    if response.status_code == 429:
        raise errors.PortalError(
            "O e-SAJ limitou temporariamente as tentativas (HTTP 429).",
            code="rate_limited",
            next_step="aguarde antes de tentar novamente. Se o código expirar, repita a leitura para solicitar outro.",
            retryable=True,
        )
    if response.status_code >= 500:
        raise LoginFailed(f"e-SAJ indisponível (HTTP {response.status_code}).", reason="portal_unavailable")
    return response


def _logged_in(session):
    return any(cookie.name == "CASTGC" for cookie in session.cookies.jar)


def submit_code(code: object, portal: str, *, clock=time.monotonic, wall_clock=time.time) -> requests.Session:
    """Select, post and consume the challenge under the same account lock. Never store the submitted code."""
    code = normalize_code(code)
    config = portals.esaj(portal)
    key = (credentials.tenant(), config.key)
    with _account_lock(key):
        pending = _waiting(key, clock)
        if customers.declared_method(config) == customers.PUBLIC:
            raise MissingLogin("This office uses this e-SAJ without a login (public consultation only)")
        if pending is None or pending.owner[1] != calls.user.get():
            raise errors.InputError(
                "Nenhum login aguardando código para este usuário.",
                next_step="faça uma leitura no e-SAJ para iniciar o login, então envie o código recebido por e-mail.",
            )
        require_login_due(config.key, wall_clock())
        return _send_code(code, pending, config, key, clock, wall_clock)


def _send_code(code, pending, config, key, clock, wall_clock):
    action, fields = code_form(pending.page, pending.url, config, code)
    if pending.signer is not None:
        signing_key, cert = pending.signer
        fields["certificadoSelecionado"] = certificate_der_b64(cert)
        fields["signature"] = sign_challenge(signing_key, challenge_from(pending.page))
    _require_current_signature()
    if clock() >= pending.deadline:
        _drop(key)
        raise EsajCodeExpired("O código do e-SAJ expirou.")
    try:
        response = _post_login(pending.session, config, action, fields)
    except (requests.exceptions.RequestException, ConnectionError, TimeoutError):
        if _logged_in(pending.session):
            _drop(key)
        raise LoginFailed("O e-SAJ não respondeu à confirmação do código.", reason="portal_unavailable") from None
    except LoginFailed:
        if _logged_in(pending.session):
            _drop(key)
        raise
    if _logged_in(pending.session):
        _drop(key, close=False)
        return pending.session
    page = BeautifulSoup(response.text, "html.parser")
    feedback = [node.get_text(" ", strip=True) for node in page.select(f"#avisoTokenInvalido, {LOGIN_FEEDBACK}")]
    if not any(feedback) and page.find("form") is None:
        feedback = [page.get_text(" ", strip=True)]
    if any(CODE_EXPIRED.search(message) for message in feedback):
        _drop(key)
        raise EsajCodeExpired("O e-SAJ informou que o código expirou.")
    cas_page = common.is_cas_login_page(response)
    waiting = cas_page and TWO_FACTOR_ON.search(response.text)
    if cas_page and any(CODE_INCORRECT.search(message) for message in feedback):
        if waiting:
            login_form(response.text, response.url, config)
        error = LoginRejected("O e-SAJ recusou o código recebido por e-mail.", reason="otp_refused")
        record_login_refusal(config.key, error, wall_clock(), treatment=login_refusals.EMAIL_CODE)
        if waiting and error.retry_at is None:
            pending.page, pending.url = response.text, response.url
        else:
            _drop(key)
        raise error
    _drop(key)
    if cas_page and not waiting:
        raise EsajCodeExpired("O e-SAJ encerrou o login que aguardava código.")
    raise errors.PortalError("O e-SAJ retornou uma resposta inesperada ao confirmar o código.")


def login(portal, *, pin=None, p12_path=None, session=None, clock=time.monotonic):
    """Authenticate or keep one challenge for this account, to be finished by ``submit_code``."""
    config = portals.esaj(portal)
    key = (credentials.tenant(), config.key)
    with _account_lock(key):
        pending = _waiting(key, clock)
        if customers.declared_method(config) == customers.PUBLIC:
            raise MissingLogin("This office uses this e-SAJ without a login (public consultation only)")
        if pending is not None:
            if pending.owner[1] != calls.user.get():
                raise EsajCodeRequired("Outro usuário do escritório iniciou o login do e-SAJ.", owned=False)
            raise EsajCodeRequired(_code_message(config, pending.emails, again=True), emails=pending.emails)
        return _start_login(config, key, pin, p12_path, session, clock)


def _start_login(config, key, pin, p12_path, session, clock):
    password_login = uses_password(config)
    if password_login:
        account = password_credentials(config)
        if account is None:
            raise MissingLogin(f"Set {config.env_name('USERNAME')} and {config.env_name('PASSWORD')} in .env")
    else:
        signing_key, cert, _chain = load_certificate(pin=pin, p12_path=p12_path)
    # The account lock serializes CAS use, and the expiry timer must close the very same curl handle.
    session = session or requests.Session(use_thread_local_curl=False)
    try:
        page = login_page(session, config)
        if password_login:
            action, fields = password_form(page.text, page.url, config, *account)
        else:
            action, fields = login_form(page.text, page.url, config)
            fields["certificadoSelecionado"] = certificate_der_b64(cert)
            fields["signature"] = sign_challenge(signing_key, challenge_from(page.text))
        _require_current_signature()
        response = _post_login(session, config, action, fields)
        if _logged_in(session):
            return session
        if TWO_FACTOR_ON.search(response.text or ""):
            owner = (credentials.signature(), calls.user.get())
            signer = None if password_login else (signing_key, cert)
            marker = object()
            ttl = code_ttl(response.text)
            deadline = clock() + ttl
            timer = _expiry_timer(ttl, key, marker, clock)
            pending = Pending(
                session, response.text, response.url, signer, mailed_to(response.text), owner, deadline, marker, timer
            )
            _expired.pop(key, None)
            _pending[key] = pending
            timer.start()
            raise EsajCodeRequired(_code_message(config, pending.emails), emails=pending.emails)
        if not password_login:
            raise LoginRejected("e-SAJ did not accept the A1 certificate", reason="certificate_refused")
        raise LoginRejected(login_refusal(response.text))
    except EsajCodeRequired:
        raise
    except BaseException:
        session.close()
        raise


CAS_LOGGED_IN = re.compile(r"usuarioLogadoNoCasServer\s*:\s*(true|false)")


def cas_logged_in(session, config):
    """What the CAS says about its own ticket cookie (``sajcas/verificarLogin.js``, the script every e-SAJ page loads).

    Courts on the older portal (TJAM) have no ``esaj/api/auth/session``; this script is their session check.
    Returns True or False, or None when the answer is not the expected script.
    """
    response = session.get(
        config.url("sajcas/verificarLogin.js"), impersonate=IMPERSONATE, allow_redirects=False, timeout=TIMEOUT
    )
    log_request("GET", response.url, response.status_code)
    match = CAS_LOGGED_IN.search(response.text or "") if response.status_code == 200 else None
    return None if match is None else match.group(1) == "true"


def refresh(portal, session):
    """Pool liveness check: the session API still says the user is logged in (the CAS script where there is no API)."""
    config = portals.esaj(portal)
    try:
        response = session.get(
            config.url("esaj/api/auth/session"), impersonate=IMPERSONATE, allow_redirects=False, timeout=TIMEOUT
        )
        if response.status_code == 404:
            return session if cas_logged_in(session, config) else None
        return session if response.status_code == 200 and response.json().get("usuarioLogado") else None
    except (requests.exceptions.RequestException, ValueError):
        return None
