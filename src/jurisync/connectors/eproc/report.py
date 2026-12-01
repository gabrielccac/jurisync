"""Relação de Processos (eproc_list_processes): the lawyer's process report, its filters and its pager."""

from urllib.parse import urljoin

from jurisync import portals
from jurisync.connectors.eproc.client import (
    PROCESS_REPORT_ACTION,
    _redact,
    _response_error,
    fetch,
    request,
    session_context,
)
from jurisync.connectors.eproc.parsers import (
    PRAZO_FILTER,
    parse_lawyer_process_report,
    parse_panel,
    report_filter_request,
    report_page_request,
)
from jurisync.core.responses import BUDGET, compact

MAX_REPORT_PAGES = 20
# A list read cut by the answer budget: a larger maxPages would stop at the same place, so no next is offered.
BUDGET_NOTE = "stopped at the answer budget: narrow the filters to read the rest"


def list_processes(
    *,
    session=None,
    panel_html=None,
    panel_url=None,
    portal,
    max_pages=1,
    include_archived=None,
    prazo=None,
    latest_first=False,
    date_from=None,
    date_to=None,
):
    """Read Relação de Processos, up to ``max_pages`` pages of its pager.

    Without filters the portal's defaults apply, which leave baixados out on every portal. ``include_archived`` and
    ``prazo`` (a ``PRAZO_FILTER`` key) search again with the list form, as its Buscar button does; ``latest_first``
    opens the panel's "Últimas movimentações" link (latest movement first) instead of the plain list. ``date_from`` and
    ``date_to`` (``DD/MM/AAAA``) filter by the intimation date the same way.

    The portal shows 50 rows a page (500 on TJSC). Later pages are asked for the way the pager does it: the list form
    is posted again with the same criteria and ``hdnInfraPaginaAtual``. ``pagination.complete`` is true only when
    every row the caption counts was read.
    """
    portal = portals.eproc(portal).key
    if not isinstance(max_pages, int) or isinstance(max_pages, bool) or not 1 <= max_pages <= MAX_REPORT_PAGES:
        raise ValueError(f"max_pages must be between 1 and {MAX_REPORT_PAGES}")
    if prazo is not None and prazo not in PRAZO_FILTER:
        raise ValueError(f"prazo must be one of {', '.join(PRAZO_FILTER)}")
    with session_context(session, panel_html, panel_url, portal=portal) as (session, panel_html, panel_url):
        base_url = portals.eproc(portal).base_url
        panel = parse_panel(panel_html, base_url)
        notes = []
        endpoint = panel["actions"].get(PROCESS_REPORT_ACTION)
        latest = (panel.get("variants") or {}).get(PROCESS_REPORT_ACTION, {}).get("ord_ultimas_movimentacoes")
        if latest_first and latest:
            endpoint = latest
        elif latest_first:
            notes.append("latest_movement_order_unavailable")
        if not endpoint:
            raise RuntimeError("Authenticated panel did not expose Relação de Processos")
        endpoint = urljoin(panel_url or base_url, endpoint)
        response, body = request(session, "GET", endpoint, portal=portal, actions={PROCESS_REPORT_ACTION})
        error = _response_error(response, body)
        if not error and (include_archived is not None or prazo is not None or date_from or date_to):
            filtered = report_filter_request(
                body, base_url, include_archived=include_archived, prazo=prazo, date_from=date_from, date_to=date_to
            )
            if filtered is None:
                raise RuntimeError("Relação de Processos did not show its filter form")
            url, fields = filtered
            url = urljoin(endpoint, url)
            response, body = request(session, "POST", url, data=fields, portal=portal, actions={PROCESS_REPORT_ACTION})
            error = _response_error(response, body)
        if error:
            parsed = {"items": [], "pagination": {}, "diagnostics": [error]}
        else:
            parsed = parse_lawyer_process_report(body, base_url)
            if not parsed["diagnostics"]:
                parsed = _report_pages(session, body, parsed, endpoint, max_pages=max_pages, portal=portal)
        if latest_first and latest:
            parsed.setdefault("filters", {})["order"] = "latest_movement"
        parsed["notes"] = notes + parsed.get("notes", [])
        return _redact(
            {
                "success": not parsed["diagnostics"],
                "source": "eproc",
                "portal": portal,
                "scope": "lawyer_processes",
                **parsed,
            }
        )


def _report_pages(session, body, first, endpoint, *, max_pages, portal):
    """``first`` plus the following report pages, at most ``max_pages`` in all, with truthful pagination.

    The pager's page count is not needed (no portal showed one, 27/11/2026): pages are asked for until the caption's
    count is read, a page comes back empty, the form has no pager, ``max_pages`` or the answer budget.
    """
    base_url = portals.eproc(portal).base_url
    items = list(first["items"])
    seen = {item.get("processNumber") for item in items}
    pagination = dict(first["pagination"])
    total, total_pages = pagination.get("totalItems"), pagination.get("totalPages")
    notes = []
    page = 0
    while (
        (total is None or len(items) < total) and page + 1 < max_pages and (not total_pages or page + 1 < total_pages)
    ):
        if len(compact(items)) > BUDGET:
            notes.append(BUDGET_NOTE)
            break
        following = report_page_request(body, base_url, page + 1)
        if following is None:
            notes.append("report_pager_unavailable")
            break
        url, fields = following
        url = urljoin(endpoint, url)
        body, error = fetch(session, "POST", url, data=fields, portal=portal, actions={PROCESS_REPORT_ACTION})
        parsed = {"diagnostics": [error]} if error else parse_lawyer_process_report(body, base_url)
        if parsed["diagnostics"]:
            notes.append(f"report_page_{page + 2}_failed")
            break
        numbers = {item.get("processNumber") for item in parsed["items"]}
        if (
            parsed["pagination"].get("page") != page + 1
            or parsed["pagination"].get("totalItems") != total
            or numbers & seen
        ):
            # The portal answered another page or a different list: stop rather than mix lists.
            notes.append(f"report_page_{page + 2}_mismatch")
            break
        if not parsed["items"]:
            break  # past the last page
        page += 1
        items.extend(parsed["items"])
        seen |= numbers
    complete = total is not None and len(items) >= total
    pagination.update({"pagesRead": page + 1, "itemCount": len(items), "complete": complete})
    if not complete and not notes and page + 1 == max_pages:
        notes.append(f"stopped at maxPages={max_pages}" + (f" of {total_pages}" if total_pages else ""))
    return {**first, "items": items, "pagination": pagination, "notes": notes}
