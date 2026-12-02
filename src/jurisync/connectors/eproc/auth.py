"""eproc browser login and PHP session extraction."""

import html as html_lib
import logging
import time
import urllib.parse
from http.cookiejar import Cookie
from typing import cast

from bs4 import BeautifulSoup
from curl_cffi import requests

from jurisync import portals
from jurisync.core import browser_worker, keycloak
from jurisync.core.session_pool import LoginFailed, LoginRejected
from jurisync.core.totp import answer_code, configured_account, fresh_code, next_code

log = logging.getLogger(__name__)

PANEL_MARKER = "acao=painel_adv_listar"
PANEL_MARKERS = (PANEL_MARKER, "acao=painel_advogado_listar")  # TNU names its panel the second way


def is_panel(value):
    return any(marker in (value or "") for marker in PANEL_MARKERS)


def _selenium_errors():
    """Selenium's exception classes, imported only once a browser login runs (the import is slow)."""
    from selenium.common import exceptions

    return exceptions


CAPTCHA_INPUT = "#txtInfraCaptcha"
# Rounds of clicking "Enviar" on the CAPTCHA page before the login gives up: a challenge the click does not solve
# would otherwise keep a Chrome, a login slot and the office's session lock forever.
MAX_CAPTCHA_ROUNDS = 3
PANEL_READY = 'a[aria-describedby="processoscomprazoemaberto"]'
# TJMG's panel builds the deadline table in JS without that aria attribute; its panel form is always present.
PANEL_READY_ALT = ("#frmPainelAdvogado",)
LOGIN_FIELDS = {
    "username": ("#username", "#txtUsuario"),
    "password": ("#password", "#pwdSenha"),
    "submit": (f"#{keycloak.LOGIN_BUTTON}", "#sbmEntrar"),
    "otp": ("#otp", "#txtAcessoCodigo"),
    "otp_submit": (f"#{keycloak.LOGIN_BUTTON}", "#btnValidar"),
}


def portal_totp_account(portal):
    """Select this portal's TOTP account from its own authenticator export."""
    return configured_account(portals.eproc(portal))


def dismiss_alert(driver):
    """Accept a blocking JS alert and return its text (some portals confirm new devices this way)."""
    try:
        alert = driver.switch_to.alert
    except Exception:  # noqa: BLE001 - no alert open (or the driver went away)
        return ""
    try:
        text = alert.text
    except Exception:  # noqa: BLE001 - the alert closed itself
        text = ""
    try:
        alert.accept()
    except _selenium_errors().NoAlertPresentException:
        pass  # The alert can close between reading it and accepting it.
    except Exception as error:  # noqa: BLE001 - keep the alert text if the browser fails to accept it
        log.debug("Eproc alert could not be accepted (%s)", type(error).__name__)
    return text


def has(driver, selector, timeout=0.5):
    try:
        return driver.wait_for_element(selector, timeout=timeout) is not None
    except _selenium_errors().UnexpectedAlertPresentException:
        dismiss_alert(driver)
        try:
            return driver.wait_for_element(selector, timeout=timeout) is not None
        except Exception:  # noqa: BLE001 - a probe: any driver failure means not there
            return False
    except Exception:  # noqa: BLE001 - a probe: any driver failure means not there
        return False


def page_hint(driver, limit=160):
    """A short single-line excerpt of what the browser shows, for failure messages (never page source)."""
    for selector in ("#input-error", ".alert-error", f"#{keycloak.ERROR_MESSAGE}", ".alert", "body"):
        try:
            if has(driver, selector, 0.5):
                text = " ".join((driver.get_text(selector) or "").split())
                if text:
                    return keycloak.mask(text)[:limit]
        except Exception as error:  # noqa: BLE001 - continue probing other selectors if the browser fails
            log.debug("Eproc login page hint could not be read (%s)", type(error).__name__)
            continue
    return ""


