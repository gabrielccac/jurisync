"""One process's detail page and its on-demand movements, in the first instance or (where the court has them) the
second instance and the Colégio Recursal."""

import urllib.parse

from jurisync import portals
from jurisync.connectors.esaj import common, dashboard, search
from jurisync.connectors.esaj.account import FIELD_LIMIT
from jurisync.core.responses import BUDGET, MARGIN, compact, slice_budget


def load_process(session, portal, number, instancia="1g", code=None, public=False):
    """The process detail of ``instancia`` ("1g", or one of the court's ``APPEALS``); ``code`` (the consultation's
    process code, e.g. a ``codigo`` of esaj_list_processes) picks the entry directly. The page must show ``number``.
    ``public``: a session without login, so the account panel is not asked first."""
    from jurisync.connectors.esaj import account

    number = common.process_number(number, portal)
    if code is not None and not (isinstance(code, str) and dashboard.PROCESS_CODE.fullmatch(code)):
        raise ValueError("processCode must be the consultation's process code (letters and digits)")
    available = account.consultations(common.adapter_for(portal))
    if instancia not in available:
        raise ValueError(f"instancia must be among {', '.join(available)} on this portal")
    if instancia == "1g":
        result = load_first_instance(session, portal, number, code, public)
    else:
        result = load_appeal(session, portal, number, available[instancia], code)
    return {"instancia": instancia, **result}


def load_first_instance(session, portal, number, code=None, public=False):
    from jurisync.connectors.esaj import parsers

    adapter = common.adapter_for(portal)
    detail_response = None
    source = "dashboard"
    link = None
    if code:
        link = portals.esaj(portal).url(f"{adapter.CONSULTATION}/show.do?processo.codigo={code}")
        source = "http"
    elif not public:
        # The panel resolves a number only once its task lists are loaded; reloading them pays off only where the
        # consultation answers with a CAPTCHA (TJMS). Elsewhere the plain consultation is the cheaper way in.
        data = dashboard.dashboard_process(session, portal, number, petitions=getattr(adapter, "CAPTCHA", False))
        link = data.get("urlCpo") if data else None
        if link and urllib.parse.urlsplit(link).path != f"/{adapter.CONSULTATION}/show.do":
            link = None  # only a second-instance entry (cposg): the first-instance consultation below finds the case
    if not link:
        response, source = search.consultation_search(session, portal, adapter, number)
        link, detail_response = search.detail_link(response, adapter.CONSULTATION)
        if link is None:
            # The plain search answered without a result (form page): retry with an HTTP-minted token.
            try:
                start = common.request(session, portal, "GET", f"{adapter.CONSULTATION}/open.do")
                response = search.token_search(session, portal, adapter, number, start)
                source = "http_token"
            except common.EsajBlocked as error:
                if error.reason == "rate_limited":
                    raise
                if parsers.not_found(response.content):
                    raise common.EsajBlocked(
                        "This e-SAJ has no process with this number (it may be on another system of the court)",
                        "not_found",
                    ) from None
                raise common.EsajBlocked("No unique process detail available to this account") from None
            link, detail_response = search.detail_link(response, adapter.CONSULTATION)
            if link is None:
                raise common.EsajBlocked("No unique process detail available to this account")
    config = portals.esaj(portal)
    common.require_portal_url(config, link)
    parts = urllib.parse.urlsplit(link)
    if parts.path != f"/{adapter.CONSULTATION}/show.do":
        raise common.EsajParseError("Unexpected process detail endpoint")
    response = detail_response or search.consult(
        session, portal, parts.path + ("?" + parts.query if parts.query else "")
    )
    if parsers.captcha(response.content):
        try:
            response = search.token_page(session, portal, link)
            source = "http_token"
        except common.EsajBlocked as error:
            if error.reason == "rate_limited":
                raise
            response = search.bridge_page(session, portal, link)
            source = "browser_bridge"
        if parsers.captcha(response.content):
            raise common.EsajBlocked("Consultation requires CAPTCHA", "captcha_required")
    result = detail(response.content, number)
    code = urllib.parse.parse_qs(parts.query).get("processo.codigo", [""])[0]
    if code and (adapter is common.ADAPTERS["tjsp-esaj"] or parsers.movements_on_demand(response.content)):
        movements, complete = paged_movements(session, portal, adapter.CONSULTATION, code)
        if movements:
            result["movements"] = movements
            if not complete:
                result["movementsTruncated"] = True
    if parsers.second_instance_link(response.content, adapter.CONSULTATION, number):
        result["segundaInstancia"] = "The page links this case in the second instance: instancia=2g reads it there."
    result["consultationSource"] = source
    return result


