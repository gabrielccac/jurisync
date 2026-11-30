"""Tucujuris reads: the account's processes, one process (header, parties, movements, files) and comunicações.

Field names follow the portal's JSON as the SPA templates bind them (``cabecalhoprocesso``, ``historicoprocesso``,
``arquivosprocesso``, ``processos-envolvido``, ``comunicacoes-processuais``). Only what a lawyer needs is kept:
names, roles, dates, descriptions and ids; no CPF, address or internal key leaves this module. Table/column names
and consumption keys needed to download a file stay in the index, never in a tool result.

Ciência: an unread comunicação has no ``dt_intimacao``; the portal records its ciência only when the lawyer marks it
read (``processar-comunicacao``, refused by ``client.guard``) or when the deadline for tacit ciência passes. Reading the
act may still count as knowing of it, so files of a movement that originated an unread comunicação (listed with
``pendingCiencia: true``) are read or downloaded only when the caller acknowledges (``CienciaPending`` otherwise).
"""

import hashlib
import re

from jurisync import portals
from jurisync.connectors.tucujuris import client
from jurisync.core import ciencia
from jurisync.core.document_text import extract_document_text
from jurisync.core.documents import validate_document_ids
from jurisync.core.documents_dir import save_document
from jurisync.core.errors import NotFound
from jurisync.core.redaction import mask_cpf
from jurisync.core.responses import iso

MAX_TEXT_CHARACTERS = 60_000
DOCUMENT_ID = re.compile(r"[0-9]{1,20}(?:-[0-9]{1,3})?")
PERIODS = ("hoje", "ontem", "ultimos10dias")
MONTH = re.compile(r"(\d{4})-(0[1-9]|1[0-2])")
PORTAL_DATETIME = re.compile(r"(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}(?::\d{2})?)")
SITUATIONS = ("naolidas", "lidas")
POLES = {0: "active", 1: "passive"}
CIENCIA_PENDING = (
    "Este processo tem comunicação não lida no Tucujuris; os arquivos do movimento dela não foram abertos. A ciência "
    "só é registrada quando o advogado marca a comunicação como lida no portal (o conector nunca faz isso) ou pelo "
    "decurso do prazo de ciência tácita."
)

CIENCIA_LOCKED = (
    "Este processo tem comunicação não lida no Tucujuris; nada dele foi aberto. Abrir os autos ou os arquivos pode "
    "contar como ciência e iniciar o prazo. A ciência só é registrada no portal quando o advogado marca a comunicação "
    "como lida (o conector nunca faz isso) ou pelo decurso do prazo de ciência tácita."
)

CIENCIA_GIVEN = (
    "Foram abertos arquivos de comunicação não lida no Tucujuris: a leitura pode contar como ciência e iniciar o prazo. "
    "A comunicação continua como não lida no portal até o advogado marcá-la. Informe o usuário."
)


class CienciaPending(ValueError):
    """A process or a file with an unread comunicação: refused unless the caller acknowledges.

    ``ciencia`` is the block of the refused read: nothing was opened.
    """

    def __init__(self, message, ciencia):
        super().__init__(message)
        self.ciencia = ciencia


class ProcessNotFound(NotFound):
    pass


def cnj(number):
    """The formatted CNJ number of a TJAP process (J=8, TR=03); ``ValueError`` otherwise."""
    digits = re.sub(r"\D", "", number or "")
    if len(digits) != 20:
        raise ValueError("process_number must be a CNJ number such as 0000000-00.2026.8.03.0001")
    formatted = f"{digits[:7]}-{digits[7:9]}.{digits[9:13]}.{digits[13]}.{digits[14:16]}.{digits[16:]}"
    if digits[13:16] != "803":
        raise ValueError("Tucujuris serves TJAP processes only (CNJ segment .8.03.)")
    return formatted


def _text(value):
    return re.sub(r"\s+", " ", str(value)).strip() if value not in (None, "") else None


