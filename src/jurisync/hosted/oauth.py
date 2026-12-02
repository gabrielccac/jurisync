"""The authorization server MCP clients (Claude, ChatGPT) talk to: dynamic registration, a sign-in page, tokens.

Built on the SDK's ``OAuthAuthorizationServerProvider``; the SDK serves the OAuth endpoints and checks PKCE, redirect
URIs and client authentication. This module decides who the user is (e-mail + password of a tenant user) and records
which tenant every code and token acts for. Access tokens last one hour; refresh tokens 30 days and rotate on use.
A refresh token presented again after its rotation is refused and leaves a line in the office's audit trail. With
``JURISYNC_REVOKE_REFRESH_REUSE=1`` it also revokes every token that descends from the same sign-in (a copy in someone
else's hands); off by default until Claude's and ChatGPT's real behaviour has been watched in production.

Anyone may register a client, but only with redirect URIs on Claude's or ChatGPT's hosts, on this machine, or on a
host the operator allows in ``JURISYNC_OAUTH_REDIRECT_HOSTS``: a link that sends the code anywhere else is refused at
registration, and a client stored before the rule (or after the operator dropped its host) is treated as unknown.

The sign-in is tied to the browser that opened ``/authorize``: that response sets a per-request cookie and ``/login``
answers only to the browser holding it. A ``/login`` link passed to someone else is dead. A whole ``/authorize`` link
passed to someone else still works, which is why the page names the client and the host that receives the access.

No user is forced to replace a password the operator set (``user add``, ``user password``, ``provision apply``): any
user may choose a new one before the code is issued by ticking the box on the sign-in page. The forced step is still
here for a user marked ``must_change`` in the store, which no command sets today.
"""

import hashlib
import hmac
import html
import logging
import os
import secrets
import time
from collections.abc import Collection, Iterable
from contextvars import ContextVar
from dataclasses import dataclass, replace
from types import SimpleNamespace
from urllib.parse import urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    IdentityAssertionParams,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.transport_security import RequestBodyLimitMiddleware
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route, request_response
from starlette.types import ASGIApp, Receive, Scope, Send

from jurisync.hosted import limits
from jurisync.hosted.store import MIN_PASSWORD, MfaFailure, Store, client_name, digest
from jurisync.hosted.throttle import WINDOW, Throttle, request_address

log = logging.getLogger(__name__)

SCOPE = "jurisync"
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
CODE_TTL = 300
# A client that lost the answer of a refresh, or a second worker of the same client, may send the rotated token again:
# inside this window (seconds) that is refused and nothing else happens. After it the reuse is recorded in the office's
# audit, and the whole token family is revoked only when REVOKE_REUSE_VAR is on.
REUSE_GRACE = 120
REUSE_GRACE_VAR = "JURISYNC_REFRESH_REUSE_GRACE_SECONDS"
REVOKE_REUSE_VAR = "JURISYNC_REVOKE_REFRESH_REUSE"
PENDING_TTL = 600
MAX_PENDING = 2000
MAX_CLIENTS = 500
MAX_CLIENT_INFO = 16 * 1024
# Registrations one address may send per throttle window. Claude and ChatGPT register from their own servers, one
# address for many offices, so this is far above a busy onboarding day and far below what fills the client table.
MAX_REGISTRATIONS = 60
PURGE_EVERY = 3600
LOGIN_PATH = "/login"
FILING_APPROVAL_PATH = "/protocolo/aprovar"
FILING_APPROVAL_CLIENT = "jurisync-internal-filing-approval"
LOGIN_COOKIE = "jurisync_login_"
MAX_LOGIN_BODY = 64 * 1024
MAX_PASSWORD_CHECKS = 4
# Where Claude and ChatGPT receive the authorization code. Registration accepts redirects only to these, to this machine
# and to the hosts in REDIRECT_HOSTS_VAR; an operator-allowed host still gets a warning on the sign-in page.
KNOWN_HOSTS = {"claude.ai", "claude.com", "chatgpt.com", "chat.openai.com"}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
REDIRECT_HOSTS_VAR = "JURISYNC_OAUTH_REDIRECT_HOSTS"
# Only the current /authorize response needs the plaintext cookie value.
_browser_cookie: ContextVar[tuple[str, str] | None] = ContextVar("oauth_browser_cookie", default=None)


