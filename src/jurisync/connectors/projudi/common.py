"""The common answer format of the Projudi tools (docs/padroes.md, section 6), the same as the PJe and Eproc ones.

The adapters keep the portal's own shapes, which their ciência checks read (Brazilian dates, ``partes`` by role, the
short TJGO number). What a tool returns goes through here: ``processNumber`` on every item of a process (the CNJ; on
TJGO lists, which show only the short number, that number, with ``shortNumber``), ISO dates with ``<field>Text``
keeping the portal's text for one cycle, empty dates as null, parties as ``[{pole, role, name}]`` with any CPF masked,
and the list envelope (``returned``, ``total``, ``next``) within the answer budget.
"""

import re

from jurisync.connectors.projudi import tjgo_desk
from jurisync.core.redaction import mask_cpf
from jurisync.core.responses import BUDGET, compact, dated

# Every date a Projudi row or process carries, in any portal. A key holding something else (a flag, a duration) is
# left alone: only text or null is converted.
DATES = (
    "date",
    "postagem",
    "dataIntimacao",
    "distribuicao",
    "arquivamento",
    "dataEnvio",
    "ultimoDia",
    "inicioPrazo",
    "finalPrazo",
    "djen",
    "leituraAutomatica",
    "dataHora",
    "movementDate",
    "publication",
    "deadline",
    "distributedAt",
    "dataLeitura",
    "dataCumprimento",
    "dataDecurso",
    "dataRenuncia",
    "dataInterrupcao",
    "dataRealizacao",
    "dataGeracao",
)
NESTED = ("intimacoes", "sessoes", "publicacoes")
CNJ = re.compile(r"\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4}")
DIGITS = re.compile(r"\d{20}")
ROLE_POLES = (
    (
        "passive",
        re.compile(
            r"\b(?:r[ée]u?s?|requerid[oa]s?|executad[oa]s?|promovid[oa]s?|reclamad[oa]s?|embargad[oa]s?|impetrad[oa]s?|"
            r"apelad[oa]s?|agravad[oa]s?|recorrid[oa]s?|querelad[oa]s?|demandad[oa]s?|suscitad[oa]s?|acusad[oa]s?|"
            r"denunciad[oa]s?|investigad[oa]s?|autoridade coatora|passivo)\b",
            re.I,
        ),
    ),
    (
        "active",
        re.compile(
            r"\b(?:autor(?:a|es|as)?|requerentes?|exequentes?|promoventes?|reclamantes?|embargantes?|impetrantes?|"
            r"apelantes?|agravantes?|recorrentes?|querelantes?|demandantes?|suscitantes?|ativo)\b",
            re.I,
        ),
    ),
)
# Room left for what the tool adds after the rows are fitted (portal, success, notice).
MARGIN = 5_000


def pole(role):
    """``active``, ``passive`` or ``other`` from a Projudi role ("Polo Ativo | Autor", "Promovido", "Recorrente")."""
    for name, pattern in ROLE_POLES:
        if pattern.search(role or ""):
            return name
    return "other"


def party(role, name, **extra):
    return {"pole": pole(role), "role": role or None, "name": mask_cpf(name), **extra}


def dates(item):
    """``item`` with its dates in ISO (``responses.dated``), nested intimações, sessions and publications included."""
    dated(item, *(key for key in DATES if isinstance(item.get(key), str) or (key in item and item[key] is None)))
    for key in NESTED:
        for nested in item.get(key) or []:
            if isinstance(nested, dict):
                dates(nested)
    return item


def number_fields(value):
    """``{processNumber[, shortNumber]}`` of a number as a Projudi list shows it: a CNJ (with or without punctuation)
    as is; TJGO's short ``NNNNNNN-DD`` or ``NNNNNNN.DD`` as ``NNNNNNN-DD`` in both keys (the tools accept it)."""
    text = " ".join(str(value or "").split())
    found = CNJ.search(text)
    if found:
        return {"processNumber": found.group(0)}
    if DIGITS.fullmatch(text):
        return {"processNumber": f"{text[:7]}-{text[7:9]}.{text[9:13]}.{text[13]}.{text[14:16]}.{text[16:]}"}
    key = tjgo_desk.process_key(text)
    if key is None:
        return {"processNumber": text or None}
    short = f"{key[0]:07d}-{key[1]:02d}"
    return {"processNumber": short, "shortNumber": short}


