"""One process (eproc_get_process): the quick search, the detail page, its event pages, the lists it links to, the
document inventory and, after the ciência check, the documents asked for."""

import hashlib
import re
import time
from dataclasses import dataclass
from urllib.parse import urljoin

from curl_cffi.requests.exceptions import RequestException

from jurisync import portals
from jurisync.connectors.eproc import arvore, ciencia
from jurisync.connectors.eproc.client import (
    AJAX_ACTIONS,
    NOT_FOUND_ACTION,
    READ_ACTIONS,
    _redact,
    _response_error,
    _route_action,
    _search_endpoint,
    fetch,
    request,
    require_route,
    session_context,
)
from jurisync.connectors.eproc.documents import read_selected_documents
from jurisync.connectors.eproc.notices import forget_pending, pending_notices
from jurisync.connectors.eproc.parsers import (
    additional_information_request,
    parse_additional_information,
    parse_event_response,
    parse_panel,
    parse_process_detail,
    parse_process_exams,
    parse_process_hearings,
    process_links,
)
from jurisync.core import cnj
from jurisync.core.http import REDIRECTS
from jurisync.core.session_cache import SessionCache

MAX_EVENT_PAGES = 5  # event pages read per process; a longer timeline reports event_pagination_limit


REUSE_SECONDS = 30
REUSE_PROCESSES = 8


@dataclass
class _Recent:
    url: str
    detail_hash: bytes
    first_hash: bytes = b""
    history: tuple | None = None
    extras: tuple | None = None
    tree: list | None = None


_recent = SessionCache[tuple[str, str], _Recent](ttl=REUSE_SECONDS, max_entries=REUSE_PROCESSES)


def _latest(events):
    if not events:
        return []

    def day(item):
        value = item.get("dateTime", item.get("date", "")) if isinstance(item, dict) else ""
        match = re.search(r"\d{2}/\d{2}/\d{4}|\d{4}-\d{2}-\d{2}", str(value))
        return match.group(0) if match else str(value)

    newest = day(events[0])
    return [event for event in events if day(event) == newest]


def _merge_events(existing, incoming):
    merged = []
    seen = set()
    for event in [*existing, *incoming]:
        if not isinstance(event, dict):
            continue
        marker = event.get("id") or (event.get("dateTime"), event.get("description"), event.get("label"))
        if marker in seen:
            continue
        seen.add(marker)
        merged.append(event)
    return merged


