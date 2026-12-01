"""The lawyer's citação/intimação queues (eproc_list_intimacoes) and the pending-queue check that precedes opening a
document (``process.fetch_process``)."""

import re
import time
import weakref
from urllib.parse import urljoin

from jurisync import portals
from jurisync.connectors.eproc import ciencia
from jurisync.connectors.eproc.client import (
    QUEUE_KINDS,
    _iso_date,
    _panel_endpoint,
    _queue_endpoint,
    _redact,
    _response_error,
    _state_link,
    _state_links,
    fetch,
    request,
    session_context,
)
from jurisync.connectors.eproc.parsers import parse_panel, parse_process_list_page
from jurisync.core import intimacao
from jurisync.core.session_pool import SessionExpired

# Seconds the pending queues read for one session answer the next process reads; opening a document drops them,
# since the intimação it belongs to may no longer be pending.
PENDING_TTL = 120
clock = time.monotonic
_pending = weakref.WeakKeyDictionary()  # session -> (read at, queues)


def situation(item, queue):
    """The shared ``situacao``/``prazoFinal`` keys (``core.intimacao``) of one queue row.

    A pending row whose deadline start reads "Aguarda publicação no DJEN" (every pending TJMG row, 27/11/2026) waits
    for the publication, which gives the ciência; the portal does not let it be opened early.
    """
    end = _iso_date(item.get("deadlineEnd"))
    if queue in ciencia.PENDING_QUEUES:
        waiting = ciencia.awaiting_publication(item)
        return intimacao.fields(intimacao.AWAITING_PUBLICATION if waiting else intimacao.AWAITING_CIENCIA)
    if queue in ("open_deadlines", "urgent", "due_today"):
        return intimacao.fields(intimacao.RUNNING if end else intimacao.UNKNOWN, end, "portal")
    if queue == "expired_deadline":
        return intimacao.fields(intimacao.EXPIRED, end, "portal")
    return intimacao.fields(intimacao.UNKNOWN, end, "portal")


def _situated(items, queue):
    pending = queue in ciencia.PENDING_QUEUES
    return [{**item, "queue": queue, "cienciaPendente": pending, **situation(item, queue)} for item in items]


def list_notices(queue=None, *, session=None, panel_html=None, panel_url=None, portal):
    """One queue's rows; without ``queue``, what needs the lawyer: the pending queues and the open deadlines together.

    Every row carries ``situacao``, ``prazoFinal`` and ``prazoFinalTipo`` (``core.intimacao``) and its ``queue``.
    """
    portal = portals.eproc(portal).key  # aliases in, current key out
    if queue is not None and queue not in QUEUE_KINDS:
        raise ValueError(f"queue must be one of {', '.join(QUEUE_KINDS)}")
    with session_context(session, panel_html, panel_url, portal=portal) as (session, panel_html, panel_url):
        base_url = portals.eproc(portal).base_url
        panel = parse_panel(panel_html, base_url)
        if queue is None:
            return _attention(session, panel, panel_url=panel_url, portal=portal)
        endpoint = _queue_endpoint(session, panel, queue, panel_url=panel_url, portal=portal)
        if endpoint is None:
            raise RuntimeError(f"Authenticated panel did not expose the {queue} queue")
        response, body = request(session, "GET", urljoin(panel_url or base_url, endpoint), portal=portal)
        error = _response_error(response, body)
        if error:
            return {
                "success": False,
                "source": "eproc",
                "portal": portal,
                "queue": queue,
                "items": [],
                "diagnostics": [error],
            }
        parsed = parse_process_list_page(body, base_url)
        items = parsed.get("items", [])
        return {
            "success": True,
            "source": "eproc",
            "portal": portal,
            "queue": queue,
            "items": _redact(_situated(items, queue)),
            "pagination": _redact(parsed.get("pagination", {})),
            "diagnostics": [],
        }


