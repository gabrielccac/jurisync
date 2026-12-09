"""eproc login with the A3 token, over HTTP (no browser), then the portal's TOTP.

Supported: Keycloak X.509 (TJRS, TJSC, TRF4, TRF6). The "certificate" button reloads the same Keycloak URL on a
sibling mTLS host (``keycloak-httpd-mtls.tjrs.jus.br``, ``cert-sso.tjsc.jus.br``), which asks for the certificate in
the handshake and shows the X.509 confirmation form; the OTP form follows. The TLS exchange goes through
``jurisync.core.mtls`` with the key kept inside the token. A portal whose entry may answer with a bot challenge
(TRF6, ``certificate.BROWSER_ENTRY``) is opened in a headless browser only to reach that login page, as the A1 login
does; the browser types and clicks nothing.

Classic login form (TJMG, TRF2): its "Certificado Digital" button (``SubmitCert()``) posts the form, without user or
password, to the certificate address (``destino_v2_cert``); that login goes through ``http_login`` (the token answers
at ``priv/login_cert.php``, then eproc's own code screen).

Not supported yet: portals whose certificate login goes only through the Certisign authenticator
(``autenticador.certisign.com.br``).
"""

import re
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from curl_cffi import requests

from jurisync import portals
from jurisync.connectors.eproc.auth import PANEL_MARKER, password_change, password_expired, portal_totp_account
from jurisync.connectors.eproc.certificate import (
    BROWSER_ENTRY,
    _browser_login_page,
    _choose_profile,
    _classic_certificate_url,
    _landing,
    require_login_url,
)
from jurisync.core import a3, keycloak, mtls
from jurisync.core.http import REDIRECTS, UnsafeUrlError, follow_redirects, require_url
from jurisync.core.session_pool import LoginFailed, LoginRejected, require_up

MTLS_HOST = re.compile(r"document\.location\.host\s*=\s*'([a-z0-9.-]+)'", re.I)


class NoKeycloakCertificate(RuntimeError):
    """The login page has neither a Keycloak X.509 button nor a classic certificate button: nothing was sent."""


def _parent_domain(host):
    return host.split(".", 1)[1] if "." in host else host


def _cookies_for(session, host):
    """The session cookies a browser would send to ``host``."""
    result = {}
    for cookie in session.cookies.jar:
        domain = (cookie.domain or "").lstrip(".")
        if host == domain or host.endswith("." + domain):
            result[cookie.name] = cookie.value
    return result


def _store_cookies(session, response, host):
    for name, value in response.cookies().items():
        session.cookies.set(name, value, domain=host, path="/")


def eproc_message(url, text):
    """The reason eproc gives for refusing a login (``msg`` query or the page's error box)."""
    query = urlsplit(url).query
    if query:
        for encoding in ("utf-8", "iso-8859-1"):
            try:
                values = parse_qs(query, encoding=encoding, errors="strict").get("msg")
            except UnicodeDecodeError:
                continue
            if values:
                return keycloak.mask(values[0])
    soup = BeautifulSoup(text, "html.parser")
    # Keycloak's own error slots only: eproc login pages also carry maintenance notices in generic alert boxes.
    box = soup.find(id=re.compile(rf"^(input-error.*|{keycloak.ERROR_MESSAGE})$")) or soup.find(
        class_=re.compile(rf"(alert-error|{keycloak.FEEDBACK_TEXT})")
    )
    return keycloak.mask(" ".join(box.stripped_strings))[:200] if box else ""


def _keycloak_x509(session, page, mtls_host, signer):
    page_url: str = page.url
    auth = urlsplit(page_url)
    if _parent_domain(mtls_host) != _parent_domain(auth.hostname) or not mtls_host.endswith(".jus.br"):
        raise RuntimeError(f"Unexpected certificate host {mtls_host!r} for {auth.hostname}")
    url = urlunsplit(auth._replace(netloc=mtls_host))
    response = mtls.fetch(url, signer=signer, cookies=_cookies_for(session, auth.hostname))
    if not response.certificate_sent:
        raise RuntimeError(f"{mtls_host} did not ask for the certificate")
    _store_cookies(session, response, auth.hostname)
    form = keycloak.find_form(response.text, keycloak.X509_FORM)
    if response.status in {301, 302, 303} and response.location:
        return session.get(response.location, impersonate="chrome", timeout=60)
    if form is None or not form.get("action"):
        if password_change(response.url, response.text):  # Keycloak asks for a new password right after the token
            raise password_expired()
        reason = eproc_message(response.url, response.text)
        if not reason and keycloak.find_form(response.text, keycloak.LOGIN_FORM) is not None:
            reason = "the certificate was read, but no user of this portal is linked to it (register the CPF first)"
            raise LoginRejected(f"Keycloak did not accept the certificate: {reason}", reason="not_registered")
        raise RuntimeError("Keycloak did not accept the certificate" + (f": {reason}" if reason else ""))
    action = keycloak.resolve_form_action(form, url, unescape=True)
    if urlsplit(action).hostname != auth.hostname:
        raise RuntimeError("Keycloak certificate confirmation points to another host")
    return session.post(action, data={"login": "Entrar"}, impersonate="chrome", timeout=60)


