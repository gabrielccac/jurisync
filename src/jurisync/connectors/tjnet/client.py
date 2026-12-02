"""TJSE Portal da Advocacia (tjnet): login by CPF + password + image CAPTCHA, then a code sent by e-mail.

Mapped on 30/11/2026 from the public login page (``/portaldoadvogado/``), GETs only:

- The CAPTCHA is ``/tjnet/Captcha.jpg``: six black digits on a transparent PNG, no noise. It belongs to the session
  cookie, so the login POST must follow the last picture fetched.
- Login: ``POST /tjnet/portaladv/loginjsoncpf.wsp`` (form) with ``tmp.cpf`` (digits), ``tmp.senha`` (the MD5 hex of the
  password, computed in the browser by ``calcMD5``) and ``tmp.valorcaptcha``. The JSON answer carries ``erro``,
  ``dados_incorretos`` + ``msg``, ``msg_oab_suspensa``, ``validaToken == "0"`` (no second factor: straight to the
  panel) or ``params2FA``, a string ``[e-mails],[phones]``.
- Second factor: the page itself asks ``POST /autenticacao/rest/auth/generate2f`` (JSON ``{listaEmails,
  listaNumeroCelular}``; the page sends no phone) to mail the code and gets ``tokenIdentificacaoEmail``/``SMS``; then
  ``POST /autenticacao/rest/auth/validateToken`` (JSON ``{tokenIdentificacao, tokenValidacao, cpf}``): 200 opens
  ``/tjnet/portaladv/index.wsp``, 401 is a wrong code. The portal offers no "remember this device".

The code reaches a person, not the server. A login that needs it mails it and stops with ``CodeRequired``, keeping
the half-done login (cookies and token) in memory for ``CODE_TTL``; ``submit_code`` hands the code over and the next
login finishes it without sending the password again. A terminal login passes ``ask_code`` instead.

Every new login costs a person a code, so the panel session's cookies are kept in a private file per office and CPF
(``session_file``, like the PJe cookie cache): after a restart ``open_session`` tries them first and only logs in when
the portal no longer opens the panel with them. How long the TJSE keeps a session was not measured live.

Processes (mapped live on 01/12/2026, JURI-54 follow-up; updated on 02/12/2026). The panel is a frameset: ``index.wsp``
loads ``cabecalho.wsp`` and ``index2.wsp``, which in turn loads ``menu.wsp`` and ``main.wsp``. Opening ``main.wsp``
triggers the portal's backend to mint the lawyer's 12 h OAuth JWT, stores it in the portal session, and embeds it in
``sessionStorage.setItem("OAuth Token", '<JWT>')`` (without opening ``main.wsp`` first, ``respnumprocesso.wsp`` renders
a "Processo Materializado" link with an empty token). ``api_token`` reads that JWT directly from ``main.wsp`` (falling
back to ``POST consultas/respnumprocesso.wsp`` if ``main.wsp`` carries no token) and keeps it until shortly before it
expires. With that JWT as ``Authorization: Bearer``, the JSON API the TJSE's own viewer uses answers:
``integracao-legado`` (process, movements, parties, each movement's attachments) and ``documento-api`` (a document's
file by its hash).

Safety: the password is posted once per login and a refusal is ``LoginRejected``, never retried. The CAPTCHA is
only answered when two readings agree (otherwise a new picture is fetched), so a misread does not spend the attempt.
Every request goes through ``guard``: GETs on www.tjse.jus.br under the login page, the CAPTCHA or
``/tjnet/portaladv/*.wsp``, exactly the three login POSTs and the process search POST. The API takes only GETs on the
paths ``API_PATHS`` lists (``api_guard``). Nothing that logs out or changes the account is sent.
"""

import base64
import hashlib
import html as html_lib
import io
import json
import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup
from curl_cffi import requests

from jurisync import portals
from jurisync.core import credentials, image_captcha
from jurisync.core.http import TIMEOUT, impersonate_for, log_request
from jurisync.core.redaction import mask_cpf
from jurisync.core.session_pool import LoginFailed, LoginRejected, MissingLogin, SessionExpired
from jurisync.paths import user_cache