def _event_pages(session, detail_url, detail, initial_events, *, portal, current, previous, document_ids, max_pages):
    request_info = detail.get("eventRequest")
    if not isinstance(request_info, dict):
        return initial_events, {"complete": False, "loadedPages": 0}, ["event_refresh_unavailable"]
    event_url = request_info.get("url")
    data = request_info.get("data")
    if not isinstance(event_url, str) or not isinstance(data, dict):
        return initial_events, {"complete": False, "loadedPages": 0}, ["event_refresh_unavailable"]
    data = dict(data)
    event_url = urljoin(detail_url, event_url)
    require_route(event_url, AJAX_ACTIONS, ajax=True, portal=portal)
    diagnostics = []
    events = list(initial_events)
    pagination = {"complete": False, "loadedPages": 0}
    try:
        response, body = request(session, "POST", event_url, data=data, ajax=True, portal=portal)
        if response.status_code != 200 or _response_error(response, body):
            raise RuntimeError("event_refresh_failed")
        parsed = parse_event_response(body, portals.eproc(portal).base_url)
        if not isinstance(parsed, dict):
            raise RuntimeError("event_refresh_failed")
        events = _merge_events(events, parsed.get("events", []))
        current.first_hash = hashlib.sha256(body.encode()).digest()
        pagination = dict(parsed.get("pagination") or {})
        pagination["loadedPages"] = 1
        next_url = pagination.get("url")
        total = pagination.get("totalPages")
        if next_url and isinstance(total, int) and total > 1:
            # Only reuse a complete tail behind an unchanged first page. Links used to
            # open documents must come from this call, even when the history is cached.
            if total <= max_pages and previous and previous.first_hash == current.first_hash and previous.history:
                fresh = {doc.get("id") for event in events for doc in event.get("documents", [])}
                tail, saved_pagination = previous.history
                older = {doc.get("id") for event in tail for doc in event.get("documents", [])}
                if not document_ids or (fresh.issuperset(document_ids) and older.isdisjoint(document_ids)):
                    current.history = previous.history
                    return _merge_events(events, tail), saved_pagination, []
            first_count = len(events)
            for page in range(1, min(total, max_pages)):
                page_url = urljoin(event_url, next_url)
                page_ajax = "acao_ajax=" in page_url
                page_data = dict(data)
                page_data["pagina"] = str(page)
                page_response, page_body = request(
                    session, "POST", page_url, data=page_data, ajax=page_ajax, portal=portal
                )
                if page_response.status_code != 200 or _response_error(page_response, page_body):
                    raise RuntimeError("event_refresh_failed")
                page_result = parse_event_response(page_body, portals.eproc(portal).base_url)
                if not isinstance(page_result, dict):
                    raise RuntimeError("event_refresh_failed")
                events = _merge_events(events, page_result.get("events", []))
                pagination = dict(page_result.get("pagination") or pagination)
                pagination["loadedPages"] = page + 1
                next_url = pagination.get("url", next_url)
            if total <= max_pages:
                current.history = (events[first_count:], pagination)
        loaded = pagination.get("loadedPages", 1)
        pagination["complete"] = bool(total is not None and loaded >= total) if total else not next_url
        if total and total > max_pages:
            pagination["complete"] = False
            diagnostics.append("event_pagination_limit")
    except (RuntimeError, RequestException):
        diagnostics.append("event_refresh_failed")
        pagination["complete"] = False

    return events, pagination, diagnostics


def _process_extras(session, detail_body, detail_url, *, portal):
    """``(additionalInformation, audiencias, pericias, diagnostics)`` from the lists the process page links to.

    One request each; ``audiencias``/``pericias`` are None when the page has no such button. A list that fails is
    reported in diagnostics and does not stop the read; a login page answer expires the session (nothing was opened).
    """
    base_url = portals.eproc(portal).base_url
    diagnostics = []

    def read(url, data, action, name):
        url = urljoin(detail_url, url)
        body, error = fetch(
            session, "POST" if data is not None else "GET", url, data=data, portal=portal, actions={action}
        )
        if error:
            diagnostics.append(f"{name}_failed")
            return None
        return body

    information = {}
    information_request = additional_information_request(detail_body, base_url)
    if information_request:
        body = read(*information_request, "processo_montar_informacoes_adicionais", "additional_information")
        information = parse_additional_information(body) if body is not None else {}
    links = process_links(detail_body, base_url)
    hearings = exams = None
    if links.get("hearings"):
        body = read(links["hearings"], None, "audiencia_listar", "audiencias")
        hearings = parse_process_hearings(body) if body is not None else None
    if links.get("exams"):
        body = read(links["exams"], None, "exame_listar", "pericias")
        exams = parse_process_exams(body) if body is not None else None
    return information, hearings, exams, diagnostics


def _failure(portal, process_number, diagnostic):
    return {
        "success": False,
        "source": "eproc",
        "portal": portal,
        "processNumber": process_number,
        "diagnostics": [diagnostic],
    }


