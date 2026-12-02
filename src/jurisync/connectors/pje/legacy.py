"""PJe 1.x (TRF5's pje.trf5.jus.br): the lawyer panel (Acervo and Intimações tabs), its Acervo listing and the
process search.

This PJe is an older Seam/RichFaces app than the other PJe portals: its panel has no Expedientes buckets but tabs
(Acervo, Intimações, Intimações de RPV/PRC, Intimações de Pauta de Julgamento) whose buckets are toggle panels
headed "Label - N", and its search form is ``consultarProcessoForm``. Everything here only reads: switching a tab or
expanding a bucket is a view change on the server-side session, it never takes ciência (that is the "Confirmar"
button of a row, which is not touched).
"""

import re
from datetime import date
from typing import cast

from bs4 import BeautifulSoup

from jurisync import portals
from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.parsers import response_html
from jurisync.core import cnj
from jurisync.core.responses import BUDGET, compact, slice_budget

PANEL_PATH = "Painel/painel_usuario/advogado.seam"
SEARCH_FORM = "consultarProcessoForm"
LEGACY_TIMEOUT = 100  # the Pauta tab alone took more than 30 s once
FOUND = re.compile(r"Foram encontrados:\s*(\d+)\s+resultados?", re.I)
HEADER = re.compile(r"^[«»\s]*(?P<label>.+?)\s+-\s+(?P<count>\d+)$")
DETAIL_LINK = re.compile(r"listProcessoCompletoAdvogado\.seam\?id=(\d+)&(?:amp;)?ca=([0-9a-fA-F]{32,})")
PROCESS_RE = cnj.WORD
ACERVO = "Acervo"
ACERVO_GRID = "formProcessoTrfInicialAdvogado:processoTrfInicialAdvogadoList"
DATE = re.compile(r"(\d{2})/(\d{2})/(\d{4})")
DEFAULT_BUCKET = "Intimações / Pendentes"


def _soup(html):
    return BeautifulSoup(html, "html.parser")


def parse_found_counts(html):
    """The "Foram encontrados: N resultados" totals of a page, in page order."""
    return [int(n) for n in FOUND.findall(_soup(html).get_text(" "))]


def parse_tabs(html):
    """The panel's top tabs as (tab id, label, form id), Acervo included."""
    tabs = []
    for cell in _soup(html).select("td.rich-tab-header"):
        ident = cast(str, cell.get("id", ""))
        form = cell.find_parent("form")
        if ident.startswith("tabProcAdv") and ident.endswith("_lbl") and form is not None:
            tabs.append((ident[: -len("_lbl")], " ".join(cell.get_text().split()), form.get("id")))
    return tabs


def parse_buckets(html):
    """The toggle-panel buckets of an Intimações tab: (toggle id, label, count)."""
    buckets = []
    for header in _soup(html).select("div.rich-stglpanel-header"):
        ident = cast(str, header.get("id", ""))
        match = HEADER.match(" ".join(header.get_text(" ").split()))
        if ident.endswith("_header") and match:
            buckets.append((ident[: -len("_header")], match.group("label"), int(match.group("count"))))
    return buckets


def parse_grid(html):
    """Rows of the grid whose header has a "Processo" column, keyed by header name; plus the grid's own total."""
    soup = _soup(html)
    for table in soup.find_all("table", class_="rich-table"):
        heads = [" ".join(th.get_text(" ").split()) for th in table.find_all("th")]
        if "Processo" not in heads:
            continue
        rows = []
        for row in table.select("tbody > tr"):
            cells = row.find_all("td", recursive=False)
            values = [" ".join(cell.get_text(" ").split()) for cell in cells]
            number = PROCESS_RE.search(" ".join(values))
            if not number:
                continue
            columns = {head: values[i] for i, head in enumerate(heads) if head and i < len(values) and values[i]}
            rows.append({"processNumber": number.group(0), "columns": columns})
        counts = parse_found_counts(html)
        return {"total": counts[0] if counts else None, "rows": rows}
    return {"total": (parse_found_counts(html) or [None])[0], "rows": []}


def _panel(session, config):
    response = jsf.get(
        session, config.url(PANEL_PATH), label=f"{config.key} panel", referer=config.base_url, timeout=LEGACY_TIMEOUT
    )
    return config.url(PANEL_PATH), response_html(response)