def wait_for_step(driver, timeout=25):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            url = driver.get_current_url() or ""
        except _selenium_errors().UnexpectedAlertPresentException:
            text = dismiss_alert(driver)
            if "confirma" in text.lower():
                raise RuntimeError(
                    "eproc asks for a confirmation code (image CAPTCHA or new-device/email check); "
                    "it cannot be filled automatically"
                ) from None
            continue
        if any(has(driver, selector) for selector in LOGIN_FIELDS["otp"]):
            return "otp"
        if has(driver, CAPTCHA_INPUT):
            # An image/audio CAPTCHA (old-style Eproc such as TJTO) needs a person; clicking Enviar only raises a JS alert.
            raise LoginFailed(
                "eproc asks for an image CAPTCHA (code typed from a picture); it cannot be solved automatically",
                reason="captcha",
            )
        if has(driver, "button:contains('Enviar')"):
            return "captcha"
        if is_panel(url) and any(has(driver, selector) for selector in (PANEL_READY, *PANEL_READY_ALT)):
            return "panel"
        if "/controlador.php" in url and not is_panel(url) and panel_link(driver.page_source, url):
            return "home"  # logged in, but landed on another page (e.g. TNU's contact-data notice)
        if has(driver, "#username") and any(
            has(driver, selector) for selector in ("#input-error", ".alert-error", f"#{keycloak.ERROR_MESSAGE}")
        ):
            return "login"
        if "externo_controlador.php" in url and "msg=" in url and has(driver, "#txtUsuario"):
            return "login"  # local eproc login (TRF6) redirects back to its form with an error message
        time.sleep(0.25)
    hint = page_hint(driver)
    raise RuntimeError("Timed out waiting for the next eproc login step" + (f" (page: {hint})" if hint else ""))


def panel_link(html, page_url):
    """The lawyer panel link of a logged-in eproc page, wherever the login landed."""
    soup = BeautifulSoup(html, "html.parser")
    for name in ("painel_adv_listar", "painel_advogado_listar"):
        link = soup.select_one(f'a[href*="acao={name}"]')
        if link:
            return urllib.parse.urljoin(page_url, html_lib.unescape(cast(str, link["href"])))
    return None


def open_panel(driver):
    """Leave a post-login landing page for the lawyer panel (plain navigation, nothing is saved or submitted)."""
    link = panel_link(driver.page_source, driver.get_current_url())
    if link is None:
        raise RuntimeError("eproc login landed outside the panel and the page has no panel link")
    driver.get(link)
    return wait_for_step(driver)


def submit_captcha(driver):
    time.sleep(8)
    for attempt in range(5):
        try:
            driver.click("button:contains('Enviar')")
            return
        except _selenium_errors().UnexpectedAlertPresentException:
            dismiss_alert(driver)
            time.sleep(1.5)
        except Exception:  # noqa: BLE001 - retried; the last attempt raises
            if attempt == 4:
                raise RuntimeError("Could not submit the eproc CAPTCHA") from None


def pass_captcha(driver, step, timeout=25):
    """The step after the CAPTCHA page, when ``step`` is it: "Enviar" is clicked at most ``MAX_CAPTCHA_ROUNDS`` times."""
    for _round in range(MAX_CAPTCHA_ROUNDS):
        if step != "captcha":
            return step
        submit_captcha(driver)
        step = wait_for_step(driver, timeout=timeout)
    if step != "captcha":
        return step
    raise LoginFailed(
        f"eproc still shows its CAPTCHA after {MAX_CAPTCHA_ROUNDS} submissions; it cannot be solved automatically",
        reason="captcha",
    )


def session_from_cookies(cookies):
    """Copy the complete browser cookie jar into an in-memory HTTP session."""
    session = requests.Session()
    for cookie in cookies:
        name, value = cookie.get("name"), cookie.get("value")
        if not name:
            continue
        domain = cookie.get("domain") or ""
        path = cookie.get("path") or "/"
        expiry = cookie.get("expiry", cookie.get("expires"))
        rest = cookie.get("rest") or {key: cookie[key] for key in ("httpOnly", "sameSite") if key in cookie}
        session.cookies.jar.set_cookie(
            Cookie(
                version=0,
                name=name,
                value=value or "",
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=bool(domain),
                domain_initial_dot=domain.startswith("."),
                path=path,
                path_specified=True,
                secure=bool(cookie.get("secure")),
                expires=expiry,
                discard=expiry is None,
                comment=None,
                comment_url=None,
                rest=rest,
                rfc2109=False,
            )
        )
    return session