def detail(html, number):
    """The parsed detail page; a process under seal, whose page shows only the process-password dialog, is refused as
    such instead of as an unexpected page."""
    from jurisync.connectors.esaj import parsers

    try:
        return parsers.process(html, number)
    except common.EsajParseError:
        if parsers.secret_process(html):
            raise common.EsajBlocked(
                "The process is under seal (segredo de justiça): the portal shows only the process-password dialog, "
                "no cover, parties or movements. Only a lawyer of the case logged in, or the password the court's "
                "office gives the parties, opens it",
                "password_required",
            ) from None
        raise


def appeal_search_params(number):
    """The second-instance form's search by process number (``cbPesquisa=NUMPROC``)."""
    return {
        "conversationId": "",
        "paginaConsulta": "0",
        "cbPesquisa": "NUMPROC",
        "numeroDigitoAnoUnificado": number[:15],
        "foroNumeroUnificado": number[-4:],
        "dePesquisaNuUnificado": [number, "UNIFICADO"],
        "dePesquisa": "",
        "tipoNuProcesso": "UNIFICADO",
        "localPesquisa.cdLocal": "-1",
    }


def load_appeal(session, portal, number, application, code=None):
    """The second-instance (or Colégio Recursal) detail: by ``code``, or by number. A single match is answered with the
    detail page itself; several (an appeal and an interlocutory appeal share the number) list as ``alternatives`` and
    the first is read. Its movements come from ``carregarMovimentacoesAjax.do?cdProcesso=`` (not ``processo.codigo``).
    """
    from jurisync.connectors.esaj import account, parsers

    if code:
        response = search.consult(session, portal, f"{application}/show.do", params={"processo.codigo": code})
    else:
        response = search.consult(session, portal, f"{application}/search.do", params=appeal_search_params(number))
    if parsers.captcha(response.content):
        raise common.EsajBlocked("Consultation requires CAPTCHA", "captcha_required")
    alternatives = []
    if not account.is_detail(response, application):
        try:
            items, _total = parsers.process_listing(response.content, application)
        except common.EsajParseError:
            items = []
        items = [item for item in items if item["processNumber"] == number and item["codigo"]]
        if not items:
            raise common.EsajBlocked(
                f"The {application} consultation has no process with this number for this account", "not_found"
            )
        alternatives = [{"codigo": item["codigo"], "classe": item["classe"]} for item in items[1:]]
        response = search.consult(
            session, portal, f"{application}/show.do", params={"processo.codigo": items[0]["codigo"]}
        )
    result = detail(response.content, number)
    code = parsers.hidden_process_code(response.content)
    if code and dashboard.PROCESS_CODE.fullmatch(code):
        movements, complete = paged_movements(session, portal, application, code, parameter="cdProcesso")
        if movements:
            result["movements"] = movements
            if not complete:
                result["movementsTruncated"] = True
    if alternatives:
        result["alternatives"] = alternatives
    result["processCode"] = code or None
    result["consultationSource"] = "http"
    return result


# Pages of the on-demand movements list (TJSP serves 5 movements a page); a longer history is reported as truncated.
MAX_MOVEMENT_PAGES = 200


def paged_movements(session, portal, application, code, parameter="processo.codigo"):
    """``(movements, complete)``: every page of ``carregarMovimentacoesAjax.do``, as the page's "Mais" link reads them.

    The first answer holds the first page and an opaque cursor; each next page brings the cursor of the one after it,
    and the last brings none. The process page must have been opened in this session first. The second instance
    names the code ``cdProcesso`` and sends no cursor on the first call, as its page does.
    """
    from jurisync.connectors.esaj import parsers

    result, cursor = [], ""
    for _ in range(MAX_MOVEMENT_PAGES):
        params = {parameter: code}
        if cursor or parameter == "processo.codigo":
            params["cursor"] = cursor
        response = common.request(session, portal, "GET", f"{application}/carregarMovimentacoesAjax.do", params=params)
        if response.status_code != 200:
            return result, False
        try:
            page, cursor = parsers.movement_page(response.content)
        except common.EsajParseError:
            return result, False
        result.extend(page)
        if not cursor:
            return result, True
    return result, False


# Row lists of a process answer, in reading order: one stream paged by ``offset`` (``page``).
ROWS = (
    "parties",
    "movements",
    "peticoesDiversas",
    "incidentes",
    "apensos",
    "audiencias",
    "numerosPrimeiraInstancia",
    "composicaoJulgamento",
    "julgamentos",
)
# Room for returned, total and next, added after the rows are measured.
ENVELOPE_ROOM = 100


