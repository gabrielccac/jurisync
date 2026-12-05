"""The account's processes: the consultations by the lawyer's OABs.

Neither the panel (tarefas-adv: tasks only) nor the account menu has a "my processes" list. The first-instance
consultation searches by OAB (``cbPesquisa=NUMOAB``) and lists every case where that OAB is registered, 25 a page
(``trocarPagina.do?paginaConsulta=N``); a row with "Incidentes e recursos" loads its children on demand
(``obterProcessosFilhos.do``). Where the court has them (``adapter.APPEALS``), the second-instance and Colégio Recursal
consultations take the same search with ``dePesquisa``. The account's OABs come from ``esaj/api/auth/session`` or,
on the older TJAM portal, from the CAS account menu. The consultations open no intimação or document.
"""

import hashlib
import re
import time
import urllib.parse

from jurisync import portals
from jurisync.connectors.esaj import common, search
from jurisync.core.errors import InputError
from jurisync.core.responses import BUDGET, MARGIN, compact, listing

MAX_LIST_PAGES = 40
PAGE_SIZE = 25  # rows of a consultation page


LIST_PAUSE = 1  # seconds between pages: TJSP refuses consultations asked less than about a second apart


# An OAB search that found nothing is not repeated for this long in the same login (most of a lawyer's OABs are of
# other states and find nothing in this court: 22 of 24 on TJSP, every run). refresh=True searches them all again.
EMPTY_TTL = 6 * 3600


def account_oabs(session, portal):
    """The OABs of the logged-in lawyer, as the consultation takes them (``"123456MG"``)."""
    response = common.request(session, portal, "GET", "esaj/api/auth/session")
    if response.status_code == 404:
        if portal == "tjam-esaj":
            return tjam_account_oabs(session, portal)
        raise common.EsajBlocked(
            "This e-SAJ (the older portal) has no account API with the lawyer's OABs, so it cannot list the "
            "account's processes",
            "not_supported",
        )
    value = common.json_response(response)
    if not isinstance(value, dict) or not value.get("usuarioLogado"):
        raise common.EsajSessionExpired("e-SAJ session expired")
    oabs = []
    for item in value.get("oabs") or []:
        oab = re.sub(r"[^0-9A-Za-z]", "", str(item.get("stringOab") or "")) if isinstance(item, dict) else ""
        if oab and oab not in [known["oab"] for known in oabs]:
            oabs.append({"oab": oab, "regular": item.get("regular")})
    return oabs


def tjam_account_oabs(session, portal):
    """Read the account menu's OABs from the legacy CAS identification JSON."""
    response = common.request(
        session,
        portal,
        "GET",
        "sajcas/conteudoIdentificacaoJson",
        params={"retorno": portals.esaj(portal).url("cposgcr/open.do")},
    )
    value = common.json_response(response)
    if not isinstance(value, dict) or value.get("usuarioLogado") is not True:
        raise common.EsajSessionExpired("e-SAJ session expired")
    entries = value.get("oabsUsuario")
    if not isinstance(entries, list):
        raise common.EsajParseError("e-SAJ CAS identification did not return the account's OABs")
    oabs = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        number = str(entry.get("numero", "")).strip().upper()
        state = str(entry.get("uf", "")).strip().upper()
        if re.fullmatch(r"[0-9]+[A-Z]*", number) and re.fullmatch(r"[A-Z]{2}", state):
            oab = number + state
            oabs.setdefault(oab, {"oab": oab, "regular": entry.get("situacao") == 1})
    return list(oabs.values())


def oab_params(oab, kind="NUMOAB"):
    """The first-instance form's search by ``kind`` (``cbPesquisa``: NUMOAB, NMPARTE, DOCPARTE...)."""
    return {
        "conversationId": "",
        "cbPesquisa": kind,
        "dadosConsulta.valorConsulta": oab,
        "dadosConsulta.tipoNuProcesso": "UNIFICADO",
        "cdForo": "-1",
    }


def appeal_params(oab, kind="NUMOAB"):
    """The second-instance (and Colégio Recursal) form: the term goes in ``dePesquisa``."""
    return {
        "conversationId": "",
        "paginaConsulta": "0",
        "cbPesquisa": kind,
        "dePesquisa": oab,
        "tipoNuProcesso": "UNIFICADO",
        "localPesquisa.cdLocal": "-1",
    }


def consultations(adapter):
    """``{instancia: application}`` of the consultations by OAB this court serves."""
    return {"1g": adapter.CONSULTATION, **getattr(adapter, "APPEALS", {})}


