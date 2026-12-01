"""The panel's audiência lists (eproc_list_audiencias), each followed through its own pager."""

from urllib.parse import urljoin

from jurisync import portals
from jurisync.connectors.eproc.client import HEARING_SITUATIONS, _iso_date, _redact, fetch, session_context
from jurisync.connectors.eproc.parsers import parse_hearing_list, parse_panel, report_page_request
from jurisync.core import cnj
from jurisync.core.responses import BUDGET, dated, listing, slice_budget

MAX_HEARING_PAGES = 10
HEARING_PAGER = 'form[action]:has(input[name="hdnInfraPaginaAtual"])'


def _hearing_pages(session, url, action, *, max_pages, portal):
    """``(items, entry)`` of one audiência list, following its pager up to ``max_pages`` pages; ``entry`` is its
    ``lists[]`` line (count, complete, totalPages, problem when it could not be read)."""
    base_url = portals.eproc(portal).base_url
    body, error = fetch(session, "GET", url, portal=portal, actions={action})
    if error:
        return [], {"count": 0, "complete": False, "problem": error}
    parsed = parse_hearing_list(body, base_url)
    items, pagination = list(parsed["items"]), parsed["pagination"]
    if not items and not pagination["complete"]:
        # Neither rows in the known layout nor the empty table area: another layout, not an empty list.
        return [], {"count": 0, "complete": False, "problem": "layout not recognized"}
    total, total_pages = pagination.get("totalItems"), pagination.get("totalPages")
    page, problem = 0, None
    while total_pages and page + 1 < min(total_pages, max_pages):
        page += 1
        following = report_page_request(body, url, page, form=HEARING_PAGER)
        if following is None:
            problem = "pager not found"
            break
        page_url, fields = following
        body, error = fetch(session, "POST", page_url, data=fields, portal=portal, actions={action})
        parsed = None if error else parse_hearing_list(body, base_url)
        if parsed is None or parsed["pagination"].get("page") != page:
            problem = f"page {page + 1} {error or 'did not match'}"  # stop rather than mix lists
            break
        items.extend(parsed["items"])
    # A count in the caption ("(843 registros - 1 a 500)") decides; without one, every page of the pager was read.
    complete = problem is None and (len(items) >= total if total is not None else (total_pages or 1) <= max_pages)
    entry = {"count": len(items), "complete": complete, "totalItems": total, "totalPages": total_pages}
    return items, {**entry, "problem": problem} if problem else entry


def _check_arguments(situation, kind, process_number, max_pages, offset):
    """The panel's lists by kind for ``situation``; a ValueError for any argument out of range."""
    lists_by_kind = HEARING_SITUATIONS.get(situation)
    if lists_by_kind is None:
        raise ValueError(f"situation must be one of {', '.join(HEARING_SITUATIONS)}")
    if kind is not None and kind not in lists_by_kind:
        raise ValueError(f"kind must be one of {', '.join(lists_by_kind)}")
    if process_number is not None and not (isinstance(process_number, str) and cnj.parse(process_number)):
        raise ValueError("process_number must be a formatted CNJ number")
    if not isinstance(max_pages, int) or isinstance(max_pages, bool) or not 1 <= max_pages <= MAX_HEARING_PAGES:
        raise ValueError(f"max_pages must be between 1 and {MAX_HEARING_PAGES}")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise ValueError("offset must be 0 or more")
    return lists_by_kind


def _read_lists(session, panel, lists_by_kind, kind, *, panel_url, max_pages, portal):
    """``(items, lists, problems)`` of the panel's lists of ``kind`` (both kinds without one)."""
    base_url = portals.eproc(portal).base_url
    items, lists, problems = [], [], []
    for list_kind, action in lists_by_kind.items():
        if kind not in (None, list_kind):
            continue
        endpoint = panel["actions"].get(action)
        if not endpoint:
            lists.append({"kind": list_kind, "count": 0, "complete": False, "problem": "not in the panel"})
            continue
        found, entry = _hearing_pages(
            session, urljoin(panel_url or base_url, endpoint), action, max_pages=max_pages, portal=portal
        )
        lists.append({"kind": list_kind, **entry})
        if "problem" in entry:
            problems.append(f"the {list_kind} list: {entry['problem']}")
        items.extend(
            # ISO start/end (portal text in startText/endText for one cycle) before the budget is measured.
            dated({"kind": list_kind, **item, "date": _iso_date(item["start"])}, "start", "end")
            for item in found
        )
    return items, lists, problems


def _ordered(items, situation):
    """Upcoming soonest first, held and not_held latest first; undated last in every order."""
    with_date = sorted(
        (item for item in items if item["date"]),
        key=lambda item: item["start"] or item["date"],
        reverse=situation != "upcoming",
    )
    return with_date + [item for item in items if not item["date"]]


def _total(items, lists, complete, process_number):
    """``(items, total)``: the rows of ``process_number`` when given, and the count the lists vouch for, or None."""
    if process_number:
        items = [item for item in items if item["processNumber"] == process_number]
        return items, len(items) if complete else None
    counts = [entry.get("totalItems") for entry in lists if "problem" not in entry]
    return items, sum(counts) if counts and None not in counts else (len(items) if complete else None)


def _more(items, shown, lists, *, complete, problems, max_pages, offset):
    """The ``next`` of the answer: the offset past the budget, else a larger ``maxPages``; None when all was read."""
    pages = max((entry.get("totalPages") or 1 for entry in lists), default=1)
    if offset + len(shown) < len(items):
        return {"maxPages": max_pages, "offset": offset + len(shown)}
    if not complete and not problems and max_pages < min(pages, MAX_HEARING_PAGES):
        return {"maxPages": min(pages, MAX_HEARING_PAGES)}
    return None


def list_hearings(
    situation="upcoming",
    kind=None,
    process_number=None,
    *,
    max_pages=1,
    offset=0,
    session=None,
    panel_html=None,
    panel_url=None,
    portal,
):
    """The audiências of the panel's lists for ``situation`` (``HEARING_SITUATIONS``: upcoming, soonest first; held
    and not_held, latest first), both kinds (hearings and conciliation) unless ``kind`` names one.

    ``process_number`` keeps that process' rows. Each list follows its pager up to ``max_pages`` pages; an answer over
    the budget is cut and ``next`` carries the ``offset`` to read on. Only the panel's links and each list's own pager
    are requested, checked against that list's action.
    """
    portal = portals.eproc(portal).key
    lists_by_kind = _check_arguments(situation, kind, process_number, max_pages, offset)
    with session_context(session, panel_html, panel_url, portal=portal) as (session, panel_html, panel_url):
        panel = parse_panel(panel_html, portals.eproc(portal).base_url)
        items, lists, problems = _read_lists(
            session, panel, lists_by_kind, kind, panel_url=panel_url, max_pages=max_pages, portal=portal
        )
        complete = all(entry["complete"] for entry in lists)
        items, total = _total(_ordered(items, situation), lists, complete, process_number)
        shown = slice_budget(items, offset=offset, budget=BUDGET)
        more = _more(items, shown, lists, complete=complete, problems=problems, max_pages=max_pages, offset=offset)
        return _redact(
            listing(
                shown,
                key="audiencias",
                total=total,
                more=more,
                success=any("problem" not in entry for entry in lists),
                source="eproc",
                portal=portal,
                situation=situation,
                lists=lists,
                diagnostics=problems,
            )
        )