def short_number(number):
    """The TJGO short number (``NNNNNNN-DD``) of a CNJ number."""
    key = tjgo_desk.process_key(number)
    return f"{key[0]:07d}-{key[1]:02d}" if key else None


def row(item):
    """One list row in the common format: ``processNumber``, ISO dates and ``parties`` beside the portal's ``partes``
    (kept for one cycle). TJGO rows name their process in ``process`` (Diário) or ``number`` (own processes)."""
    item = dict(item)
    if not item.get("processNumber"):
        item.update(number_fields(item.get("process") or item.get("number")))
    if isinstance(item.get("partes"), list):
        item["parties"] = [
            party(entry.get("role"), name) for entry in item["partes"] for name in entry.get("names") or []
        ]
    elif isinstance(item.get("parties"), list):
        item["parties"] = [party(entry.get("role"), entry.get("name")) for entry in item["parties"]]
    return dates(item)


def process(result):
    """A process answer (``projudi_get_process``) in the common format: ``processNumber`` (``number`` kept for one
    cycle), ``shortNumber`` on TJGO, parties with their pole and ISO dates in movements and in the recurso's lists."""
    number = result.get("number")
    result["processNumber"] = number
    if result.get("portal") == "tjgo-1g":
        result["shortNumber"] = short_number(number)
    result["parties"] = [
        party(entry.get("role"), entry.get("name"), **{k: v for k, v in entry.items() if k not in ("role", "name")})
        for entry in result.get("parties") or []
    ]
    for movement in result.get("movements") or []:
        dates(movement)
    for key in NESTED:
        for item in result.get(key) or []:
            dates(item)
    return result


def fit(result, owners, offset=0):
    """Keep, from ``offset``, the rows that fit the answer budget: ``owners`` is ``[(dict, key)]``, each ``dict[key]``
    a row list inside ``result``, in reading order. Lists are cut in place and an owner other than ``result`` that
    counts its rows (``returned``) gets the count shown. Returns ``(shown, cut)``: cut when rows were left out."""
    rows = [list(owner[key]) for owner, key in owners]
    for owner, key in owners:
        owner[key] = []
    size, skip, shown, cut = len(compact(result)), offset, 0, False
    for (owner, key), original in zip(owners, rows, strict=True):
        for item in original:
            if skip:
                skip -= 1
                continue
            size += len(compact(item)) + 1
            if cut or (shown and size > BUDGET - MARGIN):
                cut = True
                break
            owner[key].append(item)
            shown += 1
    for owner, key in owners:
        if owner is not result and "returned" in owner:
            owner["returned"] = len(owner[key])
    return shown, cut


def more_pages(groups, max_pages, limit=50):
    """``{"maxPages": n}`` when a group read short of its pages has more than ``max_pages`` and a larger value reaches
    them (``pages``: the pages the portal's count needs); None otherwise."""
    wanted = max((group.get("pages") or 0 for group in groups if not group.get("complete")), default=0)
    if wanted <= max_pages or max_pages >= limit:
        return None
    return {"maxPages": min(wanted, limit)}


def envelope(result, owners, *, offset=0, total=None, deeper=None):
    """The list envelope over the rows of ``owners`` (see ``fit``): ``returned`` rows in this answer, the portal's
    ``total``, and ``next``: ``{"offset": n}`` for the rows read that did not fit, else ``deeper`` (more pages), with
    the offset back to 0."""
    shown, cut = fit(result, owners, offset)
    if cut:
        more = {"offset": offset + shown}
    else:
        more = deeper and {**deeper, **({"offset": 0} if offset else {})}
    result.update(returned=shown, total=total, next=more)
    return result