log = logging.getLogger(__name__)

PORTAL = "tjse-portaladv"
ENTRY = "/portaldoadvogado/"
CAPTCHA = "/tjnet/Captcha.jpg"
LOGIN = "/tjnet/portaladv/loginjsoncpf.wsp"
HOME = "/tjnet/portaladv/index.wsp"
INDEX2 = "/tjnet/portaladv/index2.wsp"
MAIN = "/tjnet/portaladv/main.wsp"
GENERATE = "/autenticacao/rest/auth/generate2f"
VALIDATE = "/autenticacao/rest/auth/validateToken"
MENU = "/tjnet/portaladv/menu.wsp"
SEARCH_FORM = "/tjnet/portaladv/consultas/consultaUnificadaNumProcesso.wsp"
SEARCH = "/tjnet/portaladv/consultas/respnumprocesso.wsp"
POSTS = frozenset({LOGIN, GENERATE, VALIDATE, SEARCH})
PANEL = "/tjnet/portaladv/"
LEGACY_API = "https://integracao-legado.tjse.jus.br/api/v1"
DOCUMENT_API = "https://documento-api.tjse.jus.br/v1"
# The only API requests the connector sends (GET): a TJSE process, its movements or a party, a movement's
# attachments, and a document's file by its hash.
TJSE_NUMBER = r"\d{7}-\d{2}\.\d{4}\.8\.25\.\d{4}"
API_PATHS = {
    "integracao-legado.tjse.jus.br": re.compile(
        rf"/api/v1/processos/{TJSE_NUMBER}(?:/movimentos(?:/\d{{1,12}}/anexos)?|/partes/\d{{1,12}})?"
    ),
    "documento-api.tjse.jus.br": re.compile(r"/v1/documentos/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"),
}
JWT_VALUE = re.compile(r"^[\w-]+\.[\w-]+\.[\w-]+$")
OAUTH_TOKEN = re.compile(
    r"""sessionStorage\.setItem\(\s*["']OAuth Token["']\s*,\s*["']([\w-]+\.[\w-]+\.[\w-]+)["']\s*\)"""
)
JS_OAUTH_SCAN = re.compile(
    r"""//[^\n]*|/\*[\s\S]*?\*/|"(?:\\(?:\r\n|[\s\S])|[^"\\\r\n])*"|'(?:\\(?:\r\n|[\s\S])|[^'\\\r\n])*'|`(?:\\[\s\S]|[^`\\])*`|"""
    r"""\bsessionStorage\s*\.\s*setItem\s*\(\s*["']OAuth Token["']\s*,\s*["']([\w-]+\.[\w-]+\.[\w-]+)["']\s*\)"""
)
TOKEN_LINK = re.compile(
    r"https://materializacao-api\.tjse\.jus\.br/app/materializacao/[\d.-]+/([\w-]+\.[\w-]+\.[\w-]+)"
)
MATERIALIZACAO_PATH = re.compile(r"^/app/materializacao/[\d.-]+/([^/]*)$")
TOKEN_MARGIN = 300  # seconds before the token's expiry when a new search is made instead
# Paths and words of requests that end the session or change the account: refused even under PANEL.
FORBIDDEN = re.compile(r"logout|logoff|sair|senha|alterar|excluir|cadastr|credenc|peticion|protocol", re.I)
# Words of a link that opens or acknowledges an act (and may give ciência): refused in a URL and in a menu label.
ACTS = re.compile(
    r"ci[eê]nc|tomar|visualiz|abrir|(?<![a-z])ler(?![a-z])|leitura|(?<![a-z])lid[ao]s?(?![a-z])|marcar", re.I
)
CAPTCHA_LENGTH = 6
CAPTCHA_PICTURES = 3
CODE_TTL = 600  # seconds a mailed code is waited for
MAX_HOPS = 5
EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
CODE = re.compile(r"^[A-Za-z0-9]{4,12}$")
EXPIRED = (
    "tjnet: código expirado. The e-mailed code was not sent within the time the login waits for it, so that login "
    "was dropped; repeat the read to start a new login and get a new code"
)