def _first_element(driver, selectors, timeout=10):
    # Poll alternatives together instead of spending the full timeout on absent SSO fields.
    deadline = time.monotonic() + timeout
    while selectors and time.monotonic() < deadline:
        for selector in selectors:
            if has(driver, selector, timeout=0.1):
                return driver.wait_for_element(selector, timeout=timeout)
    return None


def _fill_field(driver, selectors, value, *, timeout=10, attempts=4):
    """Type into the first matching field, finding it again if the page re-renders under us.

    Keycloak (and TJRS in particular) can replace the form between locating a field and typing in it,
    which raises StaleElementReferenceException. Returns the field, or None when none was found.
    """
    for attempt in range(attempts):
        try:
            field = _first_element(driver, selectors, timeout=timeout)
            if field is None:
                return None
            field.clear()
            field.send_keys(value)
            return field
        except _selenium_errors().StaleElementReferenceException:
            if attempt == attempts - 1:
                raise
            time.sleep(0.5)
    return None


def _submit_otp(driver, code):
    otp_field = _fill_field(driver, LOGIN_FIELDS["otp"], code, timeout=10)
    if otp_field is None:
        raise RuntimeError("Could not find the portal OTP field")
    otp_submit = next((selector for selector in LOGIN_FIELDS["otp_submit"] if has(driver, selector, 2)), None)
    if otp_submit:
        driver.click(otp_submit)
    else:
        try:
            otp_field.send_keys("\n")
        except _selenium_errors().StaleElementReferenceException:
            pass  # the page already moved on after the code was typed
    time.sleep(1)
    step = pass_captcha(driver, wait_for_step(driver, timeout=30), timeout=30)
    if step == "home":
        step = open_panel(driver)
    return step


_POST_LOGIN_JS = """
const [user, pass, url, done] = arguments;
const body = new URLSearchParams({txtUsuario: user, pwdSenha: pass, hdnAcao: 'login', hdnDebug: ''});
fetch(url, {method: 'POST', body, redirect: 'manual', credentials: 'include',
            headers: {'Content-Type': 'application/x-www-form-urlencoded'}})
  .then(r => done(r.type + ':' + r.status)).catch(e => done('error:' + e));
"""


def _classic_cert_login(driver):
    """Classic eproc asks for the client certificate at priv/login_cert.php after the password.

    Headless Chrome cannot answer the certificate picker, so: the password is posted from inside the page (keeping
    the bot-protection cookies valid), login_cert.php is fetched with the A3 token over mTLS, and the browser resumes
    at the URL it redirects to (entrar_cert -> principal, the 2FA form). Returns the next login step.
    """
    from urllib.parse import parse_qsl, urlsplit

    cookies = {c["name"]: c["value"] for c in driver.get_cookies()}
    sent, target, status, cert_cookies = browser_worker.call_parent("certificate", cookies)
    if not sent:
        raise RuntimeError("eproc did not ask for the certificate at login_cert.php")
    if not target:
        raise RuntimeError(f"login_cert.php answered HTTP {status} without a redirect")
    query = dict(parse_qsl(urlsplit(target).query))
    if "erro" in query:
        raise RuntimeError(f"eproc refused the login at the certificate step (erro={query['erro']}; password or A3)")
    for name, value in cert_cookies.items():
        try:
            driver.add_cookie({"name": name, "value": value, "path": "/"})
        except Exception as error:  # noqa: BLE001 - continue the certificate login if a cookie cannot be added
            log.debug("Eproc certificate login cookie could not be added (%s)", type(error).__name__)
    driver.get(target)
    time.sleep(1)
    return wait_for_step(driver)


