"""PJe-KZ process reads (``kz``): the lawyer's pauta and a process' audiências, the process record, parties,
timeline and expedientes, and ``search_process`` with its per-session memo."""

import copy
import re
import threading
import time
import weakref

from jurisync.connectors.pje import kz
from jurisync.connectors.pje.kz import (
    FIRST_PAGE_EVENTS,
    MAX_EXPEDIENTE_PAGES,
    MAX_TIMELINE,
    Api,
    SessionStore,
    _br_date,
    _date,
    _text,
    _time,
)
from jurisync.connectors.pje.kz_documents import _ato
from jurisync.connectors.pje.parsers import parse_process_number
from jurisync.core.session_pool import SessionExpired

# -- hearings ------------------------------------------------------------------

PAUTA_PAGE_SIZE = 20


def _moment(value):
    return value[:19] if value and len(value) >= 16 else None


def _side(polo):
    if not (polo or {}).get("nome"):
        return None
    return _text(polo["nome"]) + (" e outros" if polo.get("representaVarios") else "")


# The pauta's ``tipo.isVirtual`` is false for every type, even "Inicial por videoconferência" with a Zoom link (TRT15
# fixture; TRT1 1G live, 02/12/2026), while the process list says true for the same hearing: the type's name and the
# room link decide too. A name that denies it ("não telepresencial") says nothing.
REMOTE = re.compile(r"videoconfer|telepresencial|virtual", re.I)
NOT_REMOTE = re.compile(r"\bn[aã]o\s+(?:(?:é|e|por|em)\s+)?(?:videoconfer\w*|telepresencial|virtual)", re.I)


def _virtual(kind, link):
    name = NOT_REMOTE.sub(" ", _text(kind.get("descricao")))
    if kind.get("isVirtual") or link or REMOTE.search(name):
        return True
    return kind.get("isVirtual")


def parse_hearing(item):
    """One hearing of the lawyer's pauta (``/pauta-usuarios-externos``) or of a process (``/processos/id/{id}/audiencias``)
    in the JSF pauta's shape. The pauta names the status in ``statusDescricao`` (``status`` is a code, M or C) and its
    room in ``salaAudiencia``; the process list prints the status itself and its room in ``salaFisica``."""
    start = item.get("dataInicio")
    process = item.get("processo") or {}
    klass = process.get("classeJudicial") or {}
    room = item.get("salaAudiencia") or item.get("salaFisica") or {}
    kind = item.get("tipo") or {}
    status = item.get("statusDescricao") or item.get("status")
    sides = [side for side in (_side(item.get("poloAtivo")), _side(item.get("poloPassivo"))) if side]
    link = _text(item.get("urlAudienciaVirtual")) or None
    return {
        "data": _date(start),
        "hora": _time(start) or None,
        "start": _moment(start),
        "end": _moment(item.get("dataFim")),
        "processNumber": item.get("nrProcesso") or process.get("numero"),
        "processId": str(item.get("idProcesso") or process.get("id") or "") or None,
        "classe": _text(klass.get("descricao")) or None,
        "partes": " X ".join(sides) or None,
        "orgaoJulgador": _text((process.get("orgaoJulgador") or {}).get("descricao")) or None,
        "tipo": _text(kind.get("descricao")) or None,
        "virtual": _virtual(kind, link),
        "sala": _text(room.get("nome")) or None,
        "situacao": _text(status).lower() or None,
        "linkSalaVirtual": link,
    }