class TjnetError(RuntimeError):
    """The portal answered outside the shape the connector knows."""


class UnsafeRequest(PermissionError):
    """A request outside the connector's allow-list; refused before anything is sent."""


class TjnetSessionExpired(SessionExpired):
    pass


class CodeRequired(LoginFailed):
    """The portal mailed a code: the login waits for it (``submit_code``) and never sends the password again."""

    reason = "code_required"


class CodeExpired(CodeRequired):
    """The code was not handed over within ``CODE_TTL``: that login is dropped, and only the next call starts another."""


@dataclass
class Page:
    url: str
    html: str


@dataclass
class Session:
    http: requests.Session
    portal: object
    home: Page
    token: str | None = None  # the API's bearer token (``api_token``), never shown nor logged
    token_expires: float = 0.0

    def close(self):
        self.http.close()


@dataclass
class Pending:
    http: requests.Session
    cpf: str
    token: str
    emails: tuple
    started: float
    code: str | None = None


_pending: dict = {}
_lock = threading.Lock()


def config(key=PORTAL):
    return portals.tjnet(key)


def guard(portal, method, url):
    """``url`` when it is one of the connector's requests; ``UnsafeRequest`` otherwise."""
    parts = urlsplit(url)
    method = method.upper()
    path = parts.path
    if parts.scheme != "https" or (parts.hostname or "").lower() != portal.host or parts.port not in (None, 443):
        raise UnsafeRequest(f"refused: {method} outside {portal.host}")
    if parts.username or parts.password:
        raise UnsafeRequest("refused: URL with credentials")
    if method == "POST":
        if path not in POSTS:
            raise UnsafeRequest(f"refused: POST {path} is not one of the login requests")
        return url
    if method != "GET":
        raise UnsafeRequest(f"refused: {method}")
    target = unquote(path + "?" + parts.query)
    if FORBIDDEN.search(target):
        raise UnsafeRequest(f"refused: GET {path} ends the session or changes the account")
    if ACTS.search(target):
        raise UnsafeRequest(f"refused: GET {path} opens or acknowledges an act, which may give ciência")
    if path in (ENTRY, CAPTCHA) or (path.startswith(PANEL) and path.endswith(".wsp")):
        return url
    raise UnsafeRequest(f"refused: GET {path} is not a page the connector reads")


def api_guard(url):
    """``url`` when it is one of the API requests ``API_PATHS`` allows; ``UnsafeRequest`` otherwise."""
    parts = urlsplit(url)
    pattern = API_PATHS.get((parts.hostname or "").lower())
    if parts.scheme != "https" or pattern is None or parts.port not in (None, 443):
        raise UnsafeRequest("refused: API request outside the TJSE process API")
    if parts.username or parts.password or parts.query or not pattern.fullmatch(parts.path):
        raise UnsafeRequest(f"refused: GET {parts.path} is not an API read the connector makes")
    return url


def password_hash(password):
    """``calcMD5`` of the login page: MD5 hex of the password's characters taken as bytes (Latin-1)."""
    try:
        data = password.encode("latin-1")
    except UnicodeEncodeError:
        raise MissingLogin("the password has characters the portal's login page cannot send") from None
    return hashlib.md5(data).hexdigest()  # noqa: S324 - the portal's own scheme


def emails_of(params):
    """The distinct valid e-mails of ``params2FA`` (``[a@x, b@y],[phones]``), as the page's ``limpaParams2FA``."""
    match = re.search(r"\[([^\]]+)\]", params or "")
    if not match:
        return ()
    found = (item.strip() for item in match.group(1).split(","))
    return tuple(dict.fromkeys(item for item in found if EMAIL.match(item)))


def masked_email(email):
    user, _, domain = email.partition("@")
    return f"{user[:1]}***@{domain}"


def _request(http, portal, method, url, *, referer=None, **options):
    guard(portal, method, url)
    headers = {"Referer": referer or portal.login_url}
    headers.update(options.pop("headers", {}))
    response = http.request(
        method, url, headers=headers, impersonate=impersonate_for(portal), timeout=TIMEOUT, allow_redirects=False,
        **options,
    )  # fmt: skip
    log_request(method, url, response.status_code)
    return response