def _dated(item, *keys):
    """``responses.dated`` for the portal's ``AAAA-MM-DD HH:MM:SS`` too: ISO with a ``T``, the portal's text kept in
    ``<key>Text`` for one cycle (docs/padroes.md)."""
    for key in keys:
        value = item.get(key)
        if value is None:
            continue
        converted = PORTAL_DATETIME.sub(r"\1T\2", iso(value))
        if converted != value:
            item[f"{key}Text"] = value
        item[key] = converted
    return item


def _id(value):
    text = _text(value)
    return text if text and re.fullmatch(r"[0-9]{1,20}", text) else None


def _compact(mapping):
    return {key: value for key, value in mapping.items() if value not in (None, "", [], {})}


# --- Parsers ----------------------------------------------------------------------------------------------------------


def party(item):
    """A party of the header as ``{pole, role, name}`` (docs/padroes.md): ``tipo_parte`` 0/1 is the active/passive
    pole, any other value ``other``; a CPF written in the name is masked."""
    kind = item.get("tipo_parte")
    if isinstance(kind, str) and kind.strip().isdigit():
        kind = int(kind)
    return _compact(
        {
            "pole": POLES.get(kind, "other" if kind not in (None, "") else None),
            "role": _text(item.get("desc_tipo_parte")),
            "name": mask_cpf(_text(item.get("nome"))),
            "main": True if item.get("parteprincipal") else None,
        }
    )


def header(cabecalho):
    cabecalho = cabecalho or {}
    return _compact(
        {
            "processId": _id(cabecalho.get("id")),
            "processNumber": _text(cabecalho.get("numero_cnj")),
            "number": _text(cabecalho.get("numero_cnj")),
            "class": _text(cabecalho.get("classe")),
            "rite": _text(cabecalho.get("rito")),
            "district": _text(cabecalho.get("comarca")),
            "court": _text(cabecalho.get("lotacao")),
            "rapporteur": _text(cabecalho.get("relator")),
            "archived": bool(cabecalho.get("arquivado")),
            "sealed": bool(cabecalho.get("segredo_justica")),
            "electronic": bool(cabecalho.get("virtual")),
            "suspended": _text(cabecalho.get("autos_suspenso")),
            "parties": [party(item) for item in cabecalho.get("partes") or [] if isinstance(item, dict)],
        }
    )


def summary(item):
    """One entry of "Meus processos" (``buscar-autos-pesssoa-esta-envolvida``)."""
    result = header(item.get("cabecalho"))
    result.setdefault("processId", _id(item.get("id")))
    result.update(
        _compact(
            {
                "involvement": _text(item.get("descricao_envolvimento")),
                "lastMovement": _dated(
                    _compact(
                        {
                            "description": _text(item.get("ultimo_movimento_descricao")),
                            "date": _text(item.get("ultimo_movimento_dt_andamento")),
                        }
                    ),
                    "date",
                ),
                "nextDeadline": _dated(
                    _compact(
                        {
                            "date": _text(item.get("proximo_movimento_prazo")),
                            "recipient": _text(item.get("proximo_movimento_destinatario")),
                            "purpose": _text(item.get("proximo_movimento_finalidade")),
                        }
                    ),
                    "date",
                ),
            }
        )
    )
    return result


def cover(item, poles):
    """One row of ``detalhe.capa``: a party with its lawyers, its pole taken from the header party of the same name
    (``poles``); CPFs in the texts are masked."""
    name = mask_cpf(_text(item.get("nomeparte")))
    return _compact(
        {
            "pole": poles.get(name),
            "role": _text(item.get("tipoparte")),
            "name": name,
            "lawyersLabel": _text(item.get("titulo_documentos")),
            "lawyers": mask_cpf(_text(item.get("nome_adv"))),
        }
    )