def _post(session, url, html, form_id, extra, label):
    """Submit a panel form as the browser does and return the response HTML."""
    fields = jsf.form_fields(html, form_id)
    try:
        fields["javax.faces.ViewState"] = jsf.view_state(html, label)
    except RuntimeError:
        pass
    fields.update(extra)
    return response_html(jsf.post(session, url, fields, label=label, timeout=LEGACY_TIMEOUT))


def _tab_html(session, url, html, tab, label):
    tab_id, _, form_id = tab
    return _post(session, url, html, form_id, {"AJAXREQUEST": "_viewRoot", tab_id: tab_id, "ajaxSingle": tab_id}, label)


def _acervo_pages(session, config):
    """The Acervo sub-tabs as ``(label, url, html)``: the panel page opens on "Pendentes de Manifestação", and the
    "Acervo Geral" sub-tab is posted from it when the page has it."""
    url, html = _panel(session, config)
    yield "Pendentes de Manifestação", url, html
    general = _soup(html).find("td", id="idCaixa_lbl")
    if general is not None and (form := general.find_parent("form")) is not None:
        html = _post(
            session,
            url,
            html,
            form.get("id"),
            {"idCaixa_server_submit": "idCaixa_server_submit"},
            f"{config.key} Acervo Geral",
        )
        yield "Acervo Geral", url, html


def _walk_panel(session, portal):
    """Walk the panel's tabs, yielding ``(bucket, html)`` as each bucket's counter is read.

    Acervo: "Pendentes de Manifestação" and "Acervo Geral" (the two sub-tabs). Each Intimações tab: its toggle
    buckets, with the tab's page (``html``) on which the bucket's toggle can be opened. Indices follow the walk.
    """
    config = portals.pje(portal)
    url, html = config.url(PANEL_PATH), None
    index = 0

    def bucket(group, label, count, **where):
        nonlocal index
        index += 1
        return {"index": str(index - 1), "label": f"{group} / {label}", "count": count, "url": url, **where}

    for label, _, html in _acervo_pages(session, config):
        counts = parse_found_counts(html)
        yield bucket(ACERVO, label, counts[0] if counts else 0, kind="acervo"), html
    for tab in parse_tabs(html):
        if tab[0] == "tabProcAdvPainelPeticaoInicial":
            continue
        html = _tab_html(session, url, html, tab, f"{config.key} {tab[1]}")
        for toggle, label, count in parse_buckets(html):
            yield bucket(tab[1], label, count, kind="intimacoes", tab=tab[0], form=tab[2], toggle=toggle), html


def read_panel(session, portal):
    """Every bucket of the panel with its count (and where each one lives)."""
    buckets = [bucket for bucket, _ in _walk_panel(session, portal)]
    return portals.pje(portal).url(PANEL_PATH), buckets


def read_counters(session, portal):
    url, buckets = read_panel(session, portal)
    return {
        "success": True,
        "portal": portal,
        "panel_url": url,
        "buckets": [{k: b[k] for k in ("index", "label", "count")} for b in buckets],
        "notifications": [],
    }


def _exact(bucket, wanted):
    return bucket["index"] == wanted or bucket["label"].casefold() == wanted.casefold()


def select_bucket(buckets, wanted):
    """The bucket whose index equals ``wanted`` or whose label contains it (default: Intimações / Pendentes)."""
    wanted = DEFAULT_BUCKET if wanted is None else str(wanted)
    exact = [b for b in buckets if _exact(b, wanted)]
    found = exact or [b for b in buckets if wanted.casefold() in b["label"].casefold()]
    if len(found) != 1:
        valid = ", ".join(f"{b['index']}={b['label']}" for b in buckets)
        raise ValueError(f"Bucket {wanted!r} is not (or not only) one of this panel's: {valid}")
    return found[0]


def _find_bucket(session, portal, wanted):
    """The wanted bucket and the tab page it was counted on, walking the panel only as far as needed.

    The walk stops at a bucket named exactly (its index or full label: the default "Intimações / Pendentes" is in the
    first Intimações tab), so the later tabs are not opened. TRF5's "Intimações de Pauta de Julgamento" tab alone takes
    27-37 s to answer. A partial label still needs every bucket, to be sure it names only one.
    """
    wanted = DEFAULT_BUCKET if wanted is None else str(wanted)
    walk = _walk_panel(session, portal)
    seen = []
    try:
        for bucket, html in walk:
            if _exact(bucket, wanted):
                return bucket, html
            seen.append((bucket, html))
    finally:
        walk.close()
    chosen = select_bucket([bucket for bucket, _ in seen], wanted)
    return chosen, next(html for bucket, html in seen if bucket is chosen)