EXPIRED_PATH = re.compile(r"sessaoexpirou", re.I)
EXPIRED_HTML = re.compile(r"sess[aã]o\s+expirou|sessaoexpirou", re.I)


def _decode_html(response):
    content = getattr(response, "content", None)
    if isinstance(content, (bytes, bytearray)):
        try:
            return bytes(content).decode("utf-8")
        except UnicodeDecodeError:
            return bytes(content).decode("latin-1")
    return response.text


def is_expired_redirect(portal, url):
    """Whether a redirect target on ``portal.host`` sends the session to the login or ``/tjnet/sessaoExpirou.wsp``."""
    parts = urlsplit(url or "")
    if (
        parts.scheme != "https"
        or (parts.hostname or "").lower() != portal.host
        or parts.port not in (None, 443)
        or parts.username
        or parts.password
    ):
        return False
    path = parts.path
    return path.rstrip("/") == ENTRY.rstrip("/") or bool(EXPIRED_PATH.search(path))


def get(http, portal, url, *, referer=None, expired_on_403=False):
    """``Page`` of a GET, following redirects that stay inside the allow-list."""
    for _ in range(MAX_HOPS):
        response = _request(http, portal, "GET", url, referer=referer)
        if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("location"):
            url = urljoin(url, response.headers["location"])
            if is_expired_redirect(portal, url):
                raise TjnetSessionExpired("tjnet sent the session back to the login or expired-session page")
            continue
        if response.status_code == 403 and expired_on_403:
            raise TjnetSessionExpired("tjnet refused the session (HTTP 403)")
        if response.status_code >= 400:
            raise TjnetError(f"tjnet answered HTTP {response.status_code}")
        return Page(url, _decode_html(response))
    raise TjnetError("tjnet redirected too many times")


def is_login_page(html):
    return 'id="captchaImage"' in html or "loginjsoncpf" in html


def is_expired_page(html):
    text = html_lib.unescape(html or "")
    return is_login_page(text) or bool(EXPIRED_HTML.search(text))


def _check_authenticated(http, portal):
    """Verify the session against an authenticated read-only page: ``index.wsp`` answers 200 with a static frameset
    even without a login, while ``consultaUnificadaNumProcesso.wsp`` redirects to ``/tjnet/sessaoExpirou.wsp`` (or
    answers 403) once the session has expired."""
    page = get(http, portal, portal.url(SEARCH_FORM) + "?tmp.origem=2", referer=portal.url(MENU), expired_on_403=True)
    if is_expired_page(page.html):
        raise TjnetSessionExpired("tjnet answered the session check with its login or expired-session page")


def captcha_png(image_bytes):
    """The CAPTCHA on a white background: the digits are black on transparent, so a plain RGB conversion is black."""
    from PIL import Image

    image = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    white = Image.new("RGBA", image.size, "white")
    white.alpha_composite(image)
    buffer = io.BytesIO()
    white.convert("RGB").save(buffer, format="PNG")
    return buffer.getvalue()


def read_captcha(
    http, portal, *, read_locally=image_captcha.read_locally, read_with_model=image_captcha.read_with_model
):
    """The code of the session's current picture, only when two readings agree (local OCR and model, or the model
    twice); otherwise a new picture, up to ``CAPTCHA_PICTURES``. Nothing is posted here."""
    for _ in range(CAPTCHA_PICTURES):
        response = _request(http, portal, "GET", portal.url(CAPTCHA), referer=portal.login_url)
        if response.status_code != 200 or not response.content:
            raise TjnetError(f"tjnet CAPTCHA answered HTTP {response.status_code}")
        png = captcha_png(response.content)
        try:
            first = read_locally(png, CAPTCHA_LENGTH) or read_with_model(png, length=CAPTCHA_LENGTH)
            second = read_with_model(png, length=CAPTCHA_LENGTH)
        except image_captcha.UnreadableCaptcha:
            continue
        if first and first == second:
            return first
    raise image_captcha.UnreadableCaptcha("tjnet CAPTCHA: the readings never agreed; no password was sent")