def movement(item):
    return _compact(
        {
            "movementId": _id(item.get("id_pa")),
            "sequence": item.get("ordem"),
            "date": _text(item.get("dt_andamento_pa")),
            "description": _text(item.get("descricao_pa")),
            "complement": _text(item.get("complemento_pa")),
            "deadline": _text(item.get("dt_prazo_pa")),
            "fileCount": item.get("qtd_anexo") or None,
            "cancelled": True if item.get("cancelado") else None,
        }
    )


def index_files(anexos):
    """``{documentId: file}`` for the attachments of a process or movement, in portal order.

    The id is the attachment's own ``id`` (the row id when it has none); a repeated id gets a ``-2``, ``-3`` suffix.
    """
    files, seen = {}, {}
    for anexo in anexos or []:
        if not isinstance(anexo, dict):
            continue
        base = _id(anexo.get("id")) or _id(anexo.get("id_tabela"))
        if base is None:
            continue
        seen[base] = seen.get(base, 0) + 1
        identifier = base if seen[base] == 1 else f"{base}-{seen[base]}"
        stream = _text(anexo.get("link_stream"))
        if stream and (stream.startswith(("http:", "https:", "//")) or ".." in stream):
            stream = None  # only repository paths on the portal's own host are followed
        files[identifier] = {
            "id": identifier,
            "name": _text(anexo.get("nome_anexo")) or _text(anexo.get("nome_arquivo")) or identifier,
            "movementId": _id(anexo.get("id_movimento")) or _id((anexo.get("movimento") or {}).get("id_pa")),
            "date": _text(anexo.get("dt_movimento")),
            "extension": _text(anexo.get("extensao_arquivo")),
            "table": _text(anexo.get("nome_tabela")),
            "row": _text(anexo.get("id_tabela")),
            "column": _text(anexo.get("nome_campo_anexo")),
            "key": _text(anexo.get("chave_consumo")),
            "stream": stream,
            "external": bool(anexo.get("midia_fora_do_tucujuris")) or bool(anexo.get("url_arquivo") and not stream),
        }
    return files


def held(file, process):
    """Whether opening ``file`` may open the act of an unread comunicação of ``process``: it belongs to the movement
    of one, or the link cannot be ruled out (the file has no movement, or an unread comunicação names none)."""
    movements = {item.get("movementId") for item in process["_unread"]}
    return bool(movements) and (file["movementId"] is None or file["movementId"] in movements or None in movements)


def public_file(file, process):
    return _compact(
        {
            "documentId": file["id"],
            "name": file["name"],
            "movementId": file["movementId"],
            "date": file["date"],
            "extension": file["extension"],
            "outsideTucujuris": True if file["external"] else None,
            "pendingCiencia": True if held(file, process) else None,
        }
    )


def comunicacao(item):
    read = bool(item.get("dt_intimacao"))
    return _compact(
        {
            "intimacaoId": _id(item.get("autos_pessoa_intimacao_id")),
            "type": _text(item.get("descricao_tipo_notificacao")),
            "processId": _id(item.get("processo_id")),
            "number": _text(item.get("numero_cnj")),
            "movementId": _id(item.get("id_movimento_origem")),
            "movementSequence": item.get("ordem_movimento_origem"),
            "registeredAt": _text(item.get("dt_cad")),
            "cienciaAt": _text(item.get("dt_intimacao")),
            "deadline": _text(item.get("dt_prazo_movimento_comunicacao")),
            "object": _text(item.get("objeto_notificacao")),
            "fileCount": item.get("qtd_anexos_movimento_origem") or None,
            "read": read,
        }
    )


# --- Reads ------------------------------------------------------------------------------------------------------------


def my_processes(session, archived=False):
    """The processes the account is involved in ("Meus processos"), as the page filters them."""
    items = client.get(
        session,
        "autos/buscar-autos-pesssoa-esta-envolvida",
        {"situacao_processo": 1 if archived else 0},
        page="processos-envolvido/processos-envolvido.html",
    )
    result = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        is_archived = bool((item.get("cabecalho") or {}).get("arquivado"))
        if is_archived == archived:
            result.append(item)
    return result