def detail_item(response, application):
    """The one process a search answered with its detail page instead of a list (a single match)."""
    from jurisync.connectors.esaj import parsers

    query = urllib.parse.parse_qs(urllib.parse.urlsplit(response.url).query)
    page = parsers.soup(response.content)
    shown = page.select_one("#numeroProcesso, #nuProcessoUnificadoFormatado")
    number = parsers.CNJ.search(shown.get_text(" ", strip=True)) if shown else None
    if number is None:
        raise common.EsajParseError(f"e-SAJ {application} answered a detail page without a process number")
    detail = parsers.process(response.content, number.group(0))
    fields = detail["fields"]
    return {
        "processNumber": number.group(0),
        # The second instance answers a single match at search.do itself; its code is the page's hidden cdProcesso.
        "codigo": query.get("processo.codigo", [None])[0] or parsers.hidden_process_code(response.content) or None,
        "foro": query.get("processo.foro", [None])[0],
        "partes": [{key: value for key, value in item.items() if key != "advogados"} for item in detail["parties"]],
        "parte": None,
        "classe": fields.get("classeProcesso"),
        "assunto": fields.get("assuntoProcesso"),
        "recebidoEm": None,
        "local": fields.get("varaProcesso") or fields.get("orgaoJulgadorProcesso") or fields.get("foroProcesso"),
    }


def is_detail(response, application):
    from jurisync.connectors.esaj import parsers

    path = urllib.parse.urlsplit(response.url).path
    if path.endswith(f"/{application}/show.do"):
        return True
    page = parsers.soup(response.content)
    return page.find(id="listagemDeProcessos") is None and page.select_one("#numeroProcesso") is not None


def oab_page(session, portal, adapter, oab, page, application=None):
    """``(items, total)`` of one page of the consultation by ``oab``; a CAPTCHA is answered with a minted token.
    ``application`` defaults to the first-instance consultation."""
    return oab_answer(session, portal, adapter, oab, page, application)[:2]


def oab_answer(session, portal, adapter, oab, page, application=None, kind="NUMOAB", refuse_broad=False):
    """``oab_page`` with the page's response too (its rows link the incidents loaded on demand). ``kind`` searches the
    term by another key of the same form (``SEARCH_KEYS``). ``refuse_broad`` (the public search) refuses a term the
    portal finds too many processes for; without it (esaj_list_processes) that answer is treated like any page the
    consultation did not understand, as before."""
    from jurisync.connectors.esaj import parsers

    application = application or adapter.CONSULTATION
    first = application == adapter.CONSULTATION
    path = f"{application}/search.do" if page == 1 else f"{application}/trocarPagina.do"
    params = oab_params(oab, kind) if first else appeal_params(oab, kind)
    if page > 1:
        params = params | {"paginaConsulta": str(page)}

    def understood(response):
        if refuse_broad and parsers.too_many(response.content):
            raise ValueError("The portal found too many processes for this term: refine it (a fuller name or number)")
        if parsers.captcha(response.content):
            return None
        if is_detail(response, application):
            return [detail_item(response, application)], 1, response
        try:
            return (*parsers.process_listing(response.content, application), response)
        except common.EsajParseError:
            return None  # the search form again: the portal wants the token its page sends

    # Only the first-instance consultation of a CAPTCHA court (TJMS's cpopg5) asks for the token; its cposg5 does not.
    if not first or not getattr(adapter, "CAPTCHA", False):
        answer = understood(search.consult(session, portal, path, params=params))
        if answer is not None:
            return answer
    start = common.request(session, portal, "GET", f"{application}/open.do")
    tokens = search.token_fields(session, portal, application, start)
    answer = understood(search.consult(session, portal, path, params=params | tokens))
    if answer is None:
        raise common.EsajBlocked("The consultation by OAB answered with a CAPTCHA", "captcha_required")
    return answer


def incident_children(session, portal, application, oab, page_html):
    """The children ("Incidentes e recursos") of every row of a first-instance page that has them, as the page's own
    script loads them; each child carries ``pai`` (the parent's code). A failed load is counted, not raised."""
    from jurisync.connectors.esaj import parsers

    children, failed = [], 0
    headers = {"X-CSRF-Token": token} if (token := parsers.csrf_token(page_html)) else {}
    for code, foro in parsers.incident_parents(page_html):
        time.sleep(LIST_PAUSE)
        params = oab_params(oab) | {"cdProcessoMaster": code, "cdForoProcesso": foro}
        try:
            response = search.consult(
                session, portal, f"{application}/obterProcessosFilhos.do", params=params, headers=headers
            )
        except common.EsajBlocked as error:
            if error.reason == "rate_limited":
                raise
            failed += 1
            continue
        if response.status_code != 200:
            failed += 1
            continue
        children.extend({**child, "pai": code} for child in parsers.incident_children(response.content, application))
    return children, failed