def _submit_otp(session, response, portal, *, sso_host):
    """Answer Keycloak's OTP form with the portal TOTP; one retry with the next code, as the browser login does.

    The code goes to the form's own action, only on the SSO host the login started on (``sso_host``, where the
    certificate was confirmed); an action present but empty is the page's own URL, as the browser posts it. A form
    without the ``action`` attribute is an error (nothing is sent). The redirects after it are followed by hand: a
    307/308 keeps the POST and its body (as the browser and the former automatic redirects did) only on ``sso_host``
    and is refused elsewhere before anything is resent; a 301/302/303 becomes a GET, each hop checked as in the A1
    login (portal, its court's SSO).
    """
    config = portals.eproc(portal)
    form = keycloak.any_otp_form(response)
    if form is not None and form.get("action") is None:
        raise RuntimeError(f"{config.key} Keycloak code form has no action: no code was sent")

    def post_code(url, data):
        response = session.post(url, data=data, impersonate="chrome", allow_redirects=False, timeout=60)
        for _ in range(14):
            location = response.headers.get("Location")
            if response.status_code not in REDIRECTS or not location:
                break
            hop = urljoin(response.url, location)
            if response.status_code in (307, 308):
                require_url(hop, hosts={sso_host}, label="eproc Keycloak code redirect")
                response = session.post(hop, data=data, impersonate="chrome", allow_redirects=False, timeout=60)
            else:
                return follow_redirects(
                    session, response, check=lambda hop: require_login_url(config, hop), impersonate="chrome", hops=14
                )
        return response

    return keycloak.answer_otp(
        response,
        lambda: portal_totp_account(portal),
        post_code,
        check=lambda url: require_url(url, hosts={sso_host}, label="eproc Keycloak code form"),
        label="eproc",
        button="Entrar",
        unescape=True,  # the theme escapes the action twice (``&amp;amp;``)
        empty_action="blank",
    )


def _logged_in(response, config):
    return urlsplit(response.url).hostname == config.host and (
        PANEL_MARKER in response.url or PANEL_MARKER in response.text
    )


def _classic_login(portal, signer):
    """The classic form's "Certificado Digital" button: no user or password, the token and the portal's code."""
    from jurisync.connectors.eproc import http_login

    return http_login.login(None, None, portal_totp_account(portal), portal=portal, signer=signer, certificate=True)


def _classic_certificate_here(page, config):
    """Whether the page's classic "Certificado Digital" button posts to the portal's own host (not TJTO's separate
    mutual-TLS host, nor an address the login checks refuse)."""
    try:
        target = _classic_certificate_url(page, config)
    except UnsafeUrlError:
        return False
    return bool(target) and urlsplit(target).hostname == config.host


def login(portal, *, signer=None, classic=True):
    """Return ``(session, panel_html, panel_url)`` for an eproc portal via the A3 token + its TOTP.

    ``classic``: a classic login form is answered with its "Certificado Digital" button, without user or password
    (the customer has none); False when the caller logs in with a password and only wants the Keycloak route."""
    config = portals.eproc(portal)
    session = requests.Session()
    try:
        page = session.get(config.login_url, impersonate="chrome", timeout=60)
        if page.status_code >= 500:
            raise LoginFailed(
                f"{config.tribunal} eproc is unavailable (HTTP {page.status_code})", reason="portal_unavailable"
            )
        host = MTLS_HOST.search(page.text)
        if not host and config.key in BROWSER_ENTRY:
            # A bot challenge instead of the login page (TRF6): the browser only opens the entry and hands its cookies.
            page = _browser_login_page(session, config)
            host = MTLS_HOST.search(page.text)
        if not host:
            if classic and _classic_certificate_here(page, config):
                session.close()
                return _classic_login(portal, signer)
            raise NoKeycloakCertificate(f"{config.key} login page offers no certificate login")

        with a3.held_token(signer) as token:
            response = _keycloak_x509(session, page, host.group(1), token)
        response = _choose_profile(
            session, config, _submit_otp(session, response, portal, sso_host=urlsplit(page.url).hostname)
        )
        if password_change(response.url, response.text):
            raise password_expired(config.key)
        if not _logged_in(response, config):
            require_up(response, f"{config.tribunal} eproc")
            reason = eproc_message(response.url, response.text) or _landing(response)
            raise RuntimeError(f"{config.key} certificate login did not reach the panel: {reason}")
        if not any(cookie.name == "PHPSESSID" for cookie in session.cookies.jar):
            raise RuntimeError("Authenticated panel loaded without a PHPSESSID cookie")
        return session, response.text, response.url
    except Exception:
        session.close()
        raise
