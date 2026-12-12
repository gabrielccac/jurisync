"""tjnet processes: a TJSE process read through the JSON API the Portal do Advogado opens to the lawyer (``client``).

The API answers what the TJSE's own viewer ("Processo Materializado") shows: the process (class, subjects, court,
dates, value, flags), each party by id, every movement and each movement's attachments, and a document's file by its
hash. Only what an agent needs is kept: a party's name, role, pole, masked CPF and lawyers, never its address, e-mail,
birth date or parents' names.

Ciência. The TJSE publishes its intimações in the DJEN (the portal's own notices say so and its menu has no intimações
list); whether reading a document through this API registers anything in the portal was not seen, so the reads answer
``desconhecida`` and point to the DJEN, where the intimação and its deadline are.
"""

import hashlib
import re
import unicodedata

from bs4 import BeautifulSoup

from jurisync.connectors.tjnet import client
from jurisync.core import ciencia, cnj
from jurisync.core.document_text import extract_document_text
from jurisync.core.documents_dir import save_document
from jurisync.core.errors import InputError, NotFound
from jurisync.core.redaction import mask_cpf
from jurisync.core.responses import capped_text

MAX_TEXT_CHARACTERS = 60_000
MAX_DOCUMENTS = 5
MAX_MOVEMENTS = 100
MAX_MOVEMENTS_WITH_DOCUMENTS = 40  # newest movements whose attachments are listed (one API call each)
DOCUMENT_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
FLAGS = {
    "sigiloso": "sealed",
    "segredoJustica": "secrecy",
    "idoso": "elderly",
    "prioridadeMaxima": "maxPriority",
    "penhora": "attachment",
    "transitoJulgado": "finalJudgment",
    "virtual": "electronic",
    "redistribuido": "redistributed",
}
ACTIVE = (
    "autor", "requerente", "exequente", "impetrante", "reclamante", "apelante", "agravante", "embargante",
    "recorrente", "demandante", "promovente", "querelante", "credor", "suscitante",
)  # fmt: skip
PASSIVE = (
    "reu", "requerido", "executado", "impetrado", "reclamado", "apelado", "agravado", "embargado", "recorrido",
    "demandado", "promovido", "querelado", "devedor", "suscitado",
)  # fmt: skip
CIENCIA_AVISO = (
    "O TJSE publica as intimações no DJEN: confira lá (djen_*) se há intimação pendente deste processo e o prazo. Não "
    "foi verificado se a leitura do documento pela API do processo registra algo no Portal do Advogado."
)


def number_of(value):
    """The formatted CNJ of a TJSE process (J=8, TR=25), from the number with or without punctuation."""
    number = cnj.mask(value)
    if not number or not re.fullmatch(client.TJSE_NUMBER, number):
        raise InputError("process_number must be a TJSE CNJ number (NNNNNNN-DD.AAAA.8.25.OOOO)")
    return number


