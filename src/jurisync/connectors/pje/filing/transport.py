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
import re
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, cast
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup
from curl_cffi.const import CurlHttpVersion

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.auth.record import login_record
from jurisync.connectors.pje.filing import diagnostics
from jurisync.connectors.pje.filing.parsing import (
    INCIDENT_EDITOR,
    associated_codes,
    draft_identity,
    normalized,
    remote_classification,
)
from jurisync.connectors.pje.filing.retry import is_transient, retrying
from jurisync.core.http import UnsafeUrlError, require_url
from jurisync.core.jsf import response_html
from jurisync.core.session_pool import SessionExpired
from jurisync.portals import Portal

log = logging.getLogger(__name__)

READ_TIMEOUT = 45
UPLOAD_TIMEOUT = 60
BROWSER = "firefox147"
STATE = "javax.faces.ViewState"
ERROR_PAGES = ("error.seam", "errorUnexpected.seam")


class ReadOnlyViolation(RuntimeError):
    """A postback that may change the draft was attempted during a read-only verification."""


class Inconclusive(RuntimeError):
    """PJe showed only part of a list (a paged or partial grid): an absence there proves nothing."""


class IncidentalReferenceRequired(RuntimeError):
    """The Novo processo form refused a reference from this installation."""


# Set on every session a transport ran on: such a session is never offered as a new login again.
USED = "_jurisync_draft_session"


def is_new_login(session: Any) -> bool:
    """Whether ``session`` is one a login has just made and no transport ran on yet: it records its login
    (``auth.record``; a session restored from the cookie cache records none) and carries no ``USED`` mark."""
    return login_record(session) is not None and not getattr(session, USED, False)


def mark_used(session: Any) -> bool:
    if session is None:
        return True
    try:
        setattr(session, USED, True)
    except (AttributeError, TypeError):
        return False
    return bool(getattr(session, USED, False))


class DraftMismatch(RuntimeError):
    """The draft page or URL is not the draft bound to the job."""


@dataclass(frozen=True)
class DraftRef:
    """A draft of this portal: its numeric ``idProcesso`` and the ``update.seam`` URL that opens it."""

    id: str
    url: str = field(repr=False)  # carries the portal's ca token: never in a repr or a log
    issued: bool = False  # the portal itself gave this link (Incluir's answer, a Não Protocolados row)

    @property
    def incidental(self) -> bool:
        return urlsplit(self.url).path.endswith(f"/{INCIDENT_EDITOR}")


def has_draft_flow(portal: Portal) -> bool:
    """Whether the draft flow (JSF ``Processo/cadastrar.seam``) exists on this portal."""
    return portal.system == "pje" and portal.wired and not portal.kz and not portal.pje1x


def _subject_codes(html: str) -> list[str]:
    try:
        return associated_codes(html)[0]
    except RuntimeError:  # no subject grid rendered
        return []