def _json(response, label):
    try:
        return json.loads(response.text)
    except ValueError:
        raise TjnetError(f"tjnet {label} answered HTTP {response.status_code} without JSON") from None


def _refusal(data):
    """``LoginRejected`` for a refused login answer, None when it is not one."""
    if data.get("erro"):
        message = str(data["erro"])
    elif data.get("dados_incorretos"):
        message = str(data.get("msg") or "dados incorretos")
    elif data.get("msg_oab_suspensa"):
        return LoginRejected("tjnet: access suspended by the OAB", reason="blocked")
    else:
        return None
    reason = "captcha" if "captcha" in message.lower() else "credentials_refused"
    return LoginRejected(f'tjnet refused the login: "{mask_cpf(message)[:200]}"', reason=reason)


def _open_panel(http, portal):
    try:
        home = get(http, portal, portal.url(HOME), referer=portal.login_url)
    except TjnetSessionExpired:
        raise LoginRejected("tjnet accepted the login but did not open the panel", reason="unexpected") from None
    if is_expired_page(home.html):
        raise LoginRejected("tjnet accepted the login but did not open the panel", reason="unexpected")
    session = Session(http, portal, home)
    save_session(session)
    return session


def session_file(portal):
    """Where this account's panel session is kept between restarts (``TJNET_SESSION_DIR``, else the user cache).

    The office (hosted) and the CPF are in the path, so one account never opens another's session. The password is
    not: a session the portal still accepts stays good after the password changes, and ``forget_session`` drops it.
    """
    tenant = credentials.tenant()
    cpf = re.sub(r"\D", "", portal.env("USERNAME"))
    identity = hashlib.sha256(json.dumps([tenant, portal.host, cpf]).encode()).hexdigest()[:16]
    root = user_cache("tjnet", "TJNET_SESSION_DIR")
    return (root / "tenants" / tenant if tenant else root) / f"{portal.key}-{identity}.json"


def save_session(session):
    """Keep the session's cookies in ``session_file``, private to the service's user. A write that fails only costs
    the next restart a new code, so it never fails the login that just went through."""
    jar = getattr(getattr(session.http, "cookies", None), "jar", None) or ()
    cookies = [
        {"name": item.name, "value": item.value, "domain": item.domain, "path": item.path, "secure": item.secure}
        for item in jar
    ]
    if not cookies:
        return
    path = session_file(session.portal)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        descriptor, temporary = tempfile.mkstemp(dir=path.parent)  # 0600, swapped in whole
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                json.dump({"portal": session.portal.key, "cookies": cookies}, output)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    except OSError:
        log.warning("tjnet: the session could not be kept on disk; a restart will ask a new code", exc_info=True)


def forget_session(portal_key=PORTAL):
    """Drop the session kept on disk for the current account (its login changed or is being proved again)."""
    try:
        session_file(config(portal_key)).unlink(missing_ok=True)
    except OSError:
        log.warning("tjnet: the session kept on disk could not be removed", exc_info=True)


def restore_session(portal, http_factory=requests.Session):
    """The session kept on disk while the portal still opens the panel with it; None (and the file dropped) when
    there is none, it cannot be read or the portal sends it back to the login page. Only the panel GET is sent; a
    portal that is down raises as it would for a login, and the file stays for the next try."""
    path = session_file(portal)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["portal"] != portal.key or not data["cookies"]:
            raise ValueError("wrong or empty tjnet session file")
        cookies = [
            (item["name"], item["value"], item["domain"], item["path"], item["secure"]) for item in data["cookies"]
        ]
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, KeyError):
        forget_session(portal.key)
        return None
    http = http_factory()
    try:
        for name, value, domain, cookie_path, secure in cookies:
            http.cookies.set(name, value, domain=domain, path=cookie_path, secure=secure)
        home = get(http, portal, portal.url(HOME), referer=portal.login_url)
        if is_expired_page(home.html):
            raise TjnetSessionExpired("tjnet no longer opens the panel with the kept session")
        _check_authenticated(http, portal)
        return Session(http, portal, home)
    except TjnetSessionExpired:
        http.close()
        forget_session(portal.key)
        return None
    except BaseException:
        http.close()
        raise


