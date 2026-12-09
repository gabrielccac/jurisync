"""HTTP conversation with one PJe portal's draft pages: GETs, A4J postbacks and uploads.

The transport is bound to a ``Portal`` (any JSF PJe: TRF5, TRF1, a TJ...), so no route is fixed here. Every request
goes through the same checks:

- the URL must be https on the portal's host, under its root, on one of the draft pages (``require_url``);
- an answer that sends the session to the login page raises ``SessionExpired`` (``jsf.check_page``);
- every postback carries the ViewState of the *last* valid answer, never one read from an older page;
- a postback that may change the draft is refused while the transport is ``read_only`` (the verification), and on
  ``update.seam`` only once the opened draft is the one bound to the job (``bind``).

Reads (a GET, the opening of a tab) are repeated after a transient failure; a write is never repeated blindly.
"""

import logging
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup
from curl_cffi.const import CurlHttpVersion

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.parsing import draft_identity
from jurisync.connectors.pje.filing.retry import retrying
from jurisync.core.http import UnsafeUrlError, require_url
from jurisync.core.jsf import response_html
from jurisync.core.session_pool import SessionExpired
from jurisync.portals import Portal

log = logging.getLogger(__name__)

READ_TIMEOUT = 45
UPLOAD_TIMEOUT = 60
BROWSER = "firefox147"
STATE = "javax.faces.ViewState"


class ReadOnlyViolation(RuntimeError):
    """A postback that may change the draft was attempted during a read-only verification."""


class Inconclusive(RuntimeError):
    """PJe showed only part of a list (a paged or partial grid): an absence there proves nothing."""


class DraftMismatch(RuntimeError):
    """The draft page or URL is not the draft bound to the job."""


@dataclass(frozen=True)
class DraftRef:
    """A draft of this portal: its numeric ``idProcesso`` and the ``update.seam`` URL that opens it."""

    id: str
    url: str = field(repr=False)  # carries the portal's ca token: never in a repr or a log
    issued: bool = False  # the portal itself gave this link (Incluir's answer, a Não Protocolados row)


def has_draft_flow(portal: Portal) -> bool:
    """Whether the draft flow (JSF ``Processo/cadastrar.seam``) exists on this portal."""
    return portal.system == "pje" and portal.wired and not portal.kz and not portal.pje1x