class PjeTransport:
    def __init__(
        self, portal: Portal, session: Any, *, sleep: Callable[[float], None] = time.sleep, fresh: bool = False
    ) -> None:
        """``fresh``: the session is a new login in which no draft was selected yet (only such a conversation may
        press Incluir, see ``incluir``); refused when it is not (``is_new_login``). Every session a transport is
        made on is marked used (``mark_used``), whatever the transport does with it."""
        if not has_draft_flow(portal):
            raise ValueError("This portal has no JSF PJe draft flow")
        if fresh and not is_new_login(session):
            raise RuntimeError("Only a new login no transport ran on can start a new draft conversation")
        if not mark_used(session) and fresh:  # None (a transport for URL checks only) takes no mark
            raise RuntimeError("Only a session that can be marked used can start a new draft conversation")
        self.portal = portal
        self.session = session
        self.sleep = sleep
        self.register_url = portal.url("Processo/cadastrar.seam")
        self.regular_update_url = self.update_url = portal.url("Processo/update.seam")
        self.incidental_url = portal.url(f"Processo/{INCIDENT_EDITOR}")
        self.pending_url = portal.url("Processo/ConsultaProcessoNaoProtocolado/listView.seam")
        self.upload_url = portal.url("seam/resource/upload")
        self._paths = {urlsplit(url).path for url in (self.register_url, self.update_url, self.pending_url)}
        # Writes on these paths change a draft: they need the bound draft open.
        self._draft_paths = {urlsplit(self.update_url).path, urlsplit(self.upload_url).path}
        if portal.key == "trf1-1g":
            incidental_path = urlsplit(self.incidental_url).path
            self._paths.add(incidental_path)
            self._draft_paths.add(incidental_path)
        self.state: str | None = None
        self.answer_state: str | None = None
        self.referer: str | None = None
        self.requests = 0
        self.retries = 0
        self.read_only = False
        self.bound: str | None = None  # the draft the job owns; writes on update.seam need it opened
        self.opened: str | None = None  # the draft whose page was opened last
        self.reuse_draft_view = False
        self.fresh = fresh
        self.touched_draft = False  # a draft page or Não Protocolados was requested in this conversation
        self.visited_editor = False
        self.incidental_include_sent = False
        self.born_of: str | None = None  # the draft Incluir created in this conversation, if it did
        self.redirect_target: str | None = None  # Incluir's checked redirect target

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
        absolute = urljoin(self.regular_update_url, url)
        self.check_url(absolute)
        parts = urlsplit(absolute)
        ids = parse_qs(parts.query).get("idProcesso", [])
        editor_paths = {urlsplit(self.regular_update_url).path, urlsplit(self.incidental_url).path}
        if parts.path not in editor_paths or len(ids) != 1 or not ids[0].isascii() or not ids[0].isdecimal():
            raise DraftMismatch("PJe did not link a draft page with one numeric ID")
        if parse_qs(parts.query).get("id", ids) != ids or expected_id is not None and ids[0] != expected_id:
            raise DraftMismatch("The draft page is not the draft bound to this filing")
        return DraftRef(ids[0], absolute, issued)

    def bind(self, draft_id: str | None) -> None:
        self.bound = draft_id

    @contextmanager
    def reading(self) -> Iterator[None]:
        before, self.read_only = self.read_only, True
        try:
            yield
        finally:
            self.read_only = before

    # -- requests ------------------------------------------------------------------------------------------------

    def _repeat(self, call: Callable[[], str]) -> str:
        def counted(attempt: int, error: BaseException) -> None:
            self.retries += 1
            log.info("PJe read retried (attempt %d, %s)", attempt, type(error).__name__)

        return cast(str, retrying(call, sleep=lambda seconds: self.sleep(seconds), on_retry=counted))

    def _error_target(self, target: str) -> bool:
        return urlsplit(target).path.rsplit("/", 1)[-1] in ERROR_PAGES

    def _page(self, response: Any, url: str, *, redirect: bool = False) -> str:
        """The answer's HTML, if it landed on the expected page with a live session; tracks its ViewState.

        ``redirect`` is for Incluir's answer alone: A4J answers it with a 200 that names the new draft's page both in
        its ``Location`` header and in the body's ``Location`` meta (TRF5, live run 12/2026). That answer is taken
        only when both name the same ``update.seam`` of this portal, with one numeric ``idProcesso`` and an ``id``
        (if any) equal to it; its target is kept in ``redirect_target``. Anywhere else a ``Location`` header is a
        redirect and refused. The login markers and the portal's error pages are checked on every answer, the body of
        a 200 included."""
        headers = getattr(response, "headers", {}) or {}
        html = response_html(response)
        soup = BeautifulSoup(html, "html.parser")
        meta = soup.find("meta", attrs={"name": "Location"})
        meta_target = urljoin(url, str(meta.get("content", ""))) if meta is not None else ""
        ajax_redirect = response.status_code == 200 and str(headers.get("Ajax-Response", "")).lower() == "redirect"
        if redirect and ajax_redirect:
            header_target = urljoin(url, str(headers.get("Location", "")))
            if not jsf.same_endpoint(getattr(response, "url", url) or url, url):
                raise RuntimeError("PJe draft page returned an unexpected URL")
            for target in (header_target, meta_target):
                if jsf.LOGIN_LOCATION.search(target):
                    raise SessionExpired("PJe sent the draft action to the login page")
                if self._error_target(target):
                    raise RuntimeError("PJe redirected the draft action to an error page")
            if header_target != meta_target:
                raise RuntimeError("PJe named two different pages for the new draft")
            if not self._incidental_redirect_without_id(url, header_target):
                self.draft_ref(header_target)
                self.redirect_target = header_target
        else:
            jsf.check_page(response, url, "PJe draft page")
        if any(marker in html.lower() for marker in jsf.LOGIN_MARKERS):
            raise SessionExpired("PJe answered the draft action with the login page")
        if any(page in html for page in ERROR_PAGES):
            raise RuntimeError("PJe answered the draft action with an error page")
        if soup.find("meta", attrs={"name": "Ajax-Response", "content": "redirect"}) is not None:
            if jsf.LOGIN_LOCATION.search(meta_target):
                raise SessionExpired("PJe sent the draft action to the login page")
            if self._error_target(meta_target):
                raise RuntimeError("PJe redirected the draft action to an error page")
            if redirect and not ajax_redirect:
                raise RuntimeError("PJe did not name the new draft's page in its answer's headers")
        diagnostics.remember(html)  # only in the local diagnostic mode
        self.answer_state = jsf.latest_state(html, None)  # this answer's own ViewState, None when it carried none
        self.state = self.answer_state or self.state
        return html

    def _incidental_redirect_without_id(self, url: str, target: str) -> bool:
        if url != self.incidental_url:
            return False
        parts = urlsplit(self.check_url(target))
        return parts.path == urlsplit(url).path and not {"idProcesso", "id"}.intersection(
            parse_qs(parts.query, keep_blank_values=True)
        )

    def get(self, url: str) -> str:
        """Open a page (a read, repeated after a transient failure). The page's ViewState starts a new conversation."""
        self.check_url(url)
        self.opened = None  # a new page: the draft it shows is set by open_draft
        self._touch(url)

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

    def deletion_link_status(
        self, url: str, *, shell_keeps_subjects: bool = False
    ) -> Literal["error_page", "present", "inconclusive"]:
        """Read the draft's own link once. An empty editor or unusable response needs separate confirmation.

        A draft number, a populated classification or a populated subject grid is evidence against deletion.
        In TRF1 2G the empty shell can still render the subject grid while the classification form is gone.
        """
        draft = self.draft_ref(url)
        self._touch(url)
        self.requests += 1
        response = self.session.get(url, impersonate=BROWSER, allow_redirects=False, timeout=READ_TIMEOUT)
        headers = getattr(response, "headers", {}) or {}
        location = str(headers.get("Location", ""))
        if 300 <= response.status_code < 400:
            if jsf.LOGIN_LOCATION.search(location):
                raise SessionExpired("PJe sent the draft link to the login page")
            return "error_page" if self._error_target(urljoin(url, location)) else "inconclusive"
        if response.status_code != 200:
            return "inconclusive"
        html = response_html(response)
        if any(marker in html.lower() for marker in jsf.LOGIN_MARKERS):
            raise SessionExpired("PJe answered the draft link with the login page")
        soup = BeautifulSoup(html, "html.parser")
        update_path = urlsplit(draft.url).path
        editor = soup.select_one(
            '[id$="tabPanel:_form"], [id$="form_shifted"], [id$="assunto_shifted"], [id$="tabPartes_shifted"], '
            '[id$="processoPrioridadeProcesso_shifted"], [id$="novoAnexo_shifted"], [id$="informativo_shifted"], '
            "#dadosIniciais, #r_processoAssuntoListSearchForm, #formVincularPoloAtivo, "
            "#formAdicionarCaracteristicasProcesso, #formularioUpload"
        )
        if draft.id in draft_identity(html, update_path) or re.search(
            rf"(?<!\d){re.escape(draft.id)}(?!\d)", soup.get_text(" ")
        ):
            return "present"
        meta = soup.find("meta", attrs={"name": "Location"})
        if meta is not None and self._error_target(urljoin(url, str(meta.get("content", "")))):
            return "error_page"
        if editor is not None:
            if remote_classification(html) is not None:
                return "present"
            if _subject_codes(html) and (not shell_keeps_subjects or soup.find("form", id="formProcessoTrf")):
                return "present"
        return "inconclusive"

    def open_draft(self, draft: DraftRef) -> str:
        """GET the draft page and take it as open only with evidence that it is that draft.

        TRF5 1G (captured 12/2026) answers ``update.seam?idProcesso=N`` built from the ID alone with a draft page that
        never names N, so the URL proves nothing. The evidence is a link the portal itself gave (Incluir's answer, the
        draft's Não Protocolados row with its ``ca`` token), or a page that names exactly this ``idProcesso``. A page
        that names another one is a mismatch; one opened by a built URL without any evidence is inconclusive, and in
        both cases nothing can be written.
        """
        ref = self.draft_ref(draft.url, draft.id)
        html = self.get(draft.url)
        shown = draft_identity(html, urlsplit(ref.url).path)
        if shown and shown != {draft.id}:
            raise DraftMismatch("The page PJe opened shows another draft")
        if not shown and not draft.issued and draft.id != self.born_of:
            # Without the page naming the draft, only the portal's ca token, or a conversation Incluir started with
            # nothing else selected, says which draft is on screen.
            raise Inconclusive("PJe opened a draft page that does not prove which draft it is")
        self.opened = draft.id
        self.update_url = self.incidental_url if ref.incidental else self.regular_update_url
        return html

    def _guard(self, url: str, read: bool, *, upload: bool = False) -> None:
        self.check_url(url, upload=upload)
        if read:
            return
        if self.read_only:
            raise ReadOnlyViolation("A write was attempted during a read-only verification")
        path = urlsplit(url).path
        if path not in self._draft_paths:
            return
        if (
            url == self.incidental_url
            and self.incidental_include_sent
            and self.bound is None
            and not self.visited_editor
        ):
            return
        if self.bound is None or self.opened != self.bound:
            raise DraftMismatch("The open draft is not the draft bound to this filing")
        if path not in {urlsplit(self.update_url).path, urlsplit(self.upload_url).path}:
            raise DraftMismatch("The write does not target the editor of the bound draft")

    def _touch(self, url: str) -> None:
        if urlsplit(url).path in self._draft_paths and url != self.incidental_url:
            self.visited_editor = True
        if urlsplit(url).path != urlsplit(self.register_url).path:
            self.touched_draft = True

    def incluir(self, fields: Mapping[str, str]) -> DraftRef:
        """Press Incluir: only in a fresh conversation where no draft was selected, so the draft its answer names is
        the only one this conversation can show. That draft is then the conversation's own (``born_of``): its page is
        taken as that draft until the author's CPF search finds its row (see ``open_draft``)."""
        if not self.fresh or self.touched_draft or self.born_of is not None:
            raise RuntimeError("Incluir needs a new session in which no draft was selected")
        self.redirect_target = None
        html = self.ajax(self.register_url, fields, "_viewRoot", {}, read=False, redirect=True)
        if not self.redirect_target:
            if self.portal.key == "trf1-1g" and any(name.endswith(":processoReferenciaInput") for name in fields):
                soup = BeautifulSoup(html, "html.parser")
                if soup.find("form", id="processoTrfForm") is not None and re.search(
                    r"\bo campo processo de referencia nao (?:\w+ ){2}um processo cadastrado \w+ nesta mesma\b",
                    normalized(soup.get_text(" ", strip=True)),
                ):
                    raise IncidentalReferenceRequired
            raise RuntimeError("PJe did not return a new draft URL after Incluir")
        tokens = parse_qs(urlsplit(self.redirect_target).query).get("ca", [])
        draft = self.draft_ref(self.redirect_target, issued=len(tokens) == 1 and bool(tokens[0].strip()))
        self.born_of = draft.id
        return draft

    def incluir_incidental(self, fields: Mapping[str, str]) -> DraftRef | None:
        if (
            not self.fresh
            or self.visited_editor
            or self.bound is not None
            or self.born_of is not None
            or self.incidental_include_sent
            or self.referer != self.incidental_url
        ):
            raise RuntimeError("Incluir incidental needs a fresh conversation at the creation form")
        self.incidental_include_sent = True
        self.redirect_target = None
        try:
            self.ajax(
                self.incidental_url, fields, "form0Region", {"form0:save": "form0:save"}, read=False, redirect=True
            )
        finally:
            self.visited_editor = True
        if not self.redirect_target:
            return None
        draft = self.draft_ref(self.redirect_target)
        if not draft.incidental:
            raise DraftMismatch("PJe linked a regular draft after Incluir incidental")
        self.born_of = draft.id
        return draft

    def post(
        self,
        url: str,
        data: Iterable[tuple[str, str]] | Mapping[str, str],
        *,
        read: bool,
        redirect: bool = False,
    ) -> str:
        """A form postback. ``read`` says it changes nothing in PJe (a search, a tab, a select refresh)."""
        self._guard(url, read)
        self._touch(url)
        if self.state is None:
            raise RuntimeError("No current JSF ViewState to post back")
        opened, self.opened = self.opened, None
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
        html = self._page(response, url, redirect=redirect)
        self.opened = opened
        return html

    def ajax(
        self,
        url: str,
        fields: Mapping[str, str],
        container: str,
        action: Mapping[str, str],
        *,
        read: bool,
        redirect: bool = False,
    ) -> str:
        """An A4J submit with the fields, the ViewState of the last answer and the action's parameters."""
        self._guard(url, read)
        body = {"AJAXREQUEST": container, **fields, STATE: self.state or "", **action, "AJAX:EVENTS_COUNT": "1"}
        return self.post(url, body, read=read, redirect=redirect)

    def submit(self, url: str, fields: Mapping[str, str], element: Any, *, read: bool) -> str:
        """Post ``fields`` with the A4J action of ``element`` (its onchange/onclick)."""
        container, action = jsf.ajax_event(element)
        return self.ajax(url, fields, container, action, read=read)

    def open_tab(self, draft: DraftRef, tab: str, *, fresh_view: bool = False) -> str:
        """Read a tab; a verified open editor may switch tabs with its current ViewState."""
        if draft.incidental:
            tab = {"assunto": "assuntoTab", "form": "formTab", "informativo": "processoTab"}.get(tab, tab)

        def read_tab() -> str:
            action = {tab: tab}
            if not draft.incidental:
                action["ajaxSingle"] = tab
            return self.ajax(self.update_url, {}, "_viewRoot", action, read=True)

        if (
            self.reuse_draft_view
            and not fresh_view
            and self.opened == self.bound == draft.id
            and self.referer == draft.url
            and self.state is not None
        ):
            try:
                html = read_tab()
            except Exception as error:  # noqa: BLE001 - only a transient read failure may reopen the editor
                if not is_transient(error):
                    raise
            else:
                shown = draft_identity(html, urlsplit(self.update_url).path)
                if shown and shown != {draft.id}:
                    self.opened = None
                    raise DraftMismatch("The tab PJe rendered shows another draft")
                return html

        def once() -> str:
            self.open_draft(draft)
            return read_tab()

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