def open_session(portal_key=PORTAL, *, http_factory=requests.Session, **options):
    """What the session pool calls for a session: the one kept on disk when the portal still takes it (a restart then
    asks nobody for a code), else ``login``. A login already waiting for its code is finished, not replaced."""
    portal = config(portal_key)
    with _lock:
        waiting = (credentials.tenant(), portal.key) in _pending
    if not waiting:
        session = restore_session(portal, http_factory)
        if session is not None:
            return session
    return login(portal_key, http_factory=http_factory, **options)


def _validate(pending, portal, code):
    response = _request(
        pending.http, portal, "POST", portal.url(VALIDATE),
        data=json.dumps({"tokenIdentificacao": pending.token, "tokenValidacao": code, "cpf": pending.cpf}),
        headers={"Content-Type": "application/json", "Accept": "text/plain, */*"},
    )  # fmt: skip
    if response.status_code == 401:
        raise LoginRejected("tjnet refused the e-mailed code", reason="otp_refused")
    if response.status_code != 200:
        raise TjnetError(f"tjnet code validation answered HTTP {response.status_code}")
    return _open_panel(pending.http, portal)


def _send_code(http, portal, cpf, params):
    emails = emails_of(params)
    if not emails:
        raise LoginRejected("tjnet asks for the e-mailed code but the account lists no e-mail", reason="unexpected")
    response = _request(
        http, portal, "POST", portal.url(GENERATE),
        data=json.dumps({"listaEmails": list(emails), "listaNumeroCelular": []}),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )  # fmt: skip
    if response.status_code != 200:
        raise TjnetError(f"tjnet did not send the code (HTTP {response.status_code})")
    data = _json(response, "code request")
    token = data.get("tokenIdentificacaoEmail") or data.get("tokenIdentificacaoSMS")
    if not isinstance(token, str) or not token:
        raise TjnetError("tjnet sent no code token")
    return emails, token


def submit_code(code, portal_key=PORTAL, *, clock=time.time):
    """Hand the e-mailed code to the login waiting for it; the next login (or read) finishes it."""
    code = (code or "").strip()
    if not CODE.match(code):
        raise ValueError("the code must be the letters/digits of the e-mail, nothing else")
    pending = _waiting((credentials.tenant(), portal_key), clock)
    if pending is None:
        raise ValueError("no tjnet login is waiting for a code: call a tjnet read first, then send the new code")
    pending.code = code


def _waiting(key, clock):
    """The login waiting for its code; ``CodeExpired`` (and the login dropped) when it waited past ``CODE_TTL``."""
    with _lock:
        pending = _pending.get(key)
        if pending is not None and clock() - pending.started > CODE_TTL:
            _pending.pop(key).http.close()
            raise CodeExpired(EXPIRED)
        return pending


def _drop(key):
    with _lock:
        return _pending.pop(key, None)