def empty_cache(session):
    """``{(portal, instancia, oab): time}`` of the searches that found nothing in this login."""
    cache = getattr(session, "jurisync_empty_oabs", None)
    if cache is None:
        cache = {}
        try:
            session.jurisync_empty_oabs = cache
        except AttributeError:
            pass  # a session that takes no attributes keeps no cache
    return cache


def search_oab(session, portal, adapter, instancia, application, account, max_pages):
    """``(found, summary)`` of every page of one OAB in one consultation, plus the incidents of the first instance."""
    oab, page, total, found, children_failed = account["oab"], 1, None, [], 0
    while True:
        time.sleep(LIST_PAUSE)
        items, count, response = oab_answer(session, portal, adapter, oab, page, application)
        total = count if total is None else total
        known = {(item["codigo"], item["processNumber"]) for item in found}
        fresh = [item for item in items if (item["codigo"], item["processNumber"]) not in known]
        found.extend(fresh)
        if instancia == "1g" and fresh:
            children, failed = incident_children(session, portal, application, oab, response.content)
            children_failed += failed
            found.extend(child for child in children if (child["codigo"], child["processNumber"]) not in known)
        if not fresh or total is None or len(found) >= total or page >= max_pages:
            break
        page += 1
    listed = [item for item in found if "pai" not in item]
    summary = {
        "oab": oab,
        "regular": account["regular"],
        "instancia": instancia,
        "total": total,
        "returned": len(listed),
        "pages": page,
        "complete": total is not None and len(listed) >= total,
    }
    if instancia == "1g":
        summary["incidentes"] = len(found) - len(listed)
        if children_failed:
            summary["incidentesNotLoaded"] = children_failed
    return found, summary


def list_processes(session, portal, max_pages=10, instancias=None, refresh=False):
    """The account's processes: the consultation by each of the lawyer's OABs in each instance the court serves (all
    pages up to ``max_pages`` per OAB), merged per instance (a case found by two OABs is listed once, with both).

    A search that found nothing in this login is skipped for ``EMPTY_TTL`` unless ``refresh``; its summary says so.
    """
    if not isinstance(max_pages, int) or isinstance(max_pages, bool) or not 1 <= max_pages <= MAX_LIST_PAGES:
        raise ValueError(f"maxPages must be between 1 and {MAX_LIST_PAGES}")
    adapter = common.adapter_for(portal)
    available = consultations(adapter)
    wanted = list(instancias or available)
    if not set(wanted) <= set(available):
        raise ValueError(f"instancias must be among {', '.join(available)} on this portal")
    cache = empty_cache(session)
    merged, searches = {}, []
    oabs = account_oabs(session, portal)
    for instancia in wanted:
        application = available[instancia]
        for account in oabs:
            key = (portal, instancia, account["oab"])
            when = cache.get(key)
            if when is not None and not refresh and time.monotonic() - when < EMPTY_TTL:
                searches.append(
                    {
                        "oab": account["oab"],
                        "regular": account["regular"],
                        "instancia": instancia,
                        "total": 0,
                        "returned": 0,
                        "pages": 0,
                        "complete": True,
                        "skipped": f"found nothing {int((time.monotonic() - when) // 60)} min ago in this login",
                    }
                )
                continue
            found, summary = search_oab(session, portal, adapter, instancia, application, account, max_pages)
            searches.append(summary)
            if summary["total"] == 0 and not found:
                cache[key] = time.monotonic()
            else:
                cache.pop(key, None)
            for item in found:
                merge = (instancia, item["codigo"] or item["processNumber"])
                merged.setdefault(merge, {**item, "instancia": instancia, "oabs": []})["oabs"].append(account["oab"])
    return listing(
        list(merged.values()),
        more=more_pages(searches, max_pages),
        instancias={instancia: available[instancia] for instancia in wanted},
        consultation=adapter.CONSULTATION,
        oabs=searches,
        # The old total (the items returned) for one cycle, as Tucujuris' count; total is the portal's count (null here).
        count=len(merged),
        complete=bool(searches) and all(search["complete"] for search in searches),
    )