def _pauta_page(response):
    """``(total, pages, rows)`` of one answer of ``/pauta-usuarios-externos``; None for HTTP 204 (no rows).

    A page is a dict with ``resultado``, a list of dicts; ``resultado`` may be absent or null only when
    ``totalRegistros`` is 0. Anything else (an error object answered with 200, a list, a dict of rows) is an error,
    never an empty pauta."""
    if response.status_code == 204:
        return None
    try:
        data = response.json()
    except ValueError:
        raise RuntimeError("PJe pauta de audiência did not return JSON") from None
    if not isinstance(data, dict):
        raise RuntimeError("PJe pauta de audiência did not return a paged list")
    total = data.get("totalRegistros")
    rows = data.get("resultado")
    if rows is None:
        if isinstance(total, bool) or total != 0:
            raise RuntimeError("PJe pauta de audiência answered without resultado")
        rows = []
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise RuntimeError("PJe pauta de audiência resultado is not a list of hearings")
    return total, data.get("qtdPaginas") or 0, rows


def read_pauta(session, portal, date_from, date_to, max_pages):
    """The lawyer's hearings between two start dates (ISO), as the app's "Minha Pauta" reads them, oldest first."""
    api = Api(session, portal)
    params = {"dataInicio": date_from, "dataFim": date_to, "tamanhoPagina": PAUTA_PAGE_SIZE}
    items, total, pages, page = [], None, 1, 0
    while page < max_pages:
        page += 1
        response = api.get("/pauta-usuarios-externos", {**params, "numeroPagina": page}, label="PJe pauta de audiência")
        found = _pauta_page(response)
        if found is None:  # HTTP 204: an empty pauta on the first page, the end of it on a later one
            total = 0 if page == 1 else total
            break
        total, pages, batch = found
        items.extend(parse_hearing(item) for item in batch)
        # Without a count, the page count says where the pauta ends (TRT15 answered qtdPaginas 0 with a count of 1).
        if not batch or (len(items) >= total if total is not None else page >= pages):
            break
    items.sort(key=lambda item: item["start"] or "")
    return {
        "success": True,
        "portal": portal,
        "dateFrom": date_from,
        "dateTo": date_to,
        "total": total,
        "returned": len(items),
        "pages": max(pages, page),
        "complete": total is not None and len(items) >= total,
        "items": items,
    }


def read_process_hearings(api, process_id):
    """The process' hearings; an empty answer (HTTP 204, as the perícias list gives) is no hearing."""
    response = api.get(f"/processos/id/{process_id}/audiencias", label="PJe process audiências")
    if response.status_code == 204:
        return []
    try:
        data = response.json()
    except ValueError:
        raise RuntimeError("PJe process audiências did not return JSON") from None
    if not isinstance(data, list):
        raise RuntimeError("PJe process audiências did not return a list")
    return sorted((parse_hearing(item) for item in data), key=lambda item: item["start"] or "")


# -- process -------------------------------------------------------------------


def parse_timeline(items):
    """Days (newest first) of movements and documents; attachments are listed with their parent document."""
    days, order = {}, []
    for item in items:
        day = _br_date(item.get("data"))
        if day not in days:
            days[day] = {"date": day, "movements": []}
            order.append(day)
        title = _text(item.get("titulo"))
        documents = []
        if item.get("documento"):
            documents.append({"id": str(item["id"]), "title": title})
            documents.extend(
                {"id": str(a["id"]), "title": _text(a.get("titulo")), "attachment_of": str(item["id"])}
                for a in item.get("anexos") or []
            )
        days[day]["movements"].append(
            {
                "time": _time(item.get("data")),
                "movement": _text(item.get("tipo")) or title if item.get("documento") else title,
                "movement_texts": [title],
                "documents": documents,
                "entry_type": "document" if item.get("documento") else "movement",
                "type_code": "D" if item.get("documento") else "M",
                "origin": item.get("tipoPolo"),
                "origin_code": item.get("codigoMovimentoCNJ"),
            }
        )
    return [days[day] for day in order]


def parse_inventory(items):
    inventory = []
    for item in items:
        if not item.get("documento"):
            continue
        for entry in [item, *(item.get("anexos") or [])]:
            inventory.append(
                {
                    "id": str(entry["id"]),
                    "title": _text(entry.get("titulo")),
                    "type": entry.get("tipo"),
                    "idUnico": entry.get("idUnicoDocumento"),
                    "date": _date(entry.get("data")),
                    "visible_in_timeline": True,
                }
            )
    return inventory


