"""One process's detail page and its on-demand movements, in the first instance or (where the court has them) the
second instance and the Colégio Recursal."""

import re
import urllib.parse
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from time import monotonic
from typing import Any

from curl_cffi.requests.exceptions import RequestException

from jurisync import portals
from jurisync.connectors.esaj import account, common, dashboard, search
from jurisync.connectors.esaj.account import CHECK_LENGTH, FIELD_LIMIT
from jurisync.core.errors import InputError
from jurisync.core.http import TIMEOUT
from jurisync.core.responses import BUDGET, MARGIN, compact


def load_process(session, portal, number, instancia="1g", code=None, public=False, *, defer_movements=False):
    """The process detail of ``instancia`` ("1g", or one of the court's ``APPEALS``); ``code`` (the consultation's
    process code, e.g. a ``codigo`` of esaj_list_processes) picks the entry directly. The page must show ``number``.
    ``public``: a session without login, so the account panel is not asked first."""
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
    if not defer_movements and (read := result.pop("_loadMovements", None)):
        load_movements(result, read)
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
        result["_loadMovements"] = partial(
            paged_movements, session, portal, adapter.CONSULTATION, {"processo.codigo": code}
        )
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
    the first is read. On-demand movements use ``carregarMovimentacoesAjax.do?cdProcesso=``.
    """
    from jurisync.connectors.esaj import parsers

    if code:
        response = search.consult(session, portal, f"{application}/show.do", params={"processo.codigo": code})
    else:
        response = search.consult(session, portal, f"{application}/search.do", params=appeal_search_params(number))
    if parsers.captcha(response.content):
        raise common.EsajBlocked("Consultation requires CAPTCHA", "captcha_required")
    alternatives = []
    if not account.is_detail(response, application):
        try:
            items, _total = parsers.process_listing(response.content, application, full_class=True)
        except common.EsajParseError:
            items = []
        items = [
            item
            for item in items
            if item["processNumber"] == number and dashboard.PROCESS_CODE.fullmatch(item["codigo"] or "")
        ]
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
    if not dashboard.PROCESS_CODE.fullmatch(code):
        code = None
    # The legacy TJAM detail does not use the movements AJAX endpoint (HTTP 400).
    if code and (portal != "tjam-esaj" or parsers.movements_on_demand(response.content)):
        result["_loadMovements"] = partial(paged_movements, session, portal, application, {"cdProcesso": code})
    if alternatives:
        result["alternatives"] = alternatives
    result["processCode"] = code or None
    result["consultationSource"] = "http"
    return result


# The TJSP first-instance fixtures show five movements per AJAX page, or about 2,000 movements at this cap.
MAX_MOVEMENT_PAGES = 400
MAX_MOVEMENT_SECONDS = 90  # Wall-clock budget for AJAX pagination, including time spent before and between attempts.
MOVEMENTS_WARNING = (
    "Leitura incompleta das movimentações. Refaça a consulta do início para tentar ler o histórico completo."
)
MOVEMENTS_CYCLE_WARNING = (
    "O portal repetiu uma página do histórico de movimentações. Consulte o restante no portal ou nos autos."
)
MOVEMENTS_LIMIT_WARNING = (
    "A leitura das movimentações atingiu o limite de tempo ou de páginas. Consulte o restante no portal "
    "ou nos autos do processo."
)


class MovementBudget:
    def __init__(self):
        self.pages_left = MAX_MOVEMENT_PAGES
        self.deadline = monotonic() + MAX_MOVEMENT_SECONDS


@dataclass
class MovementHistory:
    rows: list[dict[str, Any]]
    complete: bool = False
    warning: str | None = None


def load_movements(answer, read, enough=None, *, budget=None):
    history = read(enough=enough, budget=budget)
    if history.complete or history.rows or history.warning == MOVEMENTS_LIMIT_WARNING:
        answer["movements"] = history.rows
    if history.warning:
        answer["movementsTruncated"] = True
        answer["movementsAviso"] = history.warning
    return history


def movement_answer(session, portal, application, params, cursor, *, timeout):
    from jurisync.connectors.esaj import parsers

    if cursor or "processo.codigo" in params:
        params = {**params, "cursor": cursor}
    try:
        response = common.request(
            session, portal, "GET", f"{application}/carregarMovimentacoesAjax.do", params=params, timeout=timeout
        )
        if response.status_code == 200:
            return parsers.movement_page(response.content)
    except (common.EsajParseError, common.EsajBlocked, RequestException):
        return None
    return None


def paged_movements(session, portal, application, params, *, enough=None, budget=None):
    """Read from the start until the end, the response is full, or the portal cannot be followed further."""
    budget = budget or MovementBudget()
    movements, seen_cursors, seen_pages = [], set(), set()
    cursor = ""
    while budget.pages_left and (time_left := budget.deadline - monotonic()) >= 0.001:
        seen_cursors.add(cursor)
        # A 401 still costs a request, even when the pool restarts the read with a fresh login.
        budget.pages_left -= 1
        received = movement_answer(session, portal, application, params, cursor, timeout=min(TIMEOUT, time_left))
        if received is None:
            if monotonic() >= budget.deadline:
                break
            return MovementHistory(movements, warning=MOVEMENTS_WARNING)
        rows, cursor = received
        signature = sha256(compact(rows).encode("utf-8")).digest()
        if signature in seen_pages:
            return MovementHistory(movements, warning=MOVEMENTS_CYCLE_WARNING)
        seen_pages.add(signature)
        movements.extend(rows)
        if monotonic() >= budget.deadline:
            break
        if not cursor:
            return MovementHistory(movements, complete=True)
        if cursor in seen_cursors:
            return MovementHistory(movements, warning=MOVEMENTS_CYCLE_WARNING)
        if budget.pages_left and enough is not None and enough(rows) and monotonic() < budget.deadline:
            return MovementHistory(movements)
    return MovementHistory(movements, warning=MOVEMENTS_LIMIT_WARNING)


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
    "tags",
    "alternatives",
)


def validate_continuation(offset, check):
    if type(offset) is not int or offset < 0:
        raise InputError("offset must be a non-negative integer")
    if (offset or check is not None) and not (
        offset and isinstance(check, str) and re.fullmatch(rf"[0-9a-f]{{{CHECK_LENGTH}}}", check)
    ):
        raise InputError("Use offset and check from the same next")


def page(answer, scope, offset, check, *, budget):
    """Fit the final answer and verify the rows before the offset against the previous call."""
    result = dict(answer)
    read_movements = result.pop("_loadMovements", None)
    fields = result.get("fields")
    if isinstance(fields, dict):
        fields = _fit_row(_row(fields), BUDGET // 2)
        cut = fields.pop("truncated", None)
        result["fields"] = fields
        if cut:
            result["truncated"] = {"fields": cut}
    for key in ROWS:
        if isinstance(result.get(key), list):
            result[key] = []
    result.update(returned=0, total=None, next=None)
    room = BUDGET - MARGIN - len(compact(result))

    partial_history = False
    unverified_sample = 0
    if read_movements:
        scanned, size = 0, 0

        def enough(batch):
            nonlocal scanned, size
            for item in batch:
                if scanned >= offset:
                    size += len(compact(_fit_row(_row(item), room))) + 1
                scanned += 1
                if size > room:
                    return True
            return False

        partial_history = True
        if not enough(answer["parties"]) or monotonic() >= budget.deadline:
            result["movements"] = answer["movements"]
            history = load_movements(result, read_movements, enough, budget=budget)
            answer = {**answer, "movements": result["movements"]}
            result["movements"] = []
            partial_history = not history.complete
            if history.warning == MOVEMENTS_WARNING and not history.rows:
                unverified_sample = len(answer["movements"])

    incomplete = result.get("movementsTruncated")
    keys = ("parties", "movements") if partial_history or incomplete else ROWS
    rows = [(key, item) for key in keys if isinstance(answer.get(key), list) for item in answer[key]]

    digest = sha256(f"process\n\n{compact(scope)}".encode())

    def extend_prefix(entries):
        for key, item in entries:
            digest.update(f"\n{key}|{compact(item)}".encode())
        return digest.hexdigest()[:CHECK_LENGTH]

    unavailable = result.get("movementsAviso") in (MOVEMENTS_WARNING, MOVEMENTS_LIMIT_WARNING)
    unverified = unavailable and offset > len(rows) - unverified_sample
    if unverified:
        rows = []
    elif check and (offset > len(rows) or extend_prefix(rows[:offset]) != check):
        raise InputError(
            "The portal's results changed or could not be confirmed up to next: going on could skip or repeat rows",
            code="results_changed",
            next_step="refaça a consulta do início, sem os argumentos de next.",
        )

    if not partial_history and not incomplete:
        result["total"] = len(rows)
    used, returned = 0, 0
    for key, value in rows[offset:]:
        item = _fit_row(_row({"text": value} if key == "tags" else value), room)
        used += len(compact(item)) + 1
        if returned and used > room:
            break
        if key == "tags":
            if cut := item.get("truncated"):
                result.setdefault("truncated", {}).setdefault("tags", []).append(
                    {"index": len(result[key]), **cut["text"]}
                )
            item = item["text"]
        result[key].append(item)
        returned += 1
    result["returned"] = returned
    end = offset + returned
    if returned and not incomplete and (end < len(rows) or partial_history):
        result["next"] = {"offset": end, "check": extend_prefix(rows[offset:end])}
    assert len(compact(result)) <= BUDGET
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
    if len(compact(row)) + 1 <= room:
        return row

    # Section columns come from the portal's headings, so even the keys can exceed the budget.
    kept = {"truncated": {"fields": {"shown": 0, "total": len(row) - ("truncated" in row)}}}
    kept_cut = kept["truncated"]
    for key, value in row.items():
        if key == "truncated":
            continue
        kept[key] = value
        if key in cut and key != "fields":
            kept_cut[key] = cut[key]
        kept_cut["fields"]["shown"] += 1
        if len(compact(kept)) + 1 > room:
            del kept[key]
            if key != "fields":
                kept_cut.pop(key, None)
            kept_cut["fields"]["shown"] -= 1
    return kept