def page(answer, offset=0):
    """``answer`` (an esaj_get_process answer, login or public) within the answer budget, nothing left out silently.

    A text longer than ``account.FIELD_LIMIT`` is cut and its item says so in ``truncated`` (``{shown, total}``; a list
    inside the item whose texts were cut, such as a party's ``advogados``, as ``{shown, total, textFields}``; the
    cover's ``fields`` under the answer's own ``truncated.fields``). The rows of ``ROWS`` then form one stream in
    reading order (parties, movements, the page's sections): the rows from ``offset`` that fit stay, and the common
    list envelope says how to read the rest (``returned``, ``total`` of the rows read, null when the portal's
    movement pages were not read to the end, and ``next: {"offset": n}``). A row that alone outgrows the answer
    keeps the first items of its inner lists that fit, counted in its ``truncated``.
    """
    result = dict(answer)
    fields = result.get("fields")
    if isinstance(fields, dict):
        cut = {key: {"shown": FIELD_LIMIT, "total": len(value)} for key, value in fields.items() if _long(value)}
        if cut:
            result["fields"] = {key: _short(value) for key, value in fields.items()}
            result["truncated"] = {**(result.get("truncated") or {}), "fields": cut}
    rows = []
    for key in ROWS:
        if isinstance(result.get(key), list):
            rows.extend((key, _row(item)) for item in result[key])
            result[key] = []
    room = BUDGET - MARGIN - ENVELOPE_ROOM
    reserve = len(compact(result))
    items = [_fit_row(item, room - reserve) for _key, item in rows]
    shown = slice_budget(items, offset=offset, reserve=reserve + ENVELOPE_ROOM)
    for (key, _item), item in zip(rows[offset : offset + len(shown)], shown, strict=True):
        result[key].append(item)
    more = offset + len(shown) < len(rows)
    complete = not result.get("movementsTruncated")
    result.update(
        returned=len(shown),
        total=len(rows) if complete else None,
        next={"offset": offset + len(shown)} if more else None,
    )
    return result


def _long(value):
    return isinstance(value, str) and len(value) > FIELD_LIMIT


def _short(value):
    return value[:FIELD_LIMIT] if _long(value) else value


def _texts(value):
    """``(value with every long text cut, how many were cut)``, through nested dicts and lists."""
    if _long(value):
        return _short(value), 1
    if isinstance(value, dict):
        pairs = {key: _texts(item) for key, item in value.items()}
        return {key: pair[0] for key, pair in pairs.items()}, sum(pair[1] for pair in pairs.values())
    if isinstance(value, list):
        pairs = [_texts(item) for item in value]
        return [pair[0] for pair in pairs], sum(pair[1] for pair in pairs)
    return value, 0


def _row(item):
    """A row with its long texts cut, each cut said in ``truncated``."""
    if not isinstance(item, dict):
        return _texts(item)[0]
    row, cut = {}, dict(item.get("truncated") or {})
    for key, value in item.items():
        if key == "truncated":
            continue
        if _long(value):
            cut[key] = {"shown": FIELD_LIMIT, "total": len(value)}
            row[key] = _short(value)
            continue
        row[key], count = _texts(value)
        if count:
            size = len(value) if isinstance(value, list) else 1
            cut[key] = {"shown": size, "total": size, "textFields": count}
    if cut:
        row["truncated"] = cut
    return row


def _fit_row(row, room):
    """``row`` within ``room`` characters: its inner lists, largest first, keep the first items that fit; each list
    cut says ``{shown, total}`` in the row's ``truncated``."""
    if not isinstance(row, dict) or len(compact(row)) + 1 <= room:
        return row
    row = dict(row)
    cut = dict(row.get("truncated") or {})
    lists = sorted((key for key, value in row.items() if isinstance(value, list)), key=lambda k: -len(compact(row[k])))
    for key in lists:
        items, kept = row[key], []
        row[key] = kept
        cut[key] = {**cut.get(key, {}), "shown": 0, "total": len(items)}
        row["truncated"] = cut
        for item in items:
            kept.append(item)
            cut[key]["shown"] = len(kept)
            if len(compact(row)) + 1 > room:
                kept.pop()
                cut[key]["shown"] = len(kept)
                break
        if len(kept) == len(items) and "textFields" not in cut[key]:
            del cut[key]
        if len(compact(row)) + 1 <= room:
            break
    if not cut:
        row.pop("truncated", None)
    return row