def parse_expedientes(items):
    """The process' communications (one per recipient) in the shape the JSF Expedientes tab gives."""
    result = []
    for item in items:
        notice = _date(item.get("dataCiencia"))
        # Who gave it: the system (tacit or by the Diário) or the person who registered it by hand.
        by = "sistema" if item.get("cienciaViaSistema") else _text(item.get("pessoaCiencia")) or None
        days = item.get("prazoLegal")
        limit = _date(item.get("fimDoPrazoLegal"))
        # A DATA_CERTA expediente has no days but a fixed end date: it has a deadline.
        fixed = item.get("tipoPrazoEnum") == "DATA_CERTA"
        without = item.get("tipoPrazoEnum") == "SEM_PRAZO" or not (days or (fixed and limit))
        result.append(
            {
                "expedienteId": str(item["id"]),
                "tipo": item.get("tipoExpediente"),
                "documentId": str(item["idDocumento"]) if item.get("idDocumento") else None,
                "parte": item.get("nomePessoaParte"),
                "meio": item.get("meioExpediente"),
                "expedidoEm": _date(item.get("dataCriacao")),
                "ciencia": {"por": by, "em": notice} if notice else None,
                "prazoDias": None if without or fixed else days,
                "semPrazo": without,
                "tipoPrazo": item.get("tipoPrazo"),
                "limite": limit,
                "limiteTipo": "manifestação" if limit else None,
                "prazoVencido": item.get("prazoVencido"),
                "respondido": False,
                "fechado": item.get("fechado"),
                "atoPath": f"documento/{item['idDocumento']}" if item.get("idDocumento") else None,
                "respostaPath": None,
            }
        )
    return result


def read_expedientes(api, process_id):
    """(every communication of the process, whether that is provably all of them).

    The endpoint answers in pages (``pagina``, ``qtdPaginas``, ``totalRegistros``; 20 rows each). The first request
    is sent as the app sends it; further pages are asked with ``pagina``, the parameter the other paged lists of
    this API take. The list is complete only when every page answered with the page asked for and the rows read
    reach the total the portal reports. Anything else (a page parameter the endpoint ignores, no total, more pages
    than ``MAX_EXPEDIENTE_PAGES``) is incomplete, and the ciência check then reports ``desconhecida`` instead of trusting it.
    """
    path, params = f"/processos/id/{process_id}/expedientes", {"instancia": api.instance}
    data = api.json(path, params, label="PJe expedientes")
    if not isinstance(data, dict):
        raise RuntimeError("PJe expedientes did not return a paged list")
    rows = {item["id"]: item for item in data.get("resultado") or []}
    total, pages = data.get("totalRegistros"), data.get("qtdPaginas") or 1
    in_order = data.get("pagina") in (None, 1)
    for page in range(2, min(pages, MAX_EXPEDIENTE_PAGES) + 1):
        data = api.json(path, {**params, "pagina": page}, label="PJe expedientes")
        if not isinstance(data, dict) or data.get("pagina") != page:
            in_order = False
            break
        rows.update({item["id"]: item for item in data.get("resultado") or []})
    complete = in_order and isinstance(total, int) and len(rows) >= total
    return parse_expedientes(list(rows.values())), complete


def parse_parties(data):
    names = {"ATIVO": "active", "PASSIVO": "passive", "TERCEIROS": "other_interested", "OUTROS": "other_interested"}
    result = {"active": [], "passive": [], "other_interested": []}
    for polo, entries in (data or {}).items():
        target = result[names.get(polo.upper(), "other_interested")]
        for party in entries:
            # The same text as the JSF parties ("NAME - CPF: ... (ROLE)"); the CPF is masked by process.fetch_process.
            label = "CNPJ" if str(party.get("tipoDocumento") or "").upper() == "CNPJ" else "CPF"
            document = f" - {label}: {party['documento']}" if party.get("documento") else ""
            role = f" ({party.get('tipo')})" if party.get("tipo") else ""
            target.append(_text(f"{party.get('nome')}{document}{role}"))
    return result