def login(portal_key=PORTAL, *, ask_code=None, http_factory=requests.Session, clock=time.time, solve=read_captcha):
    """One login. A login waiting for its code is finished with that code; otherwise CPF, password and CAPTCHA are
    posted once, and an e-mailed code is asked with ``ask_code`` (terminal) or awaited with ``CodeRequired``."""
    portal = config(portal_key)
    key = (credentials.tenant(), portal.key)
    pending = _waiting(key, clock)
    if pending is not None:
        code = pending.code or (ask_code(pending.emails) if ask_code else None)
        if not code:
            raise CodeRequired(_code_message(pending.emails, again=True))
        _drop(key)
        try:
            return _validate(pending, portal, code)
        except BaseException:
            pending.http.close()
            raise
    cpf, password = re.sub(r"\D", "", portal.env("USERNAME")), portal.env("PASSWORD")
    if len(cpf) != 11 or not password:
        raise MissingLogin(f"Set {portal.env_name('USERNAME')} (CPF) and {portal.env_name('PASSWORD')}")
    hashed = password_hash(password)
    http = http_factory()
    kept = False  # the HTTP session leaves this login open (logged in, or waiting for the code), else it is closed
    try:
        entry = get(http, portal, portal.login_url)
        if not is_login_page(entry.html):
            raise TjnetError("tjnet login page changed: no CPF/CAPTCHA form")
        captcha = solve(http, portal)
        response = _request(
            http, portal, "POST", portal.url(LOGIN),
            data={"tmp.cpf": cpf, "tmp.senha": hashed, "tmp.valorcaptcha": captcha},
            headers={"Accept": "application/json, text/javascript, */*", "X-Requested-With": "XMLHttpRequest"},
        )  # fmt: skip
        data = _json(response, "login")
        refusal = _refusal(data)
        if refusal is not None:
            raise refusal
        if str(data.get("validaToken")) == "0":
            session = _open_panel(http, portal)
            kept = True
            return session
        if not data.get("params2FA"):
            raise LoginRejected("tjnet answered the login with no known outcome", reason="unexpected")
        emails, token = _send_code(http, portal, cpf, data["params2FA"])
        pending = Pending(http, cpf, token, tuple(masked_email(item) for item in emails), clock())
        code = ask_code(pending.emails) if ask_code else None
        if code:
            session = _validate(pending, portal, code.strip())
            kept = True
            return session
        with _lock:
            _pending[key] = pending
        kept = True
        raise CodeRequired(_code_message(pending.emails))
    finally:
        if not kept:
            http.close()


def _code_message(emails, again=False):
    where = ", ".join(emails)
    head = "tjnet is still waiting for the code" if again else "tjnet mailed a login code"
    return (
        f"{head} to {where}. Ask the user for it, call tjnet_verify_login_code with it, then repeat this call "
        f"(the code is waited for {CODE_TTL // 60} minutes; the password is not sent again meanwhile)"
    )