def _answer_otp(driver, step):
    """The step after the portal's code screen, when ``step`` is it: the current code, then the next window's."""
    return answer_code(
        step,
        None,
        lambda current: current if current == "otp" else None,
        lambda _step, _otp, code: _submit_otp(driver, code),
        label="eproc",
        first=lambda _account: browser_worker.call_parent("fresh_otp"),
        then=lambda _account: browser_worker.call_parent("next_otp"),
    )


def login(username, password, account, *, portal, certificate=False):
    if account["type"] != "totp":
        raise ValueError("Selected authenticator account is not TOTP")

    def caller(action, cookies=None):
        # Keep OTP window guards and the shared A3 token in the caller's credential scope.
        if action == "fresh_otp":
            return fresh_code(account)
        if action == "next_otp":
            return next_code(account)
        if action == "certificate" and certificate:
            from jurisync.core import a3, mtls

            url = portals.eproc(portal).url("priv/login_cert.php?acao_origem=")
            with a3.held_token() as token:
                cert = mtls.fetch(url, signer=token, cookies=cookies)
            return cert.certificate_sent, cert.location, cert.status, cert.cookies()
        raise ValueError("Unknown Eproc browser callback")

    cookies, page, url = browser_worker.run(
        _browser_login,
        username,
        password,
        portal,
        certificate,
        callback=caller,
        timeout=300,
        failure=TimeoutError("Timed out waiting for the next eproc login step"),
    )
    return session_from_cookies(cookies), page, url


def _browser_login(username, password, portal, certificate):
    from seleniumbase import Driver  # imported here: server start and certificate-only tenants never pay for it

    config = portals.eproc(portal)
    driver = Driver(uc=True, headless=True, locale="pt-BR")
    try:
        driver.get(config.login_url)
        classic = _first_element(driver, ("#txtUsuario", "#username"), timeout=20)
        if certificate and classic is not None and has(driver, "#txtUsuario", 0.5) and has(driver, "#pwdSenha", 0.5):
            # Classic eproc form (TRF6, TJMG), "Certificado Digital": password, then the A3 certificate, then the TOTP.
            # Without the certificate the form below is filled and "Entrar" sends the password alone.
            result = driver.execute_async_script(
                _POST_LOGIN_JS, username, password, config.url("externo_controlador.php?acao=login_cert")
            )
            if not str(result).startswith("opaqueredirect"):
                raise RuntimeError(f"Unexpected answer to the eproc password step: {result}")
            step = _answer_otp(driver, _classic_cert_login(driver))
            if step != "panel":
                raise RuntimeError(f"Unexpected eproc login step after the certificate: {step}")
        else:
            if _fill_field(driver, LOGIN_FIELDS["username"], username, timeout=20) is None:
                raise RuntimeError("Could not find the portal login fields")
            if _fill_field(driver, LOGIN_FIELDS["password"], password, timeout=20) is None:
                raise RuntimeError("Could not find the portal login fields")
            submit = next((selector for selector in LOGIN_FIELDS["submit"] if has(driver, selector, 1)), None)
            if not submit:
                raise RuntimeError("Could not find the portal login button")
            driver.click(submit)
            time.sleep(1)

            step = pass_captcha(driver, wait_for_step(driver))
            if step == "home":
                step = open_panel(driver)
            if step == "login":
                hint = page_hint(driver)
                raise LoginRejected("eproc rejected the username/password" + (f" (page: {hint})" if hint else ""))
            if step == "otp":
                step = _answer_otp(driver, step)
                if step == "login":
                    raise RuntimeError("eproc returned to login after OTP submission")

            if step != "panel":
                raise RuntimeError(f"Unexpected eproc login step: {step}")
        cookies = driver.get_cookies()
        if not any(cookie.get("name") == "PHPSESSID" for cookie in cookies):
            raise RuntimeError("Authenticated panel loaded without a PHPSESSID cookie")
        return cookies, driver.page_source, driver.get_current_url()
    finally:
        driver.quit()