def parse_details(process):
    body = process.get("orgaoJulgador") or {}
    klass = process.get("classeJudicial") or {}
    return {
        "judicial_class": f"{klass.get('descricao')} ({klass.get('sigla')})" if klass else None,
        "jurisdiction": (process.get("jurisdicao") or {}).get("descricao"),
        "filed_at": _date(process.get("autuadoEm")),
        "last_distribution": _date(process.get("distribuidoEm")),
        "case_value": process.get("valorDaCausa"),
        "confidential": process.get("segredoDeJustica"),
        "digital_court": process.get("juizoDigital"),
        "legal_aid": process.get("justicaGratuita"),
        "injunction": process.get("tutelaOuLiminar"),
        "judicial_body": body.get("descricao"),
        "phase": process.get("labelFaseProcessual"),
        "status": process.get("labelStatusProcesso"),
        # 2nd degree and TST only: the rapporteur and the panel that judges.
        "rapporteur": _text((process.get("relator") or {}).get("nome")) or None,
        "collegiate_body": _text((process.get("orgaoJulgadorColegiado") or {}).get("descricao")) or None,
    }


# As ``search._memo`` for the JSF portals: get_process, read_documents and read_expediente_ato on one process each
# looked it up and read its record, parties and timeline again. Those are kept a few minutes per session. The
# expedientes and audiências are kept only ``kz.NOTICE_SECONDS``, a complete read only, and dropped as soon as a
# document of the process is opened (which may register a ciência) or a read fails.
MEMO_SECONDS = 180


MEMO_PROCESSES = 20  # per session: a batch walking hundreds of processes keeps only the last ones


def memo_store(entries, number, entry):
    """Put ``entry`` (whose first item is its time) in one session's process memo (here and in ``search``),
    dropping the expired entries and, past ``MEMO_PROCESSES``, the oldest."""
    now = entry[0]
    for key in [key for key, value in entries.items() if now - value[0] > MEMO_SECONDS]:
        del entries[key]
    entries.pop(number, None)
    entries[number] = entry
    while len(entries) > MEMO_PROCESSES:
        del entries[next(iter(entries))]


class SessionMemo:
    """Processes kept per session for ``MEMO_SECONDS``, each as ``(time, *values)`` (see ``memo_store``)."""

    def __init__(self):
        self.entries = weakref.WeakKeyDictionary()
        self.guard = threading.Lock()

    def recall(self, session, number, seconds=MEMO_SECONDS):
        """The entry with its original timestamp, or None when absent or older than ``seconds``."""
        with self.guard:
            entry = self.entries.get(session, {}).get(number)
        if entry is None or time.monotonic() - entry[0] > seconds:
            return None
        return entry

    def update(self, session, number, entry, *values):
        """Enrich the entry in place, retaining its age and leaving any newer read intact."""
        with self.guard:
            entries = self.entries.get(session, {})
            if entries.get(number) is entry:
                entries[number] = (entry[0], *values)

    def remember(self, session, number, *values):
        try:
            with self.guard:
                memo_store(self.entries.setdefault(session, {}), number, (time.monotonic(), *values))
        except TypeError:
            pass  # a session that cannot be weakly referenced is not remembered


_memo = SessionMemo()  # session -> {process number: (time, process id, record, parties, timeline)}
_ids = SessionStore()  # session -> {process number: internal process id}; a process never changes its id
MAX_IDS = 500  # per session