def _token_exp_claim(token):
    """The raw numeric ``exp`` claim of a JWT (including ``0.0``), or ``None`` when absent or unreadable."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if not isinstance(claims, dict):
            return None
        value = claims.get("exp")
        if value is None or isinstance(value, bool):
            return None
        return float(value)
    except (IndexError, ValueError, TypeError, AttributeError):
        return None


def token_expiry(token):
    """The ``exp`` of a JWT (seconds since the epoch), 0 when it cannot be read. Only that claim is decoded: the
    others name the lawyer and are never kept."""
    expiry = _token_exp_claim(token)
    return expiry if expiry is not None else 0.0


def _oauth_token_from_html(html):
    """Extract the OAuth JWT from ``<script>`` tags in ``main.wsp``, ignoring HTML/JS comments and string literals."""
    soup = BeautifulSoup(html or "", "html.parser")
    for script in soup.find_all("script"):
        source = script.string or script.get_text()
        for match in JS_OAUTH_SCAN.finditer(source):
            if match.group(1):
                return match.group(1)
    return None


def _materializacao_token(html):
    """Inspect ``<a href>`` links to ``materializacao-api.tjse.jus.br/app/materializacao/<CNJ>/<token>``.

    Returns ``("token", jwt)``, ``("empty", None)`` when the link exists with an empty token segment (even with a
    query string or fragment), or ``("missing", None)`` when no such link is present.
    """
    saw_empty = False
    soup = BeautifulSoup(html or "", "html.parser")
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"]
        if not isinstance(href, str):
            continue
        try:
            parts = urlsplit(href.strip())
            port = parts.port
        except ValueError:
            continue
        if (
            parts.scheme != "https"
            or (parts.hostname or "").lower() != "materializacao-api.tjse.jus.br"
            or port not in (None, 443)
        ):
            continue
        match = MATERIALIZACAO_PATH.fullmatch(parts.path)
        if not match:
            continue
        candidate = match.group(1)
        if JWT_VALUE.fullmatch(candidate):
            return "token", candidate
        if candidate == "":
            saw_empty = True
    return ("empty", None) if saw_empty else ("missing", None)


def _usable_main_token(token, now, rejected):
    """Whether a JWT read from ``main.wsp`` is fresh enough to use without falling back to ``respnumprocesso.wsp``."""
    if not token or (rejected and token == rejected):
        return False
    expiry = _token_exp_claim(token)
    return not (expiry is not None and expiry <= now)


def api_token(session, number, *, clock=time.time, rejected=None):
    """The API token: the one kept in the session while it is valid, else read from ``main.wsp`` (which mints the
    lawyer's OAuth JWT in ``sessionStorage`` and initializes the portal session's token), falling back to a
    "Número do Processo" search when ``main.wsp`` carries no usable token (empty, already expired, or equal to
    ``rejected``)."""
    now = clock()
    if session.token and now < session.token_expires - TOKEN_MARGIN:
        return session.token
    from jurisync.core.errors import NotFound

    portal = session.portal
    try:
        main_page = get(session.http, portal, portal.url(MAIN), referer=portal.url(INDEX2), expired_on_403=True)
        if is_expired_page(main_page.html):
            raise TjnetSessionExpired("tjnet answered the panel main frame with its login or expired-session page")
        token = _oauth_token_from_html(main_page.html)
        if _usable_main_token(token, now, rejected):
            expiry = _token_exp_claim(token)
            session.token, session.token_expires = token, expiry if expiry is not None else now + 3600
            return session.token

        form = portal.url(SEARCH_FORM) + "?tmp.origem=2"
        form_page = get(session.http, portal, form, referer=portal.url(MENU), expired_on_403=True)
        if is_expired_page(form_page.html):
            raise TjnetSessionExpired("tjnet answered the process search form with its login or expired-session page")
        response = _request(
            session.http, portal, "POST", portal.url(SEARCH) + "?tmp_origem=2", referer=form,
            data={"g-recaptcha-response": "", "TMP_NPRO": number, "TMP_QTDE": ""},
        )  # fmt: skip
        if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("location"):
            target = urljoin(portal.url(SEARCH), response.headers["location"])
            if is_expired_redirect(portal, target):
                raise TjnetSessionExpired("tjnet sent the session back to the login or expired-session page")
            guard(portal, "GET", target)
        if response.status_code == 403:
            raise TjnetSessionExpired("tjnet refused the process search session (HTTP 403)")
        if response.status_code >= 400:
            raise TjnetError(f"tjnet process search answered HTTP {response.status_code}")
        html = _decode_html(response)
        if is_expired_page(html):
            raise TjnetSessionExpired("tjnet answered the process search with its login or expired-session page")
    except TjnetSessionExpired:
        forget_session(portal.key)
        raise
    kind, found = _materializacao_token(html)
    if kind != "token" or not found:
        if kind == "empty":
            raise TjnetError(
                "tjnet returned a Processo Materializado link without an API token (the portal session did not mint "
                "an OAuth token)"
            )
        raise NotFound(
            f"the TJSE Portal do Advogado shows no process {number} to this account (not found, sealed, or of "
            "another system)"
        )
    expiry = _token_exp_claim(found)
    session.token, session.token_expires = found, expiry if expiry is not None else now + 3600
    return session.token


def api_get(session, url, number, *, accept="application/json", clock=time.time):
    """One API GET with the account's token; a refused token (401/403) gets one renewal and one retry."""
    api_guard(url)
    rejected = None
    for attempt in range(2):
        token = api_token(session, number, clock=clock, rejected=rejected)
        response = session.http.request(
            "GET", url, impersonate=impersonate_for(session.portal), timeout=TIMEOUT, allow_redirects=False,
            headers={"Authorization": f"Bearer {token}", "Accept": accept,
                     "Origin": "https://materializacao-api.tjse.jus.br"},
        )  # fmt: skip
        log_request("GET", url, response.status_code)
        if response.status_code in (401, 403) and attempt == 0:
            rejected = token
            session.token = None
            continue
        return response
    return response


def refresh(portal_key, session):
    """The session when an authenticated page still opens; None makes the pool log in again."""
    try:
        home = get(session.http, session.portal, session.portal.url(HOME))
        if is_expired_page(home.html):
            raise TjnetSessionExpired("tjnet no longer opens the panel")
        _check_authenticated(session.http, session.portal)
    except TjnetSessionExpired:
        forget_session(session.portal.key)
        return None
    except TjnetError:
        return None
    session.home = home
    return session