FILTERS = ("from", "to", "processNumber")
ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# A grid column dedicated to the expedition date ("Data de expedição", "Expedição"), never "Expediente".
EXPEDITION_HEAD = re.compile(r"expedi[cç][aã]o|expedid[oa]", re.I)
LEADING_DATE = re.compile(r"^\s*(\d{2}/\d{2}/\d{4})")
# The expedition date written inside the "Expediente" cell: "Expedição eletrônica (10/11/2026 14:00:00)", "expedido
# em 10/11/2026". Only connective words and ":", "(" or "-" may stand between the label and the date, so the match
# never crosses a full stop, a ";" or another label ("Expedição sem data. Prazo: 01/01/2020" has none).
EXPEDITION_TEXT = re.compile(
    r"(?:expedi[cç][aã]o|expedid[oa])(?:\s+(?:eletr[oô]nica|em|no|na|de|dia)\b|\s*[:(\-])*\s*(\d{2}/\d{2}/\d{4})",
    re.I,
)
# What the shared inbox code adds to each row afterwards (situação, prazo), at its longest: the budget counts it.
ROW_ADDITIONS = {
    "situacao": "aguardando_publicacao",
    "prazoFinal": "0000-00-00",
    "prazoFinalTipo": "estimado",
    "cienciaPendente": False,
}
ENVELOPE_ROOM = 1_000  # the envelope keys (returned, total, next) the server adds around the answer
FILTER_NAMES = {"from": "expedidoDe", "to": "expedidoAte", "processNumber": "processNumber"}


def _iso_day(value, name):
    if not isinstance(value, str) or not ISO_DAY.match(value):
        raise ValueError(f"{name} {value!r} must be an ISO date YYYY-MM-DD")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ValueError(f"{name} {value!r} is not a valid date") from None


def inbox_filters(portal, filters):
    """The filters PJe 1.x applies on the rows it read: ``from``/``to`` (ISO days) and ``processNumber`` (its 20
    digits, punctuated or not). Pure: the server calls it before any login. A key the panel cannot filter by is
    refused even with an empty value, and an empty value of a supported key is refused, never read as "no filter"."""
    filters = {key: value for key, value in (filters or {}).items() if value is not None}
    unsupported = sorted(set(filters) - set(FILTERS))
    if unsupported:
        raise ValueError(
            f"{portal} (PJe 1.x) cannot filter its Intimações by {', '.join(unsupported)}; "
            f"only by {', '.join(FILTERS)} (applied on the rows read)"
        )
    wanted = {key: _iso_day(filters[key], key) for key in ("from", "to") if key in filters}
    if "from" in wanted and "to" in wanted and wanted["from"] > wanted["to"]:
        raise ValueError(f"from {wanted['from']} is after to {wanted['to']}")
    if "processNumber" in filters:
        number = cnj.mask(str(filters["processNumber"]))
        if number is None:
            raise ValueError(f"processNumber {filters['processNumber']!r} is not a CNJ number (20 digits)")
        wanted["processNumber"] = number
    return wanted


def _expedition_from_text(value):
    for match in EXPEDITION_TEXT.finditer(value or ""):
        if day := _date(match.group(1)):
            return day
    return None


def expedition_date(columns):
    """The ISO expedition date of a PJe 1.x Intimações row, or None when the row does not show one.

    Read from a column whose header names the expedition ("Data de expedição", "Expedição") — either a leading
    DD/MM/AAAA value or a date right after "Expedição"/"expedido" — or, as the 2026 grid has no such column, from
    that label inside the "Expediente" cell. Other dates (último evento, prazo, ciência) are never taken for it,
    nor a day that does not exist (31/02).
    """
    for head, value in columns.items():
        if not EXPEDITION_HEAD.search(head):
            continue
        if (leading := LEADING_DATE.match(value or "")) and (day := _date(leading.group(1))):
            return day
        if day := _expedition_from_text(value):
            return day
    return _expedition_from_text(columns.get("Expediente"))