def more_pages(searches, max_pages):
    """``{"maxPages": N}`` that reads every search cut by ``max_pages`` to its end (up to ``MAX_LIST_PAGES``), or None
    when none was cut or the cap was already asked. A search cut for another reason (a page that repeated the last one)
    is not helped by more pages."""
    needed = [
        -(-search["total"] // PAGE_SIZE)
        for search in searches
        if not search["complete"] and search["total"] is not None and search["pages"] >= max_pages
    ]
    pages = min(max(needed, default=0), MAX_LIST_PAGES)
    return {"maxPages": pages} if pages > max_pages else None


# The consultation form's search keys (``cbPesquisa``) by the names esaj_search_processes takes. The last three are
# only in the first instance's form (TJSP, seen live on 2026-12-01).
SEARCH_KEYS = {
    "parte": "NMPARTE",
    "documento": "DOCPARTE",
    "advogado": "NMADVOGADO",
    "oab": "NUMOAB",
    "precatoria": "PRECATORIA",
    "delegacia": "DOCDELEG",
    "cda": "NUMCDA",
}
FIRST_INSTANCE_KEYS = ("precatoria", "delegacia", "cda")


FIELD_LIMIT = 2_000  # characters a text field of a search row keeps; a longer one is cut and counted in ``truncated``


def search_row(item):
    """A consultation row in the common party shape: ``parties`` instead of the ``partes``/``parte`` pair that
    esaj_list_processes keeps for its older readers. A text longer than ``FIELD_LIMIT`` (a party's name too) is cut.
    ``truncated`` sums the cuts up in a size that does not grow with them: a row field cut as ``{shown, total}`` (the
    row has a fixed few), and ``parties`` as ``{shown, total, textFields}`` (the party texts cut), so no single row
    outgrows the answer."""
    row, cut, party_cuts = {}, {}, 0

    def short(value):
        if isinstance(value, str) and len(value) > FIELD_LIMIT:
            return value[:FIELD_LIMIT]
        return value

    for key, value in item.items():
        if key == "partes":
            parties = []
            for party in value or []:
                if isinstance(party, dict):
                    party_cuts += sum(isinstance(text, str) and len(text) > FIELD_LIMIT for text in party.values())
                    party = {name: short(text) for name, text in party.items()}
                parties.append(party)
            row["parties"] = parties
        elif key != "parte":
            if isinstance(value, str) and len(value) > FIELD_LIMIT:
                cut[key] = {"shown": FIELD_LIMIT, "total": len(value)}
            row[key] = short(value)
    if party_cuts:
        total = len(row.get("parties") or [])
        cut["parties"] = {"shown": total, "total": total, "textFields": party_cuts}
    if cut:
        row["truncated"] = cut
    return row


def fit_row(row, room):
    """``row`` within ``room`` characters: a row whose parties alone outgrow it keeps the first parties that fit and
    says how many in ``truncated.parties``."""
    parties = row.get("parties")
    if len(compact(row)) + 1 <= room or not isinstance(parties, list):
        return row
    truncated = dict(row.get("truncated") or {})
    summary = {"shown": 0, "total": len(parties)} | {
        key: value for key, value in (truncated.get("parties") or {}).items() if key == "textFields"
    }
    kept_parties = []
    kept = dict(row, parties=kept_parties, truncated=truncated | {"parties": summary})
    for party in parties:
        kept_parties.append(party)
        summary["shown"] += 1
        if len(compact(kept)) + 1 > room:
            kept_parties.pop()
            summary["shown"] -= 1
            break
    return kept


def row_key(item):
    return (item["codigo"], item["processNumber"])


CHECK_LENGTH = 12


def results_changed():
    return InputError(
        "The portal's results changed since the call that gave next (a process left or came in before it): going "
        "on would skip or repeat a process",
        code="results_changed",
        next_step="refaça a busca do início, sem page, offset e check.",
    )


def walked_check(by, term, instancia, keys):
    """``next.check``: a short print (SHA-256, 12 hex) of the search and of the rows the portal listed up to the place
    ``next`` points to, so the next call can tell the list did not change before it."""
    text = "\n".join([by, instancia, term, *(f"{codigo}|{number}" for codigo, number in keys)])
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:CHECK_LENGTH]