def _json(session, url, number):
    response = client.api_get(session, url, number)
    if response.status_code == 404:
        raise NotFound(f"the TJSE API has no process {number} (or none of what was asked of it)")
    if response.status_code != 200:
        raise client.TjnetError(f"the TJSE process API answered HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError:
        raise client.TjnetError("the TJSE process API answered without JSON") from None


def _name(value):
    return (value or {}).get("descricao") if isinstance(value, dict) else None


def _text(value):
    return " ".join(BeautifulSoup(value or "", "html.parser").get_text(" ").split())


def pole(role):
    """``active``, ``passive`` or ``other`` from the role's first word (Autor, Réu, Exequente...)."""
    plain = unicodedata.normalize("NFKD", role or "").encode("ascii", "ignore").decode("ascii").lower()
    if plain.startswith(ACTIVE):
        return "active"
    if plain.startswith(PASSIVE):
        return "passive"
    return "other"


def party(data):
    person = data.get("parte") or {}
    role = _name(data.get("tipo"))
    lawyers = []
    for entry in data.get("advogados") or []:
        lawyer = entry.get("advogado") or {}
        oab = "/".join(part for part in (lawyer.get("oab"), lawyer.get("ufOab")) if part)
        lawyers.append({key: value for key, value in (("name", lawyer.get("nome")), ("oab", oab or None)) if value})
    found = {
        "pole": pole(role),
        "role": role,
        "name": person.get("nome") or person.get("razaoSocial"),
        "taxId": mask_cpf(person.get("numeroCpfCnpj")) or None,
        "lawyers": lawyers,
    }
    return {key: value for key, value in found.items() if value not in (None, "", [])}


def movement(data):
    date, hour = data.get("data"), data.get("hora")
    found = {
        "movementId": data.get("id"),
        "date": f"{date}T{hour}" if date and hour else date,
        "description": _text(data.get("texto")),
        "type": _name(data.get("tipoMovimento")),
        "typeCNJ": _name(data.get("tipoMovimentoCNJ")),
        "destination": _name(data.get("destino")),
        "hasDocuments": bool(data.get("anexos")),
    }
    return {key: value for key, value in found.items() if value not in (None, "")}


def document(data, movement_id):
    found = {
        "documentId": data.get("hash"),
        "movementId": movement_id,
        "name": data.get("nomeArquivo"),
        "type": _name(data.get("tipo")),
        "description": data.get("descricao"),
        "date": data.get("data"),
    }
    return {key: value for key, value in found.items() if value not in (None, "")}


def get_process(
    session,
    process_number,
    include_documents=False,
    max_movements=MAX_MOVEMENTS,
    *,
    include_parties=True,
    max_document_movements=MAX_MOVEMENTS_WITH_DOCUMENTS,
):
    """The process, its parties and its newest ``max_movements`` movements; with ``include_documents``, the
    attachments of the newest movements that have any (``MAX_MOVEMENTS_WITH_DOCUMENTS``)."""
    if not 1 <= max_document_movements <= MAX_MOVEMENTS_WITH_DOCUMENTS:
        raise ValueError("Invalid number of movements with documents")
    number = number_of(process_number)
    base = f"{client.LEGACY_API}/processos/{number}"
    data = _json(session, base, number)
    competence = data.get("competencia") or {}
    result = {
        "number": data.get("numeroUnico") or number,
        "class": _name(data.get("classe")),
        "classCNJ": _name(data.get("classeCNJ")),
        "area": _name(data.get("materia")),
        "action": _name(data.get("acao")),
        "subjects": [
            {"name": _name(item), **({"main": True} if item.get("assuntoPrincipal") else {})}
            for item in data.get("assuntos") or []
        ],
        "court": _name(competence),
        "district": _name(competence.get("comarca")),
        "location": _name(data.get("ultimoDestino")),
        "distributedAt": data.get("dataDistribuicao"),
        "judgedAt": data.get("dataJulgamento"),
        "value": data.get("valorCausa"),
        "flags": [name for key, name in FLAGS.items() if data.get(key)],
    }
    if include_parties:
        result["parties"] = [
            party(_json(session, f"{base}/partes/{item}", number)) for item in data.get("processoPartes") or []
        ]
    movements = sorted(
        (movement(item) for item in _json(session, f"{base}/movimentos", number) or []),
        key=lambda item: (item.get("date") or "", item.get("movementId") or 0),
        reverse=True,
    )
    result["movementCount"] = len(movements)
    result["movements"] = movements[:max_movements]
    if len(movements) > max_movements:
        result["movementsTruncated"] = True
    if include_documents:
        with_files = [item["movementId"] for item in movements if item.get("hasDocuments")]
        documents = []
        for movement_id in with_files[:max_document_movements]:
            for item in _json(session, f"{base}/movimentos/{movement_id}/anexos", number) or []:
                documents.append(document(item, movement_id))
        result["documentCount"] = len(documents)
        result["documents"] = documents
        if len(with_files) > max_document_movements:
            result["documentsTruncated"] = (
                f"attachments of the newest {max_document_movements} of {len(with_files)} movements with files"
            )
    return {key: value for key, value in result.items() if value not in (None, "", [])}


def validate_document_ids(document_ids):
    wrong = [value for value in document_ids if not DOCUMENT_ID.fullmatch(value or "")]
    if wrong:
        raise InputError("document_ids are the documentId values tjnet_get_process lists (36-character ids)")


def fetch(session, number, document_id):
    """``(content, content_type)`` of one document's file."""
    response = client.api_get(session, f"{client.DOCUMENT_API}/documentos/{document_id}", number, accept="*/*")
    if response.status_code == 404:
        raise NotFound(f"the TJSE has no document {document_id}")
    if response.status_code != 200:
        raise client.TjnetError(f"the TJSE document API answered HTTP {response.status_code}")
    return response.content, response.headers.get("content-type") or ""


def file_format(content, content_type):
    if content.lstrip().startswith(b"%PDF-") or "pdf" in content_type.lower():
        return "pdf"
    if "html" in content_type.lower():
        return "html"
    return "other"


def _described(content, content_type, number):
    status, text = extract_document_text(content, content_type, number, allow_unnumbered=True)
    return (
        status,
        text,
        {
            "format": file_format(content, content_type),
            "bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "extractionStatus": status,
        },
    )


def read_documents(session, process_number, document_ids):
    """``(number, documents, ciencia block)``: the text of 1-5 documents of a process."""
    number = number_of(process_number)
    validate_document_ids(document_ids)
    documents = []
    for document_id in dict.fromkeys(document_ids):
        content, content_type = fetch(session, number, document_id)
        _, text, described = _described(content, content_type, number)
        documents.append(
            {
                "documentId": document_id,
                **described,
                **capped_text(text, MAX_TEXT_CHARACTERS),
            }
        )
    return number, documents, ciencia.report(ciencia.UNKNOWN, CIENCIA_AVISO)


def download_document(session, process_number, document_id):
    """Save one document of a process in the shared documents folder."""
    number = number_of(process_number)
    validate_document_ids([document_id])
    content, content_type = fetch(session, number, document_id)
    status, _, described = _described(content, content_type, number)
    result = {"documentId": document_id, **described, "ciencia": ciencia.report(ciencia.UNKNOWN, CIENCIA_AVISO)}
    if status == "session_expired":
        raise client.TjnetSessionExpired("the TJSE answered a login page instead of the document")
    extension = {"pdf": "pdf", "html": "html"}.get(described["format"], "bin")
    result["savedAs"] = save_document(f"{cnj.digits(number)}_{document_id[:8]}.{extension}", content)
    result["saved"] = True
    return result