def _matches(row, wanted):
    if "processNumber" in wanted and cnj.mask(row["processNumber"]) != wanted["processNumber"]:
        return False
    day = row["expedidoEm"]
    if day is None:  # kept: a date filter must not hide a row whose date could not be read
        return True
    return wanted.get("from", day) <= day <= wanted.get("to", day)


def _filter_rows(rows, wanted, complete):
    """The rows that match ``wanted``, their total (None when it cannot be known) and the notes for the user."""
    kept = [row for row in rows if _matches(row, wanted)]
    used = ", ".join(FILTER_NAMES[key] for key in FILTERS if key in wanted)
    notes = [f"Filtro ({used}) aplicado pelo jurisync sobre as linhas lidas: o PJe 1.x não tem busca de expedientes."]
    total = len(kept)
    if not complete:
        total = None
        notes.append(
            f"A caixa não foi lida inteira ({len(rows)} linhas na primeira página): o filtro viu só essas linhas, "
            "por isso o total é desconhecido."
        )
    undated = sum(1 for row in kept if row["expedidoEm"] is None)
    if undated and ("from" in wanted or "to" in wanted):
        total = None
        notes.append(
            f"{undated} linha(s) sem data de expedição legível foram mantidas (expedidoEm nulo) e podem estar fora "
            "do período: confira-as. Por isso o total é desconhecido."
        )
    return kept, total, notes


def _trim_row(row, limit):
    """Shorten the longest column values of a single row until its serialized size fits ``limit``."""
    trimmed = {**row, "columns": dict(row.get("columns") or {})}
    while len(compact({**trimmed, **ROW_ADDITIONS})) > limit:
        cols = trimmed["columns"]
        if not cols:
            return None
        key = max(cols, key=lambda k: len(str(cols[k])))
        text = str(cols[key])
        if len(text) <= 20:
            del cols[key]
            continue
        over = len(compact({**trimmed, **ROW_ADDITIONS})) - limit
        keep = max(20, len(text) - over - 32)
        cols[key] = text[:keep].rstrip() + "…"
    return trimmed


def _fit(rows, result):
    """``(shown, cut_any)`` fitting ``core.responses.BUDGET`` next to the rest of ``result``."""
    if not rows:
        return [], False
    reserve = len(compact(result)) + ENVELOPE_ROOM
    limit = max(0, BUDGET - reserve)
    shown = slice_budget([{**row, **ROW_ADDITIONS} for row in rows], reserve=reserve, budget=BUDGET)
    kept = rows[: len(shown)]
    if len(kept) == 1 and len(compact([{**kept[0], **ROW_ADDITIONS}])) > limit:
        trimmed = _trim_row(kept[0], max(0, limit - 2))
        return ([trimmed] if trimmed is not None else []), True
    return kept, len(kept) < len(rows)


def read_inbox(session, portal, *, bucket=None, filters=None):
    """The rows of one Intimações bucket. Opening it does not notify anyone; no row is confirmed.

    ``filters`` (``from``/``to`` expedition days and ``processNumber``) are applied here on the rows read, as the
    PJe 1.x panel has no inbox search: ``complete`` says whether the bucket was read and given whole, ``returned``
    counts the rows given and ``total`` the rows that match, or None when that cannot be known (pages left unread,
    or rows without a readable expedition date under a date filter, which are kept). Rows past the answer budget
    are left out. ``note`` tells the user, in Portuguese.
    """
    config = portals.pje(portal)
    wanted = inbox_filters(portal, filters)
    chosen, html = _find_bucket(session, portal, bucket)
    brief = {k: chosen[k] for k in ("index", "label", "count")}
    if not chosen["count"]:
        return {"success": True, "portal": portal, "bucket": brief, "inboxes": [], "complete": True}
    if chosen["kind"] != "intimacoes":
        raise ValueError(
            f"Listing the rows of {chosen['label']!r} is not supported on the PJe 1.x panel yet; its counter works"
        )
    # The walk left the session on this bucket's tab: its toggle opens from that page, as a click does.
    toggle = chosen["toggle"]
    html = _post(
        session,
        chosen["url"],
        html,
        chosen["form"],
        {"AJAXREQUEST": "_viewRoot", toggle: toggle, "ajaxSingle": toggle},
        f"{config.key} {chosen['label']}",
    )
    grid = parse_grid(html)
    pending = chosen["label"].endswith("/ Pendentes")
    rows = [{**row, "expedidoEm": expedition_date(row["columns"]), "pending": pending} for row in grid["rows"]]
    bucket_total = grid["total"] if grid["total"] is not None else chosen["count"]
    complete = len(rows) >= bucket_total
    kept, total, notes = _filter_rows(rows, wanted, complete) if wanted else (rows, bucket_total, [])
    inbox = {
        "path": chosen["label"],
        "total": total,
        "pages": 1,
        "returned": len(kept),
        "complete": complete,
        "changedWhileReading": len(rows) > bucket_total,
        "rows": [],
    }
    result = {"success": True, "portal": portal, "bucket": brief, "inboxes": [inbox], "complete": complete}
    if wanted:
        inbox["bucketTotal"] = bucket_total
        result["total"] = total
    cut = (
        f"Resposta cortada no limite de {BUDGET} caracteres: {{shown}} de {len(kept)} linhas. Restrinja com "
        "expedidoDe/expedidoAte ou processNumber para ver as demais."
    )
    shown, was_cut = _fit(kept, {**result, "note": " ".join([*notes, cut])})
    if was_cut:
        notes.append(cut.format(shown=len(shown)))
        inbox["complete"] = result["complete"] = False
    inbox.update(rows=shown, returned=len(shown))
    if notes:
        result["note"] = " ".join(notes)
    return result