def _digits(number):
    return re.sub(r"\D", "", number or "")


def find_process(session, number):
    """``(autos_id, chave_consumo)`` for a CNJ number: the account's own processes first, then the public search."""
    wanted = _digits(number)
    cached = session.cache.get(wanted)
    if cached:
        return cached
    for archived in (False, True):
        for item in my_processes(session, archived):
            if _digits((item.get("cabecalho") or {}).get("numero_cnj")) == wanted:
                found = (_id(item.get("id")) or _id((item.get("cabecalho") or {}).get("id")), None)
                if found[0]:
                    session.cache[wanted] = found
                    return found
    if session.passe is None:
        session.passe = client.get(session, "publico/buscar-passe-captcha") or ""
    if not session.passe:
        raise ProcessNotFound(
            f"{number} is not among this account's processes, and Tucujuris asks a CAPTCHA for any other search"
        )
    data = client.get(
        session,
        "publico/buscar-autos-consulta-publica",
        {"numero_unico": number, "situacao_processo": "", "captcha": session.passe},
        page="consultar-processo/consultar-processo.html",
    )
    for item in (data or {}).get("autos") or []:
        cabecalho = item.get("cabecalho") or {}
        if _digits(cabecalho.get("numero_cnj")) == wanted:
            found = (_id(item.get("id")) or _id(cabecalho.get("id")), _text(item.get("chave_consumo")))
            if found[0]:
                session.cache[wanted] = found
                return found
    raise ProcessNotFound(f"{number} was not found in Tucujuris")


def _consulta(session, path, autos_id, key, **extra):
    data = client.get(
        session,
        path,
        {"autos_id": autos_id, "chave_consumo": key, **extra},
        page="detalhes-processo/detalhes-processo.html",
    )
    if isinstance(data, dict) and data.get("requer_chave_consumo"):
        raise client.TucujurisError("Tucujuris asks a CAPTCHA to open this process; the connector never solves one")
    return data or {}


def pending_comunicacoes(session, number):
    """Unread comunicações of one process (``situacao=porprocesso``); a GET, never the "Marcar como lido" POST.

    The ciência lock fails closed: an answer that is not a list of objects is a ``TucujurisError``, never "none unread".
    """
    items = client.get(
        session,
        "comunicacoes-processuais/buscar-comunicacoes",
        {"situacao": "porprocesso", "numero_unico": number},
        page="comunicacoes-processuais/comunicacoes-processuais.html",
    )
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise client.TucujurisError(
            "Tucujuris answered the process' comunicações in an unexpected layout, so the ciência could not be "
            "checked; nothing of the process was opened"
        )
    wanted = _digits(number)
    return [item for item in items if not item.get("dt_intimacao") and _digits(item.get("numero_cnj")) in ("", wanted)]