def _process_id(api, number):
    kept = _ids.read(api.session, lambda ids: ids.get(number))
    if kept is not None:
        return kept
    response = api.get("/processos", {"numero": number}, label="PJe process lookup")
    found = response.text.strip().strip('"')
    if not re.fullmatch(r"\d+", found):
        return None

    def keep(ids):
        ids.pop(number, None)
        ids[number] = found
        while len(ids) > MAX_IDS:
            del ids[next(iter(ids))]

    _ids.change(api.session, keep)
    return found


def _forget_id(session, number):
    _ids.change(session, lambda ids: ids.pop(number, None))


def _parties(api, process_id, diagnostics):
    try:
        return parse_parties(api.json(f"/processos/id/{process_id}/partes", label="PJe parties"))
    except RuntimeError as error:
        diagnostics.append({"code": "parties_unavailable", "message": str(error)[:200]})
        return None


def _lookup(api, session, canonical, diagnostics, *, need_parties):
    """``(process_id, process, parties, raw timeline)`` from the memo or the API, or the failure answer (a dict)."""
    kept = _memo.recall(session, canonical)
    if kept is not None:
        process_id, process, parties, raw = copy.deepcopy(kept[1:])
        if parties is None and need_parties:
            parties = _parties(api, process_id, diagnostics)
            if parties is not None:
                _memo.update(session, canonical, kept, process_id, *copy.deepcopy((process, parties, raw)))
        return process_id, process, parties or {}, raw
    process_id = _process_id(api, canonical)
    if not process_id:
        return {"success": False, "error": "Process not found or not visible to this user", "timeline": []}
    process = api.json(f"/processos/id/{process_id}", label="PJe process")
    if process.get("numero") != canonical:
        _forget_id(session, canonical)
        return {
            "success": False,
            "error": "Process returned does not match the requested number",
            "processo_id": process_id,
            "timeline": [],
        }
    parties = _parties(api, process_id, diagnostics) if need_parties else None
    raw = api.json(
        f"/processos/id/{process_id}/timeline",
        {"somenteDocumentosAssinados": "false", "buscarMovimentos": "true", "buscarDocumentos": "true"},
        label="PJe timeline",
    )
    if not need_parties or parties is not None:  # a failed parties request is not kept
        _memo.remember(session, canonical, process_id, *copy.deepcopy((process, parties, raw)))
    return process_id, process, parties or {}, raw


def _first_page(timeline):
    """The newest days up to ``FIRST_PAGE_EVENTS`` movements (the day that crosses it is kept whole)."""
    first, count = [], 0
    for day in timeline:
        if count >= FIRST_PAGE_EVENTS:
            break
        first.append(day)
        count += len(day["movements"])
    return first


def _expedientes(api, process_id, diagnostics, wanted=None):
    """``(expedientes, complete)``; ``(None, False)`` when the list could not be read.

    A complete list read within ``kz.NOTICE_SECONDS`` on this session is reused (``kz.recall_notice``); with
    ``wanted`` (an expediente id) only when it lists that expediente. Only a complete list is kept, and a failed or
    incomplete read drops the one kept."""
    kept = kz.recall_notice(api.session, process_id, "expedientes")
    if kept is not None and (wanted is None or any(item["expedienteId"] == str(wanted) for item in kept)):
        return kept, True
    try:
        expedientes, expedientes_complete = read_expedientes(api, process_id)
    except SessionExpired:
        raise
    except RuntimeError as error:
        expedientes, expedientes_complete = None, False
        diagnostics.append({"code": "expedientes_unavailable", "message": str(error)[:200]})
    if expedientes is not None and expedientes_complete:
        kz.keep_notice(api.session, process_id, "expedientes", expedientes)
    else:
        kz.forget_notices(api.session, process_id)
    if expedientes is not None and not expedientes_complete:
        diagnostics.append({"code": "expedientes_incomplete", "message": "the expedientes list was not read in full"})
    return expedientes, expedientes_complete