def _date(value):
    """The ISO day of the first DD/MM/AAAA in ``value``, or None (also for a day that does not exist, 31/02)."""
    match = DATE.search(value or "")
    if not match:
        return None
    day, month, year = (int(part) for part in match.groups())
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def parse_acervo_grid(html):
    """The Acervo sub-tab's grid: rows keyed by header, the "Foram encontrados" total, whether it has a page scroller
    and how many nodes its jurisdiction tree shows. None when the page has no Acervo grid."""
    soup = _soup(html)
    table = soup.find("table", id=ACERVO_GRID)
    if table is None:
        return None
    heads = [" ".join(th.get_text(" ").split()) for th in table.select("thead th")]
    rows = []
    for tr in table.select("tbody > tr"):
        values = [" ".join(td.get_text(" ").split()) for td in tr.find_all("td", recursive=False)]
        columns = {head: values[i] for i, head in enumerate(heads) if head and i < len(values) and values[i]}
        number = PROCESS_RE.search(columns.get("Processo") or " ".join(values))
        if not number:
            continue
        link = DETAIL_LINK.search(str(tr))
        rows.append(
            {"processNumber": number.group(0), "processId": link.group(1) if link else None, "columns": columns}
        )
    form = table.find_parent("form") or soup
    total = FOUND.search(" ".join(form.get_text(" ").split()))
    return {
        "total": int(total.group(1)) if total else None,
        "rows": rows,
        "paged": form.select_one(".rich-datascr") is not None,
        "treeNodes": len(soup.select(".rich-tree .rich-tree-node")),
    }


def _acervo_item(row, box):
    columns = row["columns"]
    classe = PROCESS_RE.sub("", columns.get("Processo", "")).strip(" -") or None
    parties = [columns.get("Polo Ativo"), columns.get("Polo Passivo")]
    return {
        "processNumber": row["processNumber"],
        "processId": row["processId"],
        "classe": classe,
        "assunto": None,
        "partes": " x ".join(party for party in parties if party) or None,
        "orgaoJulgador": None,
        "distribuidoEm": _date(columns.get("Autuação")),
        "ultimoMovimento": None,
        "jurisdicao": None,
        "caixa": f"{ACERVO} / {box}",
    }