def _detail_url(session, panel_html, panel, process_number, *, panel_url, portal):
    """``(detail_url, None)`` of the process page the quick search redirects to, or ``(None, diagnostic)``."""
    base_url = portals.eproc(portal).base_url
    search = _search_endpoint(panel_html, panel)
    search_url = urljoin(panel_url or base_url, search["action"])
    require_route(search_url, portal=portal)
    if _route_action(search_url) != "processo_pesquisa_rapida":
        raise RuntimeError("Unexpected eproc process search action")
    data = {
        search["numberField"]: process_number,
        search["submitField"]: search.get("submitValue") or "",
        search["returnField"]: search["returnValue"],
    }
    search_response, search_body = request(session, "POST", search_url, data=data, portal=portal)
    if search_response.status_code not in REDIRECTS:
        return None, _response_error(search_response, search_body) or "process_search_failed"
    location = search_response.headers.get("Location")
    if not location:
        raise RuntimeError("eproc process search redirect had no location")
    detail_url = urljoin(search_response.url or search_url, location)
    require_route(detail_url, READ_ACTIONS | {NOT_FOUND_ACTION}, portal=portal)
    if _route_action(detail_url) == NOT_FOUND_ACTION:
        # A number this instance does not hold sends the quick search to the Consulta Processual form.
        return None, "process_not_found"
    if _route_action(detail_url) != "processo_selecionar":
        raise RuntimeError("Unexpected eproc process search redirect action")
    return detail_url, None


def _inventory(
    session,
    detail,
    events,
    detail_body,
    detail_url,
    process_number,
    *,
    inventory,
    timeline_complete,
    document_ids,
    portal,
    current,
    previous,
):
    """``(documents, source, diagnostics)``: the documents of the page and the timeline, plus the Árvore's when
    ``arvore.wanted`` says so."""
    documents = {document.get("id"): document for document in detail.get("documents", []) if document.get("id")}
    for event in events:
        for document in event.get("documents", []):
            if document.get("id"):
                documents[document["id"]] = document
    if not arvore.wanted(inventory, timeline_complete=timeline_complete, known=documents, document_ids=document_ids):
        return list(documents.values()), "timeline", []
    if previous and previous.tree is not None and not document_ids:
        tree = previous.tree
    else:
        tree, tree_problem = arvore.read_tree(session, detail_body, detail_url, process_number, portal=portal)
        if tree_problem:
            return list(documents.values()), "timeline", [tree_problem]
    current.tree = tree
    for document in tree:
        documents.setdefault(document["id"], document)
    return list(documents.values()), "tree", []