def search_processes(session, portal, by, term, instancia="1g", max_pages=1, page=1, offset=0, check=None):
    """The consultation's search by ``by`` (a ``SEARCH_KEYS`` name) in one instance, from row ``offset`` of ``page``
    on, up to ``max_pages`` pages and only the rows that fit the answer budget: the rows esaj_list_processes gives
    (with ``parties``), without the incidents a row loads on demand. Every row is measured before it goes in, so a
    page that does not fit whole is cut by rows; ``next`` is ``{"page": n, "offset": k, "check": h}``, the first row
    not given, so the next call goes on with exactly the rows left (none lost, none repeated). ``check`` prints the
    rows listed before that place (``walked_check``): when the portal's list changed in between, the call fails with
    ``results_changed`` instead of skipping or repeating a process. It needs no login."""
    if by not in SEARCH_KEYS:
        raise ValueError(f"searchBy must be one of {', '.join(SEARCH_KEYS)}")
    term = " ".join(str(term or "").split())
    if by == "oab":
        term = re.sub(r"[^0-9A-Za-z]", "", term).upper()
    if not 3 <= len(term) <= 200:
        raise ValueError("term must have 3 to 200 characters")
    if not isinstance(max_pages, int) or isinstance(max_pages, bool) or not 1 <= max_pages <= MAX_LIST_PAGES:
        raise ValueError(f"maxPages must be between 1 and {MAX_LIST_PAGES}")
    if not isinstance(page, int) or isinstance(page, bool) or not 1 <= page <= MAX_LIST_PAGES:
        raise ValueError(f"page must be between 1 and {MAX_LIST_PAGES}")
    if not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset < PAGE_SIZE:
        raise ValueError(f"offset must be between 0 and {PAGE_SIZE - 1}")
    resuming = page > 1 or offset > 0
    if resuming and not (isinstance(check, str) and re.fullmatch(rf"[0-9a-f]{{{CHECK_LENGTH}}}", check)):
        raise InputError("page and offset go on a search only with the check of the same next", code="invalid_input")
    adapter = common.adapter_for(portal)
    available = consultations(adapter)
    if instancia not in available:
        raise ValueError(f"instancia must be among {', '.join(available)} on this portal")
    if by in FIRST_INSTANCE_KEYS and instancia != "1g":
        raise ValueError(f"searchBy {by} exists only in the first instance (instancia 1g)")
    application = available[instancia]
    room = BUDGET - MARGIN
    first, total, found, used, largest, more = page, None, [], 0, 0, None

    def read(number):
        nonlocal total
        items, count, _response = oab_answer(
            session, portal, adapter, term, number, application, SEARCH_KEYS[by], refuse_broad=True
        )
        if total is not None and count is not None and count != total:
            raise results_changed()
        if total is None:
            total = count
        if (
            number > 1
            and total is not None
            and (number - 1) * PAGE_SIZE < total
            and (number - 1) * PAGE_SIZE + len(items) > total
        ):
            raise results_changed()
        return items

    # A row is the portal's repeat (given once) when its process is on any page before it or earlier on its own page.
    # A call that starts after page 1 reads the pages before it again to know which processes they gave, so next
    # carries only the place to go on (no client data) and a search walked through next gives the same rows, in the
    # same order, as one read with more pages.
    # Every row listed so far, in the portal's order, for next.check.
    seen, walked = set(), []
    for earlier in range(1, page):
        items = read(earlier)
        if not items and (total is None or (earlier - 1) * PAGE_SIZE < total):
            raise results_changed()
        seen.update(row_key(item) for item in items)
        walked.extend(row_key(item) for item in items)
        time.sleep(LIST_PAUSE)
    while True:
        items = read(page)
        if resuming and page == first:
            before = walked + [row_key(item) for item in items[:offset]]
            if len(items) < offset or walked_check(by, term, instancia, before) != check:
                raise results_changed()
        if not items and ((resuming and page == first) or (total is not None and (page - 1) * PAGE_SIZE < total)):
            raise results_changed()
        size, index = 0, 0
        while index < len(items):
            key = row_key(items[index])
            if index >= offset and key not in seen:
                row = fit_row(search_row(items[index]), room)
                length = len(compact(row)) + 1
                # Measured before it goes in; at least one row per answer, so next always moves on.
                if found and used + length > room:
                    break
                found.append(row)
                used, size = used + length, size + length
            seen.add(key)
            walked.append(key)
            index += 1
        if index < len(items):
            more = {"page": page, "offset": index, "check": walked_check(by, term, instancia, walked)}
            break
        largest = max(largest, size)
        # Only the portal's end (an empty page, or its count reached) ends the search, never a page whose rows were
        # all given before: the pages after it may still bring new processes.
        ended = not items or total is None or (page - 1) * PAGE_SIZE + len(items) >= total
        if ended or page >= MAX_LIST_PAGES:
            break
        if page - first + 1 >= max_pages or used + largest > room:
            # Not read: a page as large as the largest so far would not fit; the next call starts there.
            more = {"page": page + 1, "offset": 0, "check": walked_check(by, term, instancia, walked)}
            break
        page, offset = page + 1, 0
        time.sleep(LIST_PAUSE)
    return listing(found, total=total, more=more, instancia=instancia, consultation=application)