class PjeTransport:
    def __init__(self, portal: Portal, session: Any, *, sleep: Callable[[float], None] = time.sleep) -> None:
        if not has_draft_flow(portal):
            raise ValueError("This portal has no JSF PJe draft flow")
        self.portal = portal
        self.session = session
        self.sleep = sleep
        self.register_url = portal.url("Processo/cadastrar.seam")
        self.update_url = portal.url("Processo/update.seam")
        self.pending_url = portal.url("Processo/ConsultaProcessoNaoProtocolado/listView.seam")
        self.upload_url = portal.url("seam/resource/upload")
        self._paths = {urlsplit(url).path for url in (self.register_url, self.update_url, self.pending_url)}
        # Writes on these paths change a draft: they need the bound draft open.
        self._draft_paths = {urlsplit(self.update_url).path, urlsplit(self.upload_url).path}
        self.state: str | None = None
        self.answer_state: str | None = None
        self.referer: str | None = None
        self.requests = 0
        self.retries = 0
        self.read_only = False
        self.bound: str | None = None  # the draft the job owns; writes on update.seam need it opened
        self.opened: str | None = None  # the draft whose page was opened last

    # -- URLs ----------------------------------------------------------------------------------------------------

    def check_url(self, url: str, *, upload: bool = False) -> str:
        """The URL, if it is one of this portal's draft pages (or its upload resource); otherwise ``DraftMismatch``."""
        try:
            require_url(url, hosts={self.portal.host}, path_prefix=self.portal.root, label="PJe draft")
        except UnsafeUrlError:
            raise DraftMismatch("PJe answered or linked outside the portal's draft pages") from None
        path = urlsplit(url).path
        if path not in self._paths and not (upload and path == urlsplit(self.upload_url).path):
            raise DraftMismatch("PJe answered or linked outside the portal's draft pages")
        return url

    def draft_ref(self, url: str, expected_id: str | None = None, *, issued: bool = False) -> DraftRef:
        """A validated draft URL: ``update.seam`` of this portal with exactly one numeric ``idProcesso``."""
        absolute = urljoin(self.update_url, url)
        self.check_url(absolute)
        parts = urlsplit(absolute)
        ids = parse_qs(parts.query).get("idProcesso", [])
        if parts.path != urlsplit(self.update_url).path or len(ids) != 1 or not ids[0].isdigit():
            raise DraftMismatch("PJe did not link a draft page with one numeric ID")
        if expected_id is not None and ids[0] != expected_id:
            raise DraftMismatch("The draft page is not the draft bound to this filing")
        return DraftRef(ids[0], absolute, issued)

    def bind(self, draft_id: str | None) -> None:
        self.bound = draft_id

    # -- requests ------------------------------------------------------------------------------------------------

    def _repeat(self, call: Callable[[], str]) -> str:
        def counted(attempt: int, error: BaseException) -> None:
            self.retries += 1
            log.info("PJe read retried (attempt %d, %s)", attempt, type(error).__name__)

        return cast(str, retrying(call, sleep=lambda seconds: self.sleep(seconds), on_retry=counted))

    def _page(self, response: Any, url: str) -> str:
        """The answer's HTML, if it landed on the expected page with a live session; tracks its ViewState.

        A4J answers a redirect (Incluir's, say) with a 200 that names the next page both in its ``Location`` header
        and in the body's ``Location`` meta (TRF5, live run 12/2026). That is the action's answer, not an HTTP
        redirect: its target is checked below like any meta redirect."""
        headers = getattr(response, "headers", {}) or {}
        ajax_redirect = response.status_code == 200 and str(headers.get("Ajax-Response", "")).lower() == "redirect"
        if ajax_redirect:
            target = str(headers.get("Location", ""))
            if jsf.LOGIN_LOCATION.search(target):
                raise SessionExpired("PJe sent the draft action to the login page")
            if "errorUnexpected.seam" in target:
                raise RuntimeError("PJe redirected the draft action to errorUnexpected.seam")
            if not jsf.same_endpoint(getattr(response, "url", url) or url, url):
                raise RuntimeError("PJe draft page returned an unexpected URL")
        else:
            jsf.check_page(response, url, "PJe draft page")
        html = response_html(response)
        soup = BeautifulSoup(html, "html.parser")
        if soup.find("meta", attrs={"name": "Ajax-Response", "content": "redirect"}) is not None:
            location = soup.find("meta", attrs={"name": "Location"})
            target = str(location.get("content", "")) if location is not None else ""
            if jsf.LOGIN_LOCATION.search(target):
                raise SessionExpired("PJe sent the draft action to the login page")
            if "errorUnexpected.seam" in target or "errorUnexpected.seam" in html:
                raise RuntimeError("PJe redirected the draft action to errorUnexpected.seam")
        self.answer_state = jsf.latest_state(html, None)  # this answer's own ViewState, None when it carried none
        self.state = self.answer_state or self.state
        return html

    def get(self, url: str) -> str:
        """Open a page (a read, repeated after a transient failure). The page's ViewState starts a new conversation."""
        self.check_url(url)
        self.opened = None  # a new page: the draft it shows is set by open_draft

        def once() -> str:
            self.requests += 1
            response = self.session.get(url, impersonate=BROWSER, allow_redirects=False, timeout=READ_TIMEOUT)
            self.state = None
            html = self._page(response, url)
            if self.state is None:
                raise RuntimeError("PJe page has no current JSF ViewState")
            self.referer = url
            return html

        return self._repeat(once)

    def open_draft(self, draft: DraftRef) -> str:
        """GET the draft page and take it as open only with evidence that it is that draft.

        TRF5 1G (captured 12/2026) answers ``update.seam?idProcesso=N`` built from the ID alone with a draft page that
        never names N, so the URL proves nothing. The evidence is a link the portal itself gave (Incluir's answer, the
        draft's Não Protocolados row with its ``ca`` token), or a page that names exactly this ``idProcesso``. A page
        that names another one is a mismatch; one opened by a built URL without any evidence is inconclusive, and in
        both cases nothing can be written.
        """
        self.draft_ref(draft.url, draft.id)
        html = self.get(draft.url)
        shown = draft_identity(html, urlsplit(self.update_url).path)
        if shown and shown != {draft.id}:
            raise DraftMismatch("The page PJe opened shows another draft")
        if not shown and not draft.issued:
            raise Inconclusive("PJe opened a draft page that does not prove which draft it is")
        self.opened = draft.id
        return html

    def _guard(self, url: str, read: bool, *, upload: bool = False) -> None:
        self.check_url(url, upload=upload)
        if read:
            return
        if self.read_only:
            raise ReadOnlyViolation("A write was attempted during a read-only verification")
        if urlsplit(url).path in self._draft_paths and (self.bound is None or self.opened != self.bound):
            raise DraftMismatch("The open draft is not the draft bound to this filing")

    def post(self, url: str, data: Iterable[tuple[str, str]] | Mapping[str, str], *, read: bool) -> str:
        """A form postback. ``read`` says it changes nothing in PJe (a search, a tab, a select refresh)."""
        self._guard(url, read)
        if self.state is None:
            raise RuntimeError("No current JSF ViewState to post back")
        self.requests += 1
        response = self.session.post(
            url,
            data=urlencode(
                [(str(key), str(value)) for key, value in (data.items() if isinstance(data, Mapping) else data)]
            ),
            headers={
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Accept": "*/*",
                "Origin": f"https://{self.portal.host}",
                "Referer": self.referer or url,
            },
            impersonate=BROWSER,
            allow_redirects=False,
            timeout=READ_TIMEOUT,
        )
        return self._page(response, url)

    def ajax(
        self, url: str, fields: Mapping[str, str], container: str, action: Mapping[str, str], *, read: bool
    ) -> str:
        """An A4J submit with the fields, the ViewState of the last answer and the action's parameters."""
        self._guard(url, read)
        body = {"AJAXREQUEST": container, **fields, STATE: self.state or "", **action, "AJAX:EVENTS_COUNT": "1"}
        return self.post(url, body, read=read)

    def submit(self, url: str, fields: Mapping[str, str], element: Any, *, read: bool) -> str:
        """Post ``fields`` with the A4J action of ``element`` (its onchange/onclick)."""
        container, action = jsf.ajax_event(element)
        return self.ajax(url, fields, container, action, read=read)

    def open_tab(self, draft: DraftRef, tab: str) -> str:
        """Open the draft and switch to one of its tabs (tabPartes, novoAnexo, informativo...). A read."""

        def once() -> str:
            self.open_draft(draft)
            return self.ajax(self.update_url, {}, "_viewRoot", {tab: tab, "ajaxSingle": tab}, read=True)

        return self._repeat(once)

    def multipart(
        self, url: str, data: Mapping[str, str], field: str, name: str, content: bytes, *, resource: bool
    ) -> Any:
        """Upload ``content`` (the manifest's own bytes) as ``name``. Always a write; never repeated."""
        self._guard(url, read=False, upload=True)
        self.requests += 1
        boundary = "----geckoformboundary" + uuid.uuid4().hex
        body = bytearray()

        def part(key: str, value: bytes, filename: str | None = None) -> None:
            if any(char in key for char in '\r\n"') or filename and any(char in filename for char in '\r\n"'):
                raise ValueError("Invalid multipart field or filename")
            body.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"'.encode())
            if filename:
                body.extend(f'; filename="{filename}"\r\nContent-Type: application/pdf'.encode())
            body.extend(b"\r\n\r\n")
            body.extend(value)
            body.extend(b"\r\n")

        fields = {**data, STATE: self.state or ""} if STATE in data else dict(data)
        for key, value in fields.items():
            if key == STATE and not resource:
                part(field, content, name)
            part(key, str(value).encode("utf-8" if resource else "iso-8859-1"))
        if resource or STATE not in fields:
            part(field, content, name)
        body.extend(f"--{boundary}--\r\n".encode())
        response = self.session.post(
            url,
            data=bytes(body),
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Accept": "application/json"
                if resource
                else "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Origin": f"https://{self.portal.host}",
                "Referer": self.referer or self.update_url,
                "Sec-Fetch-Dest": "empty" if resource else "iframe",
                "Sec-Fetch-Mode": "cors" if resource else "navigate",
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:147.0) Gecko/20100101 Firefox/147.0",
                **({"Sec-Fetch-User": "?1"} if not resource else {}),
                **({"X-Requested-With": "XMLHttpRequest"} if resource else {}),
                "Sec-Fetch-Site": "same-origin",
            },
            impersonate=BROWSER,
            allow_redirects=False,
            timeout=UPLOAD_TIMEOUT,
            http_version=CurlHttpVersion.V1_1,
        )
        if response.status_code != 200 or urlsplit(getattr(response, "url", url) or url).hostname != self.portal.host:
            raise RuntimeError(f"PJe document upload returned HTTP {response.status_code}")
        if not resource:
            self._page(response, url)
        return response