@dataclass(frozen=True)
class Pending:
    client_id: str
    client_name: str | None
    params: AuthorizationParams
    user: tuple[str, str, str] | None  # e-mail, tenant, stored hash once the password matched
    change_password: bool = False


def login_cookie(request_id: str) -> str:
    """One cookie name per request, so sign-ins started side by side in one browser do not overwrite each other."""
    return LOGIN_COOKIE + hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:16]


def redirect_hosts(value: str | None) -> frozenset[str]:
    """The extra redirect hosts an operator allows, from ``REDIRECT_HOSTS_VAR`` (comma or space separated)."""
    return frozenset(host.strip().lower() for host in (value or "").replace(",", " ").split())


class Provider:
    def __init__(
        self, store: Store, base_url: str, issuer: str | None = None, allowed_hosts: Iterable[str] = ()
    ) -> None:
        self.store = store
        self.base_url = base_url.rstrip("/")
        # RFC 9207: must be the exact string the metadata document gives as ``issuer``.
        self.issuer = issuer or self.base_url
        self.allowed_hosts = frozenset(allowed_hosts)
        self._purged = time.monotonic()
        self.store.purge()

    def housekeeping(self) -> None:
        """Drop expired OAuth state from the store, at most once per ``PURGE_EVERY``."""
        now = time.monotonic()
        if now - self._purged >= PURGE_EVERY:
            self._purged = now
            self.store.purge()

    # Clients

    def refused_redirects(self, client: OAuthClientInformationFull) -> list[str]:
        return [str(uri) for uri in client.redirect_uris or () if not redirect_allowed(uri, self.allowed_hosts)]

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if client_id == FILING_APPROVAL_CLIENT:
            return None  # Internal sign-ins only produce browser approval codes.
        info = await limits.in_control(self.store.client, client_id)
        client = OAuthClientInformationFull.model_validate_json(info) if info else None
        return None if client is None or self.refused_redirects(client) else client

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        info = client_info.model_dump_json()
        if len(info) > MAX_CLIENT_INFO:
            raise RegistrationError("invalid_client_metadata", "client metadata is too large")
        refused = self.refused_redirects(client_info)
        if refused or not client_info.redirect_uris:
            raise RegistrationError(
                "invalid_redirect_uri",
                f"redirect URI not allowed on this server: {', '.join(refused) or 'none given'}",
            )
        self.store.save_client(client_info.client_id, info)
        self.store.prune_clients(MAX_CLIENTS)

    # Authorization: park the request, send the browser to the sign-in page

    async def authorize(self, client: OAuthClientInformationFull | SimpleNamespace, params: AuthorizationParams) -> str:
        request_id, browser = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        await limits.in_control(self._park, request_id, browser, client, params)
        _browser_cookie.set((request_id, browser))
        return f"{self.base_url}{LOGIN_PATH}?request={request_id}"

    def _park(self, request_id, browser, client, params):
        self.housekeeping()
        self.store.save_pending(
            request_id,
            browser,
            client.client_id,
            client.client_name,
            params.model_dump_json(),
            PENDING_TTL,
            MAX_PENDING,
        )

    def pending(self, request_id: str, browser: str | None) -> Pending | None:
        """The parked request, only for the browser that opened ``/authorize`` (it holds the cookie value)."""
        if not request_id or not browser:
            return None
        row = self.store.pending(request_id)
        if row is None or not hmac.compare_digest(row["browser_digest"], digest(browser)):
            return None
        user = None
        if row["current"] and hmac.compare_digest(row["credential_digest"], digest(row["current"])):
            user = (row["verified_email"], row["verified_tenant"], row["current"])
        return Pending(
            row["client_id"],
            row["client_name"],
            AuthorizationParams.model_validate_json(row["params"]),
            user,
            bool(user and row["change_password"]),
        )

    def complete(
        self,
        request_id: str,
        entry: Pending,
        email: str,
        tenant: str,
        current: str,
        address: str,
        new_password: str | None = None,
        mfa_code: str | None = None,
    ) -> str | MfaFailure | None:
        """Issue the authorization code for a signed-in user and return where to send the browser.

        A request is used once: None when it is gone (expired, or completed by a parallel submit).
        """
        params = entry.params
        internal_review = entry.client_id == FILING_APPROVAL_CLIENT and str(params.redirect_uri).startswith(
            f"{self.base_url}{FILING_APPROVAL_PATH}?"
        )
        if not internal_review and not redirect_allowed(params.redirect_uri, self.allowed_hosts):
            return None
        code = secrets.token_urlsafe(32)
        record = AuthorizationCode(
            code=code,
            scopes=params.scopes or [SCOPE],
            expires_at=time.time() + CODE_TTL,
            client_id=entry.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject=email,
        )
        result = self.store.finish_pending(
            request_id,
            code,
            tenant,
            current,
            record.model_dump(mode="json"),
            record.expires_at,
            new_password=new_password,
            mfa_code=mfa_code,
            address=address,
        )
        if isinstance(result, MfaFailure):
            return result
        if not result:
            return None
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state, iss=self.issuer)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        found = await limits.in_control(self.store.code, authorization_code)
        if found is None:
            return None
        code = AuthorizationCode.model_validate({**found[1], "code": authorization_code})
        return code if code.client_id == client.client_id else None

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        return await limits.in_control(self._exchange_code, client.client_id, authorization_code)

    def _exchange_code(self, client_id, authorization_code):
        with self.store.transaction():
            found = self.store.take_code(authorization_code.code, client_id)
            if found is not None:
                tenant, record = found
                return self._issue(client_id, tenant, record.get("subject") or "", record["scopes"], record["resource"])
        raise TokenError("invalid_grant", "authorization code expired or already used")

    # Tokens

    def _issue(self, client_id, tenant, subject, scopes, resource, family=None):
        """``family``: the one of the refresh token being rotated; a sign-in starts a new one."""
        self.housekeeping()
        access, refresh, pair = secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_hex(16)
        now = int(time.time())
        common = {
            "client_id": client_id,
            "tenant": tenant,
            "subject": subject,
            "scopes": scopes,
            "resource": resource,
            "pair": pair,
            "family": family or pair,
        }
        self.store.save_token(access, kind="access", expires=now + ACCESS_TTL, **common)
        self.store.save_token(refresh, kind="refresh", expires=now + REFRESH_TTL, **common)
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, refresh_token=refresh, scope=" ".join(scopes))

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        row = await limits.in_control(self.store.token, refresh_token, "refresh")
        if row is None:
            await limits.in_control(self._revoke_reused, refresh_token)
            return None
        if row["client_id"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=row["scopes"],
            expires_at=row["expires"],
            resource=row["resource"],
            subject=row["subject"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        return await limits.in_control(self._exchange_refresh, client.client_id, refresh_token, scopes)

    def _exchange_refresh(self, client_id, refresh_token, scopes):
        row = self.store.token(refresh_token.token, "refresh")
        if row is not None:
            with self.store.transaction():
                if self.store.user_tenant(row["subject"]) != row["tenant"]:
                    self.store.delete_pair(refresh_token.token)
                elif (family := self.store.rotate(refresh_token.token)) is not None:
                    return self._issue(
                        client_id, row["tenant"], row["subject"], scopes or row["scopes"], row["resource"], family
                    )
        raise TokenError("invalid_grant", "refresh token expired or revoked")

    def _revoke_reused(self, refresh_token):
        """An unknown refresh token may be one already rotated: the office's audit says so, and with
        ``REVOKE_REUSE_VAR`` on the tokens of that sign-in end."""
        revoke = os.environ.get(REVOKE_REUSE_VAR, "").strip().lower() in ("1", "true", "yes", "on")
        reused = self.store.refresh_reuse(refresh_token, reuse_grace(), revoke=revoke)
        if reused is None:
            return
        client = client_name(self.store.client(reused["client_id"])) or reused["client_id"]
        outcome = "conexões desse login encerradas" if revoke else f"nada revogado ({REVOKE_REUSE_VAR} desligado)"
        self.store.log(
            reused["tenant"],
            reused["subject"],
            "refresh token reutilizado",
            f"{outcome}; cliente {client}, {reused['seconds']} s depois da rotação",
        )
        log.warning(
            "rotated refresh token presented again %s s after its rotation (office %s, client %s): %s",
            reused["seconds"],
            reused["tenant"],
            client,
            "token family revoked" if revoke else "recorded only",
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = await limits.in_control(self.store.token, token, "access")
        if row is None:
            return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=row["scopes"],
            expires_at=row["expires"],
            resource=row["resource"],
            subject=row["subject"],
            claims={"tenant": row["tenant"]},
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        await limits.in_control(self.store.delete_pair, token.token)

    async def exchange_identity_assertion(
        self, client: OAuthClientInformationFull, params: IdentityAssertionParams
    ) -> OAuthToken:
        # The SDK's protocol asks for it; the grant (SEP-990) is not enabled here, so the token endpoint never calls it.
        # Same refusal as the SDK's default.
        raise TokenError(
            error="unsupported_grant_type",
            error_description="The JWT bearer grant is not supported by this authorization server",
        )


class BrowserBinding:
    """Wraps the SDK's ``/authorize`` endpoint: its redirect to the sign-in page also sets that request's cookie.

    The SDK builds the redirect from the URL ``Provider.authorize`` returns and offers no way to add a header, so the
    cookie is added here, on the same response. Whoever follows the redirect without it (a forwarded ``/login`` link)
    gets the "start again" page.
    """

    def __init__(self, app: ASGIApp, provider: Provider) -> None:
        self.app = app
        self.prefix = f"{provider.base_url}{LOGIN_PATH}?"
        self.secure = "; Secure" if provider.base_url.startswith("https://") else ""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_cookie(message):
            if message["type"] == "http.response.start":
                cookie = self.cookie(dict(message.get("headers", ())).get(b"location", b"").decode("latin-1"))
                if cookie:
                    message = {**message, "headers": [*message["headers"], (b"set-cookie", cookie.encode("latin-1"))]}
            await send(message)

        context = _browser_cookie.set(None)
        try:
            await self.app(scope, receive, send_with_cookie)
        finally:
            _browser_cookie.reset(context)

    def cookie(self, location: str) -> str | None:
        binding = _browser_cookie.get()
        if binding is None:
            return None
        request_id, secret = binding
        if location != f"{self.prefix}request={request_id}":
            return None
        return (
            f"{login_cookie(request_id)}={secret}; Path={LOGIN_PATH}; Max-Age={PENDING_TTL}; HttpOnly; SameSite=Lax"
            f"{self.secure}"
        )


class RegistrationLimit:
    """Wraps the SDK's ``/register`` endpoint, which anyone may call: past ``MAX_REGISTRATIONS`` requests in the window,
    an address gets 429 until the window moves on. Every request counts, accepted or refused."""

    def __init__(self, app: ASGIApp, throttle: Throttle) -> None:
        self.app = app
        self.throttle = throttle

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] == "POST":
            address = request_address(Request(scope))
            if self.throttle.blocked(address):
                log.warning("registration limit reached for address %s: 429 until the window moves on", address)
                refusal = JSONResponse(
                    {"error": "too_many_requests", "error_description": "too many registrations; try again later"},
                    status_code=429,
                    headers={"Retry-After": str(WINDOW), "Cache-Control": "no-store"},
                )
                return await refusal(scope, receive, send)
            self.throttle.fail(address)
        await self.app(scope, receive, send)


def reuse_grace() -> int:
    """Seconds after a rotation during which a reused refresh token is only refused (``REUSE_GRACE_VAR``)."""
    try:
        return max(0, int(os.environ.get(REUSE_GRACE_VAR, "").strip() or REUSE_GRACE))
    except ValueError:
        return REUSE_GRACE


def redirect_allowed(redirect_uri: str | AnyUrl, allowed_hosts: Collection[str] = frozenset()) -> bool:
    """Whether the code may go there: https on Claude's, ChatGPT's or an operator-allowed host, or this machine."""
    parts = urlsplit(str(redirect_uri))
    host = (parts.hostname or "").lower()
    return (parts.scheme == "https" and (host in KNOWN_HOSTS or host in allowed_hosts)) or (
        parts.scheme in ("http", "https") and host in LOCAL_HOSTS
    )


def redirect_target(redirect_uri: str | AnyUrl) -> tuple[str, bool]:
    """``(what to show, known)``: known for Claude, ChatGPT and this machine; any other host gets the warning."""
    parts = urlsplit(str(redirect_uri))
    host = parts.hostname or ""
    shown = host if host and parts.scheme in ("http", "https") else f"{parts.scheme}://{host}"
    return shown, redirect_allowed(redirect_uri)


def client_label(client_name: str | None) -> str:
    name = " ".join("".join(char for char in (client_name or "") if char.isprintable()).split())[:60]
    return f"O aplicativo <strong>“{html.escape(name)}”</strong>" if name else "Um aplicativo sem nome"


PAGE = """<!doctype html><html lang="pt-BR"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Jurisync</title>
<body style="font-family:system-ui;max-width:26rem;margin:4rem auto;padding:0 1rem">
<h1>Entrar no Jurisync</h1>
<p>{client} receberá acesso aos processos do seu escritório pelo Jurisync. Depois de entrar, você será enviado de
volta para <strong>{host}</strong>.</p>
{warning}
<p>Entre com o e-mail e a senha do seu escritório.</p>
{error}
<form method="post" action="/login">
<input type="hidden" name="request" value="{request}">
<p><label>E-mail<br><input name="email" type="email" required autofocus autocomplete="username"
 style="width:100%;padding:.6rem;font-size:1rem"></label></p>
<p><label>Senha<br><input name="password" type="password" required autocomplete="current-password"
 style="width:100%;padding:.6rem;font-size:1rem"></label></p>
<p><label><input name="change" type="checkbox" value="1"> Quero trocar minha senha</label></p>
<p><button style="padding:.6rem 1.2rem;font-size:1rem">Entrar e autorizar</button></p>
</form></body></html>"""

CHANGE_PAGE = """<!doctype html><html lang="pt-BR"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Jurisync</title>
<body style="font-family:system-ui;max-width:26rem;margin:4rem auto;padding:0 1rem">
<h1>Escolha uma senha nova</h1>
<p>{reason}</p>
{error}
<form method="post" action="/login">
<input type="hidden" name="request" value="{request}">
<p><label>E-mail<br><input name="email" type="email" value="{email}" readonly autocomplete="username"
 style="width:100%;padding:.6rem;font-size:1rem"></label></p>
<p><label>Senha nova (mínimo de {minimum} caracteres)<br><input name="new_password" type="password" required
 minlength="{minimum}" autofocus autocomplete="new-password" style="width:100%;padding:.6rem;font-size:1rem"></label></p>
<p><label>Repita a senha nova<br><input name="confirm" type="password" required minlength="{minimum}"
 autocomplete="new-password" style="width:100%;padding:.6rem;font-size:1rem"></label></p>
{mfa}
<p><button style="padding:.6rem 1.2rem;font-size:1rem">Salvar senha e autorizar</button></p>
</form></body></html>"""

MFA_INPUT = """<p><label>{label}<br>
<input name="mfa_code" type="text" required autocomplete="one-time-code" maxlength="32"
 style="width:100%;padding:.6rem;font-size:1rem"></label></p>"""
MFA_PAGE = """<!doctype html><html lang="pt-BR"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Jurisync</title>
<body style="font-family:system-ui;max-width:26rem;margin:4rem auto;padding:0 1rem">
<h1>Verificação em duas etapas</h1>
{error}
{form}
</body></html>"""
MFA_FORM = """
<form method="post" action="/login">
<input type="hidden" name="request" value="{request}">
{mfa}
<p><button style="padding:.6rem 1.2rem;font-size:1rem">Confirmar e autorizar</button></p>
</form>"""

FORCED = (
    "A sua senha foi definida pelo administrador do Jurisync. Para continuar, escolha uma senha que só você conheça."
)
CHOSEN = "Escolha a senha nova. As conexões abertas com a senha antiga serão encerradas."
TOTP_SUSPENDED = (
    "Seu autenticador foi suspenso por excesso de tentativas. Use um código de recuperação ou contate o administrador."
)

WARNING = (
    "<p style='border:2px solid #b00020;color:#b00020;padding:.8rem'><strong>Atenção:</strong> {host} não é um "
    "endereço conhecido do Claude nem do ChatGPT. Continue somente se foi você quem iniciou esta conexão agora, em um "
    "aplicativo em que confia. Se você recebeu este link de outra pessoa, feche esta página.</p>"
)

PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}

# One answer for every reason a request cannot go on (expired, used, unknown, or opened in another browser).
EXPIRED = HTMLResponse(
    "<!doctype html><meta charset='utf-8'><p style='font-family:system-ui;margin:4rem auto;max-width:26rem'>"
    "Este pedido de acesso expirou ou não foi iniciado neste navegador. Volte ao aplicativo e conecte de novo.</p>",
    status_code=400,
    headers=PAGE_HEADERS,
)


def login_routes(provider: Provider, throttle: Throttle, address_throttle: Throttle) -> list[Route]:
    checking = [0]  # password checks running in threads right now

    def respond(template, request_id, error, status_code, **fields):
        message = f"<p style='color:#b00020'>{html.escape(error)}</p>" if error else ""
        content = template.format(request=html.escape(request_id, quote=True), error=message, **fields)
        return HTMLResponse(content, status_code=status_code, headers=PAGE_HEADERS)

    def page(request_id, entry, error="", status_code=200):
        host, known = redirect_target(entry.params.redirect_uri)
        host = html.escape(host)
        warning = "" if known else WARNING.format(host=f"<strong>{host}</strong>")
        return respond(
            PAGE, request_id, error, status_code, client=client_label(entry.client_name), host=host, warning=warning
        )

    async def step_page(request_id, entry, email, status, error="", status_code=200):
        if status == "missing":
            return respond(MFA_PAGE, request_id, "Peça ao administrador para cadastrar seu autenticador.", 403, form="")
        mfa = ""
        if status == "enrolled":
            mfa = MFA_INPUT.format(label="Código do autenticador ou código de recuperação")
        elif status == "suspended":
            mfa = f"<p>{TOTP_SUSPENDED}</p>" + MFA_INPUT.format(label="Código de recuperação")
        if entry.change_password:
            reason = FORCED if await limits.in_control(provider.store.must_change, email) else CHOSEN
            return respond(
                CHANGE_PAGE,
                request_id,
                error,
                status_code,
                reason=reason,
                email=html.escape(email, quote=True),
                minimum=MIN_PASSWORD,
                mfa=mfa,
            )
        form = MFA_FORM.format(request=html.escape(request_id, quote=True), mfa=mfa)
        return respond(MFA_PAGE, request_id, error, status_code, form=form)

    def finish(request_id, target):
        if target is None:
            return EXPIRED
        response = RedirectResponse(target, status_code=302, headers={"Cache-Control": "no-store"})
        response.delete_cookie(login_cookie(request_id), path=LOGIN_PATH)
        return response

    async def checked(function, *args):
        """Run a scrypt-bound store call off the event loop, at most ``MAX_PASSWORD_CHECKS`` at once; None when busy."""
        if checking[0] >= MAX_PASSWORD_CHECKS:
            return None
        checking[0] += 1
        try:
            return (await limits.in_control(function, *args),)
        finally:
            checking[0] -= 1

    async def complete(request_id, entry, user, form, address):
        email, tenant, current = user
        status = await limits.in_control(provider.store.mfa_status, email)
        if status == "missing":
            return await step_page(request_id, entry, email, status)
        password = None
        if entry.change_password:
            password = str(form.get("new_password", ""))
            error, status_code = "", 200
            if password != str(form.get("confirm", "")):
                error = "As duas senhas não conferem."
            elif len(password) < MIN_PASSWORD:
                error = f"Use pelo menos {MIN_PASSWORD} caracteres."
            else:
                same = await checked(provider.store.authenticate, email, password)
                if same is None:
                    error, status_code = "Servidor ocupado. Tente de novo em instantes.", 503
                elif same[0] is not None:
                    error = "Escolha uma senha diferente da atual."
            if error:
                return await step_page(request_id, entry, email, status, error, status_code)
        mfa_code = str(form.get("mfa_code", "")) if "mfa_code" in form else None
        completed = await checked(
            provider.complete, request_id, entry, email, tenant, current, address, password, mfa_code
        )
        if completed is None:
            return await step_page(
                request_id, entry, email, status, "Servidor ocupado. Tente de novo em instantes.", 503
            )
        target = completed[0]
        if isinstance(target, MfaFailure):
            if target.reason == "exhausted":
                return EXPIRED
            if target.reason == "missing":
                return await step_page(request_id, entry, email, "missing")
            if target.reason == "required":
                return await step_page(request_id, entry, email, "suspended" if status == "suspended" else "enrolled")
            if target.reason == "suspended":
                if target.request_expired:
                    return respond(
                        MFA_PAGE,
                        request_id,
                        f"{TOTP_SUSPENDED} Volte ao aplicativo e conecte de novo.",
                        403,
                        form="",
                    )
                return await step_page(request_id, entry, email, "suspended", status_code=403)
            if target.reason == "unavailable":
                return await step_page(request_id, entry, email, "enrolled", "Autenticador indisponível.", 503)
            invalid = target.reason == "invalid"
            error = "Código inválido ou já utilizado." if invalid else ""
            if target.wait:
                error = f"{error} Aguarde {target.wait} s antes de tentar de novo.".strip()
            return await step_page(request_id, entry, email, status, error, 400 if invalid else 429)
        return finish(request_id, target)

    async def parked(request: Request, request_id):
        return await limits.in_control(provider.pending, request_id, request.cookies.get(login_cookie(request_id)))

    async def show(request: Request):
        request_id = request.query_params.get("request", "")
        entry = await parked(request, request_id)
        if entry is None:
            return EXPIRED
        if entry.user is not None:
            email = entry.user[0]
            status = await limits.in_control(provider.store.mfa_status, email)
            if entry.change_password or status != "optional":
                return await step_page(request_id, entry, email, status)
        return page(request_id, entry)

    async def submit(request: Request):
        form = await request.form()
        request_id = str(form.get("request", ""))
        entry = await parked(request, request_id)
        if entry is None:
            return EXPIRED
        address = request_address(request)
        if entry.user is not None:
            return await complete(request_id, entry, entry.user, form, address)
        if "new_password" in form or "mfa_code" in form:
            return EXPIRED
        email = str(form.get("email", "")).strip().lower()
        if throttle.blocked(email) or address_throttle.blocked(address):
            return page(request_id, entry, "Muitas tentativas. Aguarde 15 minutos e tente de novo.", 429)
        # scrypt takes a while by design: off the event loop, so tool calls keep flowing meanwhile.
        found = await checked(provider.store.credential, email, str(form.get("password", "")))
        if found is None:
            return page(request_id, entry, "Servidor ocupado. Tente de novo em instantes.", 503)
        if found[0] is None:
            throttle.fail(email)
            address_throttle.fail(address)
            return page(request_id, entry, "E-mail ou senha incorretos.")
        tenant, current = found[0]
        throttle.clear(email)
        change = bool(form.get("change") or await limits.in_control(provider.store.must_change, email))
        verified = await limits.in_control(provider.store.verify_pending, request_id, email, tenant, current, change)
        if not verified:
            return EXPIRED
        entry = replace(entry, change_password=change)
        if change:
            status = await limits.in_control(provider.store.mfa_status, email)
            return await step_page(request_id, entry, email, status)
        return await complete(request_id, entry, (email, tenant, current), form, address)

    return [
        Route(LOGIN_PATH, show, methods=["GET"]),
        Route(LOGIN_PATH, RequestBodyLimitMiddleware(request_response(submit), MAX_LOGIN_BODY), methods=["POST"]),
    ]