def _attention(session, panel, *, panel_url, portal):
    """The pending queues and the open-deadline queue in one list, each intimação once."""
    queues = list(pending_queues(session, panel, panel_url=panel_url, portal=portal))
    base_url = portals.eproc(portal).base_url
    endpoint = _queue_endpoint(session, panel, "open_deadlines", panel_url=panel_url, portal=portal)
    if endpoint is None:
        queues.append(("open_deadlines", [], False, "the panel did not expose the open_deadlines queue"))
    else:
        url = urljoin(panel_url or base_url, endpoint)
        body, error = fetch(session, "GET", url, portal=portal, actions={QUEUE_KINDS["open_deadlines"]})
        if error:
            queues.append(("open_deadlines", [], False, f"the open_deadlines queue answered {error}"))
        else:
            parsed = parse_process_list_page(body, base_url)
            complete = bool((parsed.get("pagination") or {}).get("complete"))
            queues.append(("open_deadlines", parsed.get("items", []), complete, None))
    # A row an earlier queue already listed is the same intimação; rows of one queue are all kept (the checkbox value
    # of the open-deadline queue is the process, shared by its intimações: JFRS and TJMG, 27/11/2026).
    items, seen = [], set()
    for queue, rows, _, _ in queues:
        keys = [(row.get("processNumber"), row.get("deadlineEvent"), row.get("requestedAt")) for row in rows]
        items.extend(row for row, key in zip(_situated(rows, queue), keys, strict=True) if key not in seen)
        seen.update(keys)
    problems = [problem for *_, problem in queues if problem]
    return {
        "success": any(not problem for *_, problem in queues),
        "source": "eproc",
        "portal": portal,
        "queue": None,
        "queues": [
            {"queue": queue, "count": len(rows), "complete": complete, **({"problem": problem} if problem else {})}
            for queue, rows, complete, problem in queues
        ],
        "items": _redact(items),
        "pagination": {
            "itemCount": len(items),
            "complete": not problems and all(complete for _, _, complete, _ in queues),
        },
        "diagnostics": problems,
    }


def pending_queues(session, panel, *, panel_url, portal):
    """``[(queue, items, complete, problem)]``: the lawyer's pending citação/intimação queues.

    ``problem`` is set when a queue could not be read. The main pending queue must be advertised by the panel; the
    other kinds are read when it shows them. A complete reading is reused for ``PENDING_TTL`` seconds by the
    same session, until ``forget_pending``.
    """
    cached = _pending.get(session)
    if cached is not None and clock() - cached[0] < PENDING_TTL:
        return cached[1]
    base_url = portals.eproc(portal).base_url
    queues, state = [], False
    for queue in ciencia.PENDING_QUEUES:
        try:
            try:
                endpoint = _panel_endpoint(panel, queue)
            except RuntimeError:
                if state is False:
                    state = _state_links(session, panel, panel_url=panel_url, portal=portal)
                endpoint = _state_link(state, queue, portal)
            if endpoint is None:
                if queue == "pending":
                    queues.append((queue, [], False, "the panel did not expose the pending queue"))
                continue
            url = urljoin(panel_url or base_url, endpoint)
            response, body = request(session, "GET", url, portal=portal, actions={QUEUE_KINDS[queue]})
        except RuntimeError:
            queues.append((queue, [], False, f"the {queue} queue request failed"))
            continue
        error = _response_error(response, body)
        if error == "session_expired":
            raise SessionExpired("eproc session expired")  # nothing was opened yet: the read can be repeated
        if error:
            queues.append((queue, [], False, f"the {queue} queue answered {error}"))
            continue
        parsed = parse_process_list_page(body, base_url)
        queues.append((queue, parsed.get("items", []), bool((parsed.get("pagination") or {}).get("complete")), None))
    if all(complete and not problem for _, _, complete, problem in queues):
        _pending[session] = (clock(), queues)
    return queues


def forget_pending(session):
    _pending.pop(session, None)


def pending_notices(session, panel, process_number, *, panel_url, portal):
    """``(rows, problem)``: this process' rows in the lawyer's pending citação/intimação queues.

    ``problem`` is set when a queue could not be read to its end, so an empty ``rows`` does not prove that nothing is
    pending.
    """
    wanted = re.sub(r"\D", "", process_number)
    rows, problem = [], None
    for queue, items, complete, error in pending_queues(session, panel, panel_url=panel_url, portal=portal):
        if error:
            problem = problem or error
            continue
        found = [item for item in items if re.sub(r"\D", "", item.get("processNumber") or "") == wanted]
        rows.extend({**item, "queue": queue} for item in found)
        if not found and not complete:
            problem = problem or f"the {queue} queue was not read to its end"
    return rows, problem