def load_process(session, process_number, documents=True, *, allow_pending=False):
    """``(process, files, pending_movement_ids)`` for one process.

    The unread comunicações are read first: with any and without ``allow_pending``, ``CienciaPending`` is raised
    before the process is looked up or any of its details is opened.
    """
    number = cnj(process_number)
    unread = pending_comunicacoes(session, number)
    if unread and not allow_pending:
        raise CienciaPending(
            f"{number} has an unread comunicação in Tucujuris. Nothing of the process was opened: opening it may count "
            f"as ciência and start the deadline. {ciencia.AUTHORIZATION}.",
            ciencia.report(ciencia.PENDING, CIENCIA_LOCKED, [comunicacao(item) for item in unread]),
        )
    autos_id, key = find_process(session, number)
    detail = _consulta(session, "publico/buscar-detalhes-autos-consulta-publica", autos_id, key)
    movements = detail.get("movimentos")
    if movements is None:
        movements = _consulta(session, "publico/buscar-movimentos-autos-consulta-publica", autos_id, key).get(
            "movimentos"
        )
    process = header(detail.get("cabecalho"))
    process.setdefault("processNumber", number)
    process.setdefault("number", number)
    process.setdefault("processId", autos_id)
    poles = {item["name"]: item.get("pole") for item in process.get("parties", []) if item.get("name")}
    cover_rows = [cover(row, poles) for row in detail.get("capa") or [] if isinstance(row, dict)]
    if cover_rows:
        process["parties"] = cover_rows
    process["movements"] = [movement(item) for item in movements or [] if isinstance(item, dict)]
    pending = {_id(item.get("id_movimento_origem")) for item in unread} - {None}
    files, suppressed = {}, None
    if documents:
        data = _consulta(session, "publico/buscar-anexos-processo-consulta-publica", autos_id, key)
        files = index_files(data.get("anexos"))
        suppressed = data.get("total_anexos_suprimidos") or None
    for item in process["movements"]:
        if item.get("movementId") in pending:
            item["pendingCiencia"] = True
    process["pendingCienciaMovements"] = sorted(pending)
    if suppressed:
        process["suppressedFiles"] = suppressed
    process["_autos"] = (autos_id, key)
    process["_unread"] = [comunicacao(item) for item in unread]
    return process, files, pending


def ciencia_of(process, opened=()):
    """The ``ciencia`` block of a read that opened the files ``opened`` of this process."""
    movements = {file["movementId"] for file in opened if held(file, process)}
    given = [
        item
        for item in process["_unread"]
        if movements and (None in movements or item.get("movementId") in movements or not item.get("movementId"))
    ]
    if given:
        return ciencia.report(ciencia.GIVEN, CIENCIA_GIVEN, given)
    if process["_unread"]:
        return ciencia.report(ciencia.PENDING, CIENCIA_PENDING, process["_unread"])
    return ciencia.report(ciencia.NONE)


def movement_files(session, process, movement_id):
    autos_id, key = process["_autos"]
    data = _consulta(
        session, "publico/buscar-anexos-movimento-consulta-publica", autos_id, key, movimento_id=movement_id
    )
    return index_files(data.get("anexos"))


def file_format(content, content_type):
    if content.lstrip().startswith(b"%PDF-") or "pdf" in (content_type or "").casefold():
        return "pdf"
    return "html" if "html" in (content_type or "").casefold() else "other"


def _selected(process, files, document_ids, acknowledge):
    validate_document_ids(document_ids, pattern=DOCUMENT_ID)
    if any(identifier not in files for identifier in document_ids):
        raise ValueError("Selected document ID is not in this process")
    blocked = [identifier for identifier in document_ids if held(files[identifier], process)]
    if blocked and not acknowledge:
        raise CienciaPending(
            f"document(s) {', '.join(blocked)} may be the act of an unread comunicação (its movement, or no movement "
            "to rule it out). Nothing was opened. "
            f"Reading them may count as ciência and start the deadline. {ciencia.AUTHORIZATION}.",
            ciencia_of(process),
        )
    return [files[identifier] for identifier in document_ids]


def read_documents(session, process_number, document_ids, *, acknowledge_ciencia=False):
    process, files, _ = load_process(session, process_number, allow_pending=acknowledge_ciencia)
    results = []
    selected = _selected(process, files, document_ids, acknowledge_ciencia)
    for file in selected:
        result = {"documentId": file["id"], "name": file["name"], "movementId": file["movementId"]}
        results.append(result)
        content, content_type = client.download(session, file)
        if content is None:
            result["extractionStatus"] = content_type
            continue
        status, text = extract_document_text(content, content_type, process["number"], allow_unnumbered=True)
        if status == "session_expired":
            raise client.TucujurisSessionExpired("Tucujuris answered its login page instead of a document")
        result.update(
            {
                "extractionStatus": status,
                "format": file_format(content, content_type),
                "bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                "text": text[:MAX_TEXT_CHARACTERS],
                "textTruncated": len(text) > MAX_TEXT_CHARACTERS,
            }
        )
    return process["number"], results, ciencia_of(process, selected)