def fetch_process(
    process_number,
    scope="page",
    document_ids=None,
    *,
    session=None,
    panel_html=None,
    panel_url=None,
    portal,
    save=False,
    inventory="auto",
    inventory_offset=0,
    include_extras=True,
    max_event_pages=MAX_EVENT_PAGES,
):
    """Read one process; with ``document_ids`` also the text of those documents.

    The lawyer's pending queues are read before any document is opened, and nothing is refused for them: the result
    always carries the ``ciencia`` block (``ciencia.notice``), which the caller must relay to the user.

    ``inventory`` says whether the document inventory also lists the Árvore (``arvore``): ``auto`` when the timeline
    was not read to its end or a requested id is not in it, ``tree`` always, ``timeline`` never. The answer shows
    ``arvore.INVENTORY_PAGE`` entries from ``inventory_offset``; ``documentIds`` are looked up in all of it.
    """
    portal = portals.eproc(portal).key  # aliases in, current key out
    if not isinstance(process_number, str) or not cnj.parse(process_number):
        raise ValueError("process_number must be a formatted CNJ number")
    if scope not in ("latest", "page"):
        raise ValueError("scope must be latest or page")
    if not 1 <= max_event_pages <= MAX_EVENT_PAGES:
        raise ValueError("Invalid number of event pages")
    arvore.check(inventory, inventory_offset)

    with session_context(session, panel_html, panel_url, portal=portal) as (session, panel_html, panel_url):
        base_url = portals.eproc(portal).base_url
        panel = parse_panel(panel_html, base_url)
        started = time.monotonic()
        cache_key = (portal, process_number)
        entry = _recent.get(session, cache_key)
        # Consume the entry before I/O so a failed read cannot leave it behind.
        if document_ids is None:
            _recent.discard(session, cache_key)
        else:
            _recent.clear(session)
        previous = entry.value if entry is not None else None
        detail_url = previous.url if previous else None
        while True:
            if not detail_url:
                detail_url, error = _detail_url(
                    session, panel_html, panel, process_number, panel_url=panel_url, portal=portal
                )
                if error or not detail_url:
                    return _failure(portal, process_number, error or "process_search_failed")
            detail_response, detail_body = request(session, "GET", detail_url, portal=portal)
            error = _response_error(detail_response, detail_body)
            if previous and error in ("http_404", "http_410"):
                # Resolve an expired link once. Never repeat a denial or a document opening.
                previous = detail_url = None
                continue
            if error:
                return _failure(portal, process_number, error)
            break
        detail = parse_process_detail(detail_body, base_url)
        if detail.get("number") != process_number:
            return _failure(portal, process_number, "process_not_found")
        current = _Recent(detail_url, hashlib.sha256(detail_body.encode()).digest())
        if previous and previous.detail_hash != current.detail_hash:
            previous = None
        events, pagination, event_diagnostics = _event_pages(
            session,
            detail_url,
            detail,
            detail.get("events", []),
            portal=portal,
            current=current,
            previous=previous,
            document_ids=document_ids,
            max_pages=max_event_pages,
        )
        if previous and (not current.first_hash or previous.first_hash != current.first_hash or event_diagnostics):
            previous = None
        selected_events = _latest(events) if scope == "latest" else events
        if include_extras:
            current.extras = (previous.extras if previous else None) or _process_extras(
                session, detail_body, detail_url, portal=portal
            )
            information, hearings, exams, extra_diagnostics = current.extras
        else:
            information, hearings, exams, extra_diagnostics = {}, None, None, ["extras_not_requested"]
        timeline_complete = bool(pagination.get("complete")) and not event_diagnostics
        document_inventory, inventory_source, tree_diagnostics = _inventory(
            session,
            detail,
            events,
            detail_body,
            detail_url,
            process_number,
            inventory=inventory,
            timeline_complete=timeline_complete,
            document_ids=document_ids,
            current=current,
            previous=previous if inventory_offset else None,
            portal=portal,
        )
        diagnostics = list(event_diagnostics) + tree_diagnostics
        shown, inventory_counts = arvore.inventory_page(document_inventory, inventory_offset, inventory_source)
        internal = {**detail, "events": selected_events, "documents": document_inventory}
        attachments = []
        # Read the pending queues before opening anything: afterwards the intimação may no longer be pending.
        if document_ids is not None:
            forget_pending(session)  # a read that opens documents reports what the queues show now
        notices, problem = pending_notices(session, panel, process_number, panel_url=panel_url, portal=portal)
        block = ciencia.notice(
            process_number,
            document_ids,
            notices=notices,
            problem=problem,
            events=events,
            events_complete=timeline_complete,
        )
        if document_ids is not None:
            try:
                attachments = read_selected_documents(
                    internal, document_ids, session=session, portal=portal, save=save, ciencia_checked=True
                )
            finally:
                forget_pending(session)
        result = {
            "success": True,
            "source": "eproc",
            "portal": portal,
            "processNumber": process_number,
            "scope": scope,
            "scopeSemantics": "latest_date_bucket" if scope == "latest" else "timeline_pages",
            "metadata": {
                **{
                    key: value
                    for key, value in detail.items()
                    if key not in {"number", "parties", "events", "documents", "eventRequest"}
                },
                # Counts cover every loaded event page, not just the first one.
                "eventCount": len(events),
                "documentCount": len(document_inventory),
                "additionalInformation": information,
            },
            "parties": detail.get("parties", []),
            "timeline": selected_events,
            "documentInventory": shown,
            "inventorySource": inventory_source,
            "inventory": inventory_counts,
            "attachments": attachments,
            "pagination": pagination,
            "diagnostics": diagnostics + extra_diagnostics,
            "prazos": ciencia.deadlines(events),
            "audiencias": hearings,
            "pericias": exams,
            "ciencia": block,
        }
        answer = _redact(result)
        if document_ids is None and not diagnostics and not problem and (not include_extras or not extra_diagnostics):
            stored_at = entry.stored_at if previous is not None and entry is not None else started
            _recent.put(session, cache_key, current, stored_at=stored_at)
        return answer