def list_processes(session, portal, *, regions=None, max_pages=None):
    """The lawyer's processes in the panel's Acervo: the "Pendentes de Manifestação" and "Acervo Geral" grids.

    Each grid shows Processo, Polo Ativo, Polo Passivo and Autuação (no subject, órgão or last movement) and the
    "Foram encontrados: N" total the counters read. The jurisdiction tree beside Acervo Geral and the grid's page
    scroller were never seen with rows (validated 27/11/2026 on an empty acervo), so neither is followed: a grid
    with fewer rows than its total, or a tree with nodes, leaves ``complete`` false. ``max_pages`` is accepted for
    the shared tool and unused. Only the sub-tabs are opened: no row, "Autos Digitais" link or Ciente is touched.
    """
    if regions:
        raise ValueError(f"{portal} (PJe 1.x) has no jurisdiction filter in its Acervo listing; leave regions empty")
    config = portals.pje(portal)
    boxes, items, notes = [], {}, []
    for label, _, html in _acervo_pages(session, config):
        grid = parse_acervo_grid(html)
        if grid is None:
            raise RuntimeError(f"{config.key} {ACERVO} / {label}: the Acervo grid was not rendered")
        total = grid["total"] if grid["total"] is not None else len(grid["rows"])
        for row in grid["rows"]:
            items.setdefault(row["processId"] or row["processNumber"], _acervo_item(row, label))
        complete = len(grid["rows"]) >= total
        if grid["treeNodes"]:
            complete = False
            notes.append(f"{label}: the jurisdiction tree has {grid['treeNodes']} nodes, not opened")
        if len(grid["rows"]) < total:
            notes.append(f"{label}: {len(grid['rows'])} of {total} rows on the first page; the pager is not followed")
        boxes.append(
            {
                "label": f"{ACERVO} / {label}",
                "count": total,
                "pages": 1,
                "returned": len(grid["rows"]),
                "complete": complete,
            }
        )
    general = next((box for box in boxes if box["label"].endswith("/ Acervo Geral")), boxes[0])
    result = {
        "success": True,
        "portal": portal,
        "source": "acervo",
        "jurisdictions": boxes,
        "total": general["count"],
        "returned": len(items),
        "items": list(items.values()),
        "complete": all(box["complete"] for box in boxes),
    }
    if notes:
        result["notes"] = notes
    return result


def parse_search_rows(html):
    """The processes a consultarProcessoForm search found: number, detail id and access key when the row has them."""
    rows = parse_grid(html)["rows"]
    link = {}
    soup = _soup(html)
    for tr in soup.select("table.rich-table tbody > tr"):
        match = DETAIL_LINK.search(str(tr))
        number = PROCESS_RE.search(tr.get_text(" "))
        if match and number:
            link[number.group(0)] = match.groups()
    return [
        {**row, "processId": link[row["processNumber"]][0], "ca": link[row["processNumber"]][1]}
        if row["processNumber"] in link
        else row
        for row in rows
    ]


def search_parameters(html):
    """The A4J parameters the "Pesquisar" button sends, read from its ``onclick`` on the page just loaded.

    The 2026 form declares ``consultarProcessoForm:j_id330 = 1`` there, not as a form field. The generated id changes when
    the page is rebuilt, so it is taken from the page and never sent when the button no longer declares it.
    """
    button = f"{SEARCH_FORM}:searchButton"
    element = _soup(html).find("input", attrs={"name": button})
    values = {}
    if element is not None:
        try:
            values = jsf.a4j_submit(element.get("onclick", ""))[2]
        except RuntimeError:
            values = {}
    values = {key: value for key, value in values.items() if key.startswith(f"{SEARCH_FORM}:")}
    values[button] = button
    return values


def find_process(session, process_number, *, portal):
    """Search a process number in the consultarProcessoForm: its id, access key (ca), search summary and referer."""
    config = portals.pje(portal)
    response = jsf.get(
        session, config.search_url, label=f"{config.key} search page", referer=config.base_url, timeout=LEGACY_TIMEOUT
    )
    html = response_html(response)
    result = _post(
        session,
        config.search_url,
        html,
        SEARCH_FORM,
        {
            "AJAXREQUEST": "_viewRoot",
            **search_parameters(html),
            f"{SEARCH_FORM}:numeroProcessoDecoration:numeroProcesso": process_number,
        },
        f"{config.key} search",
    )
    found = [row for row in parse_search_rows(result) if row["processNumber"] == process_number]
    summary = {"table_found": "consultaProcessoList" in result, "count": parse_grid(result)["total"]}
    if not found:
        return {
            "success": False,
            "error": "[process_not_found] Process not found in the PJe 1.x search (the account may not see it)",
            "reason": "process_not_found",
            "search_results": summary,
            "timeline": [],
        }
    row = found[0]
    if "processId" not in row:
        return {
            "success": False,
            "error": "The process is listed but its detail link was not recognised (PJe 1.x detail page not validated)",
            "search_results": summary,
            "timeline": [],
        }
    return {"process_id": row["processId"], "ca": row["ca"], "search_results": summary, "referer": config.search_url}