def download_document(session, process_number, document_id, *, acknowledge_ciencia=False):
    process, files, _ = load_process(session, process_number, allow_pending=acknowledge_ciencia)
    (file,) = _selected(process, files, [document_id], acknowledge_ciencia)
    content, content_type = client.download(session, file)
    result = {
        "documentId": file["id"],
        "name": file["name"],
        "movementId": file["movementId"],
        "ciencia": ciencia_of(process, [file]),
    }
    if content is None:
        return {**result, "saved": False, "reason": content_type}
    kind = file_format(content, content_type)
    status, _ = extract_document_text(content, content_type, process["number"], allow_unnumbered=True)
    if status == "session_expired":
        raise client.TucujurisSessionExpired("Tucujuris answered its login page instead of a document")
    result.update(
        {
            "format": kind,
            "bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "extractionStatus": status,
        }
    )
    if status == "access_denied":
        return {**result, "saved": False}
    extension = {"pdf": "pdf", "html": "html"}.get(kind, (file["extension"] or "bin").lower()[:5])
    if not re.fullmatch(r"[a-z0-9]{1,5}", extension):
        extension = "bin"
    result["savedAs"] = save_document(f"{_digits(process['number'])}_{file['id']}.{extension}", content)
    result["saved"] = True
    return result


def comunicacoes(session, situacao="naolidas", periodo="ultimos10dias", process_number=None):
    """Comunicações processuais (intimações, citações, ...) addressed to the account. Listing never marks them read."""
    page = "comunicacoes-processuais/comunicacoes-processuais.html"
    if process_number:
        number = cnj(process_number)
        items = client.get(
            session, "comunicacoes-processuais/buscar-comunicacoes", {"situacao": "porprocesso", "numero_unico": number},
            page=page,
        )  # fmt: skip
        listed = [comunicacao(item) for item in items or [] if isinstance(item, dict)]
        return {"processNumber": number, "comunicacoes": listed}
    if situacao not in SITUATIONS:
        raise ValueError(f"situacao must be one of {', '.join(SITUATIONS)}")
    month = MONTH.fullmatch(periodo or "")
    if periodo not in PERIODS and not month:
        raise ValueError("periodo must be hoje, ontem, ultimos10dias or a month YYYY-MM")
    portal_period = f"{month.group(1)}-{month.group(2)}-01" if month else periodo
    counts = client.get(
        session, "comunicacoes-processuais/buscar-periodos-comunicacoes", {"situacao": situacao}, page=page
    )
    types = client.get(
        session,
        "comunicacoes-processuais/buscar-tipos-comunicacao-periodo",
        {"situacao": situacao, "periodo": portal_period},
        page=page,
    )
    codes = [item.get("codigo_tipo_notificacao") for item in types or [] if isinstance(item, dict)]
    codes = [code for code in codes if code not in (None, "")]
    items = []
    if codes:
        items = client.get(
            session,
            "comunicacoes-processuais/buscar-comunicacoes",
            {"situacao": situacao, "periodo": portal_period, "tipos": codes},
            page=page,
        )
    return {
        "situacao": situacao,
        "periodo": periodo,
        "counts": {key: value for key, value in (counts or {}).items() if key in PERIODS}
        if isinstance(counts, dict)
        else {},
        "types": [
            _compact({"type": _text(item.get("descricao_tipo_notificacao")), "count": item.get("qtd")})
            for item in types or []
            if isinstance(item, dict)
        ],
        "comunicacoes": [comunicacao(item) for item in items or [] if isinstance(item, dict)],
    }


def portal_key():
    return portals.tucujuris(client.PORTAL).key
