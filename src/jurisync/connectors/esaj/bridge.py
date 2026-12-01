"""Browser bridge for the one e-SAJ step that needs JavaScript: the TJMS 1G reCAPTCHA v3 search.

The public consultation form of ``/cpopg5`` carries an invisible reCAPTCHA v3. Its token is minted by the portal's own
JavaScript inside a browser; no HTTP client can produce one. The bridge reuses a real Chrome over CDP: it opens the
consultation page, waits for the token the page puts in the DOM and replays the search as a ``fetch`` from that page,
with the session the connector already has.

Nothing is solved and nothing is hidden: the browser is a normal Chrome, without headless or automation flags. When no
browser is available the caller keeps reporting ``captcha_required``.

The session cookies of one lawyer are put in that browser, so each mode keeps them apart from the next call:
``launch`` always opens a Chrome of its own on a temporary profile and a debugging port Chrome picks, and removes the
profile afterwards; ``attach`` uses a private context in the Chrome the operator runs, disposed on disconnect;
``auto`` attaches when one is reachable and launches otherwise. A read without login (``isolated``) always launches:
the operator's Chrome may be logged in on the court, and a public read must not see that login.

Every page the bridge returns is checked where it ended up (the portal's exact origin and a page of its public
consultation), not only where it was sent.
"""

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import websocket

from jurisync import portals
from jurisync.connectors.esaj.base import consultation
from jurisync.core import browser_worker, credentials

TOKEN_INPUT = "#id_recaptcha_response_token"
UUID_INPUT = "#uuidCaptcha"
DEFAULT_ENDPOINT = "http://127.0.0.1:9222"
DEFAULT_PROFILE = "~/.cache/jurisync/esaj-chrome"
DEFAULT_TIMEOUT = 60
DEFAULT_MAX_BYTES = 2 * 1024 * 1024
MODES = ("off", "attach", "launch", "auto")
# The pages of the public consultation the bridge may return, under the first-instance application only.
_ALLOWED_PAGES = ("open.do", "search.do", "show.do")
_SNAPSHOT = "({url: location.href, html: document.documentElement.outerHTML})"
_LAUNCH_LOCK = threading.Lock()  # one Chrome start at a time, so two calls never race for a profile or a port


class BrowserBridgeError(RuntimeError):
    """The bridge could not produce a page: no browser, no token, or an unexpected answer."""


def _env(name, default=""):
    return str(credentials.env(name) or default).strip()