def _hearings(api, process_id, diagnostics):
    """The process' hearings (reused as ``_expedientes`` reuses its list), or None when they could not be read."""
    kept = kz.recall_notice(api.session, process_id, "audiencias")
    if kept is not None:
        return kept
    try:
        hearings = read_process_hearings(api, process_id)
    except SessionExpired:
        raise
    except RuntimeError as error:
        kz.forget_notices(api.session, process_id)
        diagnostics.append({"code": "audiencias_unavailable", "message": str(error)[:200]})
        return None
    kz.keep_notice(api.session, process_id, "audiencias", hearings)
    return hearings


def _read_ato(api, process_id, canonical, expedientes, ato_expediente, limit):
    """``(ato, ciencia)`` of the expediente ``ato_expediente``: its act read (``_ato``) and the ciência it reports."""
    from jurisync.connectors.pje.expedientes import ato_ciencia, ato_item

    ato = item = failure = None
    if expedientes is not None:
        ato = {"expedienteId": str(ato_expediente)}
        try:
            item = ato_item(expedientes, ato_expediente)
            ato.update(_ato(api, process_id, canonical, item, limit))
        except SessionExpired:
            raise
        except (RuntimeError, ValueError) as error:
            ato["error"] = str(error)[:300]
            # With a document id, _ato sent the request: the portal may have registered the ciência.
            sent = item is not None and (item.get("atoPath") or "").rpartition("/")[2]
            failure = ato["error"] if sent else None
    return ato, ato_ciencia(item, ato is not None and "error" not in ato, failure)


def search_process(
    session,
    process_number,
    raw_html_path=None,
    *,
    portal,
    ato_expediente=None,
    ato_text_limit=20000,
    document_ids=None,
):
    """The ``search.search_process`` result for a KZ portal. ``raw_html_path`` is ignored: there is no HTML.

    Document reads skip parties and hearings."""
    parts = parse_process_number(process_number)
    canonical = "{}-{}.{}.{}.{}.{}".format(*parts)
    api = Api(session, portal)
    diagnostics = []
    found = _lookup(api, session, canonical, diagnostics, need_parties=not document_ids)
    if isinstance(found, dict):
        return found
    process_id, process, parties, raw = found
    truncated = len(raw) > MAX_TIMELINE
    raw = raw[:MAX_TIMELINE]
    timeline = parse_timeline(raw)
    first = _first_page(timeline)
    ato = ciencia = None
    try:
        expedientes, expedientes_complete = _expedientes(api, process_id, diagnostics, ato_expediente)
        hearings = _hearings(api, process_id, diagnostics) if not document_ids and not ato_expediente else None
        if ato_expediente:
            ato, ciencia = _read_ato(api, process_id, canonical, expedientes, ato_expediente, ato_text_limit)
    except BaseException:
        kz.forget_notices(session, process_id)
        raise
    documents = sum(len(m["documents"]) for d in timeline for m in d["movements"])
    movements = sum(len(d["movements"]) for d in timeline)
    return {
        "success": True,
        "processo_id": process_id,
        "numero_processo": canonical,
        "detail_status": 200,
        "days": len(timeline),
        "movements": movements,
        "documents": documents,
        "process_details": parse_details(process),
        "parties": parties,
        "timeline": timeline,
        "first_timeline": first,
        "document_inventory": parse_inventory(raw),
        "pagination": {
            "page": 1,
            "mode": "api",
            "loaded_days": len(timeline),
            "loaded_movements": movements,
            "loaded_documents": documents,
            "more_pages_possible": False,
            "complete": not truncated,
            "limit": MAX_TIMELINE if truncated else None,
        },
        "latest_update": timeline[0] if timeline else None,
        "expedientes": expedientes,
        "expedientes_complete": expedientes_complete,
        **({"audiencias": hearings} if hearings is not None else {}),
        "ato": ato,
        **({"ciencia": ciencia} if ciencia is not None else {}),
        "diagnostics": diagnostics,
    }