def recorded_port(profile):
    """The debugging port Chrome wrote in its profile, or None while the file is missing, empty or half-written."""
    try:
        lines = (Path(profile) / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return None
    port = lines[0].strip() if lines else ""
    return port if port.isdigit() and 0 < int(port) < 65536 else None


def _json(url, method="GET", timeout=5):
    request = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class CdpTarget:
    """One Chrome tab, driven by the minimum of the DevTools protocol this connector needs."""

    def __init__(self, websocket_url, timeout=30):
        try:
            self._socket = websocket.create_connection(websocket_url, timeout=timeout, suppress_origin=True)
        except websocket.WebSocketException as error:
            raise BrowserBridgeError(f"CDP connection failed: {error}") from None
        self._id = 0

    def call(self, method, params=None):
        self._id += 1
        message_id = self._id
        try:
            self._socket.send(json.dumps({"id": message_id, "method": method, "params": params or {}}))
            while True:
                message = json.loads(self._socket.recv())
                if message.get("id") == message_id:
                    if "error" in message:
                        raise BrowserBridgeError(
                            f"CDP {method} failed: {message['error'].get('message', 'unknown error')}"
                        )
                    return message.get("result", {})
        except websocket.WebSocketException as error:
            raise BrowserBridgeError(f"CDP transport failed: {error}") from None

    def evaluate(self, expression):
        result = self.call("Runtime.evaluate", {"expression": expression, "awaitPromise": True, "returnByValue": True})
        if result.get("exceptionDetails"):
            raise BrowserBridgeError("The consultation page rejected the search script")
        return result.get("result", {}).get("value")

    def set_cookies(self, cookies, host):
        """Inject the session cookies; returns the names Chrome accepted, for ``delete_cookies``."""
        injected = []
        for cookie in cookies:
            params = {"name": cookie["name"], "value": cookie["value"], "domain": host, "path": "/"}
            for key in ("secure", "httpOnly"):
                if cookie.get(key):
                    params[key] = True
            try:
                self.call("Network.setCookie", params)
            except BrowserBridgeError:
                # A cookie Chrome refuses is not fatal: the session may still be complete without it.
                continue
            injected.append(cookie["name"])
        return injected

    def delete_cookies(self, names, host):
        """Take the injected session back out of a browser that outlives this call. Best effort."""
        for name in names:
            try:
                self.call("Network.deleteCookies", {"name": name, "domain": host, "path": "/"})
            except BrowserBridgeError:
                continue

    def close(self):
        self._socket.close()


class BrowserBridge:
    """Reaches the consultation page through a Chrome the operator already runs (``attach``) or one it opens.

    Use it as a context manager: leaving the block stops the Chrome it launched and removes its temporary profile.
    """

    def __init__(self, mode=None, endpoint=None, profile=None, timeout=None, max_bytes=None, isolated=False):
        self.mode = (mode or _env("ESAJ_BRIDGE_MODE", "off")).lower()
        if self.mode not in MODES:
            raise BrowserBridgeError(f"ESAJ_BRIDGE_MODE must be one of {', '.join(MODES)}")
        # A read without login never attaches: the operator's Chrome may carry a login on the court.
        if isolated and self.mode in ("attach", "auto"):
            self.mode = "launch"
        # Hosted, every call launches a Chrome of its own: an operator's browser would hold several offices' cookies,
        # and its endpoint and profile are machine settings no office may point elsewhere.
        hosted = bool(credentials.tenant())
        if hosted and self.mode == "attach":
            raise BrowserBridgeError("attach shares one browser between offices; the hosted server only launches")
        if hosted and self.mode == "auto":
            self.mode = "launch"
        if hosted:
            endpoint, profile = DEFAULT_ENDPOINT, DEFAULT_PROFILE
        self.endpoint = (endpoint or _env("ESAJ_BRIDGE_CDP", DEFAULT_ENDPOINT)).rstrip("/")
        self.profile = Path(os.path.expanduser(profile or _env("ESAJ_BRIDGE_PROFILE", DEFAULT_PROFILE))).absolute()
        self.timeout = float(timeout or _env("ESAJ_BRIDGE_TIMEOUT", DEFAULT_TIMEOUT))
        self.max_bytes = int(max_bytes or _env("ESAJ_BRIDGE_MAX_BYTES", DEFAULT_MAX_BYTES))
        self.headless = hosted or _env("ESAJ_BRIDGE_HEADLESS", "true").lower() not in ("0", "false", "no", "off")
        self._process = None
        self._temporary_profile = None
        self._endpoint = None
        self._attached = False
        self._worker_task = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop()
        return False

    # --- browser lifecycle ---------------------------------------------------------------------------------------

    @property
    def enabled(self):
        return self.mode != "off"

    def _version(self, endpoint):
        return _json(f"{endpoint}/json/version")

    def _reachable(self, endpoint):
        try:
            self._version(endpoint)
        except (OSError, ValueError):
            return False
        return True

    def endpoint_of_running_browser(self):
        """The endpoint of a Chrome the operator runs: the configured one, or the one its profile recorded."""
        if self._reachable(self.endpoint):
            return self.endpoint
        port = recorded_port(self.profile)
        return f"http://127.0.0.1:{port}" if port and self._reachable(f"http://127.0.0.1:{port}") else None

    def chrome_command(self, profile):
        """The command of the Chrome the bridge opens: headless by default, because it mints the token too."""
        chrome = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chrome")
        if not chrome:
            raise BrowserBridgeError("Chrome is not installed on this machine")
        # No --remote-allow-origins: the websocket is opened with suppress_origin=True, so Chrome sees no Origin.
        command = [chrome, "--no-first-run", "--no-default-browser-check"]
        if self.headless:
            command += ["--headless=new", "--disable-gpu"]
        elif not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            raise BrowserBridgeError("A visible Chrome needs a display; start it yourself and use attach")
        # Port 0: Chrome picks a free port and records it in this profile, which no other Chrome shares.
        command += ["--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank"]
        return command

    def start(self):
        """The CDP endpoint: an operator's Chrome in ``attach``/``auto``, a fresh one of our own otherwise.

        ``launch`` never attaches: whatever listens on the configured endpoint is not ours to hand a session to.
        """
        if self._endpoint:
            return self._endpoint
        if self.mode in ("attach", "auto"):
            running = self.endpoint_of_running_browser()
            if running:
                self._endpoint, self._attached = running, True
                return running
            if self.mode == "attach":
                raise BrowserBridgeError("No Chrome with remote debugging is reachable")
        self._endpoint = self._launch()
        return self._endpoint

    def _launch(self):
        with _LAUNCH_LOCK:
            try:
                self._temporary_profile = tempfile.mkdtemp(prefix="jurisync-esaj-chrome-")
                self._process = subprocess.Popen(
                    self.chrome_command(self._temporary_profile), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
                deadline = time.monotonic() + min(self.timeout, 30)
                while time.monotonic() < deadline:
                    if self._process.poll() is not None:
                        raise BrowserBridgeError("Chrome exited before opening its debugging port")
                    # The port is recorded a moment before Chrome answers on it.
                    port = recorded_port(self._temporary_profile)
                    if port and self._reachable(f"http://127.0.0.1:{port}"):
                        return f"http://127.0.0.1:{port}"
                    time.sleep(0.2)
                raise BrowserBridgeError("Chrome did not open its debugging port")
            except BaseException:
                self.stop()
                raise

    def stop(self):
        if self._process is not None:
            self._process.terminate()
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
            self._process = None
        if self._temporary_profile is not None:
            shutil.rmtree(self._temporary_profile, ignore_errors=True)
            self._temporary_profile = None
        self._endpoint = None
        self._attached = False

    # --- targets -------------------------------------------------------------------------------------------------

    @contextlib.contextmanager
    def _target(self, endpoint, url):
        if self._attached and self._worker_task:
            # The browser belongs to the operator. Chrome disposes the private context even if the worker is killed.
            version = self._version(endpoint)
            browser_url = version["webSocketDebuggerUrl"]
            control = CdpTarget(browser_url, timeout=self.timeout)
            try:
                context = control.call("Target.createBrowserContext", {"disposeOnDetach": True})["browserContextId"]
                target = control.call("Target.createTarget", {"url": url, "browserContextId": context})["targetId"]
                yield f"{browser_url.rsplit('/', 2)[0]}/page/{target}"
            finally:
                control.close()
            return
        target = _json(f"{endpoint}/json/new?{urllib.parse.quote(url)}", "PUT")
        try:
            yield target["webSocketDebuggerUrl"]
        finally:
            self._close(endpoint, target)

    @contextlib.contextmanager
    def _tab(self, config, cookies, prefix=None):
        """A tab of our own on the court host (the user's tabs are never navigated), with the session cookies in it.

        Leaving it closes the tab; in a browser that outlives the call, the session cookies are deleted first.
        """
        endpoint = self.start()
        host, prefix = config.host, prefix or consultation(config.key)
        with self._target(endpoint, f"https://{host}/{prefix}/open.do") as websocket_url:
            tab = CdpTarget(websocket_url, timeout=self.timeout)
            injected = []
            try:
                tab.call("Page.enable")
                tab.call("Runtime.enable")
                if cookies:
                    injected = tab.set_cookies(cookies, host)
                yield tab
            finally:
                try:
                    if self._attached and not self._worker_task and injected:
                        tab.delete_cookies(injected, host)
                finally:
                    tab.close()

    # --- search --------------------------------------------------------------------------------------------------

    def _run_task(self, operation, portal, value, cookies):
        self._worker_task = True
        with self:
            return operation(portal, value, cookies)

    def _run(self, operation, portal, value, cookies, failure):
        if not browser_worker.enabled() or self._endpoint:
            return operation(portal, value, cookies)
        return browser_worker.run(
            self._run_task,
            operation,
            portal,
            value,
            list(cookies),
            timeout=45 + 2 * self.timeout,
            failure=BrowserBridgeError(failure),
        )

    def search(self, portal, params, cookies=()):
        """Run the consultation search inside the browser and return ``{status, url, html}``."""
        if not self.enabled:
            raise BrowserBridgeError("Browser bridge is off")
        return self._run(self._search, portal, params, cookies, "The reCAPTCHA token did not appear in the page")

    def _search(self, portal, params, cookies):
        config = portals.esaj(portal)
        prefix = consultation(config.key)
        with self._tab(config, cookies, prefix) as tab:
            tab.call("Page.navigate", {"url": f"https://{config.host}/{prefix}/open.do"})
            self._wait_until(
                tab,
                f"document.querySelector('{TOKEN_INPUT}')?.value?.length || 0",
                bool,
                0.5,
                "The reCAPTCHA token did not appear in the page",
            )
            result = tab.evaluate(self._script(prefix, params))
            if not isinstance(result, dict) or result.get("status") != 200:
                raise BrowserBridgeError("The consultation page did not answer the search")
            self._check_address(config, result.get("url"), "The consultation answered from an unexpected address")
            html = result.get("html") or ""
            if len(html.encode("utf-8")) > self.max_bytes:
                raise BrowserBridgeError("The consultation page is larger than the bridge limit")
            return {"status": 200, "url": result["url"], "html": html}

    def fetch(self, portal, url, cookies=()):
        """A portal page loaded in the browser, for pages the portal serves only to a browser (behind its CAPTCHA)."""
        return self._run(self._fetch, portal, url, cookies, "The page did not finish loading")

    def _fetch(self, portal, url, cookies):
        config = portals.esaj(portal)
        self._check_address(config, url, "Browser bridge received a URL outside the portal's consultation")
        with self._tab(config, cookies) as tab:
            tab.call("Page.navigate", {"url": url})
            self._wait_until(
                tab, "document.readyState", lambda state: state == "complete", 0.3, "The page did not finish loading"
            )
            # Where the navigation ended (after any redirect) and its HTML, read in one evaluation: a page off the
            # portal's consultation is never read, and no later navigation can slip between the address and the HTML.
            page = tab.evaluate(_SNAPSHOT)
            if not isinstance(page, dict):
                raise BrowserBridgeError("The page could not be read")
            final = page.get("url") or ""
            self._check_address(config, final, "The page was redirected outside the portal's consultation")
            html = page.get("html") or ""
            if len(html.encode("utf-8")) > self.max_bytes:
                raise BrowserBridgeError("The page is larger than the bridge limit")
            return {"status": 200, "url": final, "html": html}

    @staticmethod
    def _check_address(config, url, failure):
        """``url`` must be on the portal's exact origin (https, its host, the default port) and one of the pages of
        its public consultation (``open.do``, ``search.do``, ``show.do`` of the first-instance application)."""
        parts = urllib.parse.urlsplit(url or "")
        try:
            port = parts.port
        except ValueError:
            raise BrowserBridgeError(failure) from None
        origin = parts.scheme == "https" and parts.hostname == config.host and port in (None, 443)
        if not origin or parts.username is not None or parts.password is not None:
            raise BrowserBridgeError(failure)
        prefix = consultation(config.key)
        if parts.path not in {f"/{prefix}/{page}" for page in _ALLOWED_PAGES}:
            raise BrowserBridgeError(failure)

    @staticmethod
    def _close(endpoint, target):
        try:
            _json(f"{endpoint}/json/close/{target['id']}")
        except (OSError, ValueError, KeyError):
            pass

    def _wait_until(self, tab, expression, done, pause, failure):
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            if done(tab.evaluate(expression)):
                return
            time.sleep(pause)
        raise BrowserBridgeError(failure)

    @staticmethod
    def _script(prefix, params):
        """The search, replayed from the page: same form fields, plus the token the page itself minted."""
        fields = json.dumps({key: str(value) for key, value in params.items()})
        return f"""(async () => {{
          const token = document.querySelector('{TOKEN_INPUT}')?.value || '';
          const uuid = document.querySelector('{UUID_INPUT}')?.value || '';
          const query = new URLSearchParams({{...{fields}, recaptcha_response_token: token, uuidCaptcha: uuid}});
          const response = await fetch('/{prefix}/search.do?' + query.toString(), {{credentials: 'include'}});
          const html = await response.text();
          return {{status: response.status, url: response.url, html}};
        }})()"""


def bridge_status():
    """What the session tool reports about the bridge, without touching a browser."""
    try:
        bridge = BrowserBridge()
    except BrowserBridgeError as error:
        return {"mode": "invalid", "available": False, "reason": str(error)}
    if not bridge.enabled:
        return {"mode": "off", "available": False, "reason": "captcha_required"}
    # launch never attaches, so only attach/auto look for a running browser; launch/auto need Chrome installed.
    endpoint = bridge.endpoint_of_running_browser() if bridge.mode in ("attach", "auto") else None
    installed = bridge.mode != "attach" and any(shutil.which(name) for name in ("google-chrome", "chromium", "chrome"))
    return {
        "mode": bridge.mode,
        "available": bool(endpoint or installed),
        "endpoint": endpoint or "",
        "reason": "" if endpoint or installed else "no_browser",
    }


def bridge_cookies(session, portal):
    """The portal cookies of the connector session, handed to the browser so it searches with the same login."""
    host = portals.esaj(portal).host
    cookies = []
    for cookie in session.cookies.jar:
        domain = (cookie.domain or "").lstrip(".")
        if domain and not (host == domain or host.endswith(f".{domain}")):
            continue
        cookies.append(
            {
                "name": cookie.name,
                "value": cookie.value,
                "secure": bool(cookie.secure),
                "httpOnly": bool(cookie.has_nonstandard_attr("HttpOnly")),
            }
        )
    return cookies
