"""STJ CPE JSON → the connector's output shapes, and the process identifiers it accepts.

The CPE answers JSON; these functions keep the fields a lawyer reads and drop the rest (party CPF/CNPJ, internal
sequence numbers that only feed other CPE calls, the registration data of the logged-in lawyer).

Dates go out in the common format (docs/padroes.md): ISO in Brasília time, null when empty, and for one cycle the
portal's own text in ``<field>Text`` when the value changed. The lists stamp UTC (``2026-10-22T03:00:00.000+0000`` is
midnight in Brasília), so a phase stamped after 21h is the next day in UTC; the cover and the phases send local time.
"""

import re
from datetime import datetime, timedelta, timezone

from jurisync.core.redaction import mask_cpf
from jurisync.core.responses import iso

CNJ_DIGITS = re.compile(r"\d{20}")
CNJ_MASK = re.compile(r"(\d{7})-(\d{2})\.(\d{4})\.(\d)\.(\d{2})\.(\d{4})")
REGISTRO = re.compile(r"(\d{4})/?(\d{7})-?(\d)")
CLASS_NUMBER = re.compile(r"([A-Za-z][A-Za-z ]{0,15}?)\s*(\d{1,9})(?:\s*/\s*[A-Za-z]{2})?")
STATUS = {"active": "S", "closed": "N", "all": "T"}
BRASILIA = timezone(timedelta(hours=-3))  # no daylight saving since 2019
WITH_OFFSET = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})")
LOCAL = re.compile(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2})?)(?:\.\d+)?")
POLES = {"A": "active", "R": "passive"}


def classify(value):
    """``("cnj", digits)``, ``("registro", 12 digits)`` or ``("classe", (sigla, numero))`` for a process reference.

    Accepts a CNJ number (masked or 20 digits), an STJ registration (``2026/0000001-0`` or 12 digits) or a class and
    number (``AREsp 9000002``, ``REsp 1234567/SP``).
    """
    text = (value or "").strip()
    compact = re.sub(r"[\s.\-/]", "", text)
    if CNJ_DIGITS.fullmatch(compact) or CNJ_MASK.fullmatch(text):
        return "cnj", re.sub(r"\D", "", text)
    if re.fullmatch(r"\d{12}", compact) or REGISTRO.fullmatch(text):
        return "registro", re.sub(r"\D", "", text)
    match = CLASS_NUMBER.fullmatch(text)
    if match:
        return "classe", (match.group(1).replace(" ", ""), match.group(2))
    raise ValueError(
        "process must be a CNJ number, an STJ registration (2026/0000001-0) or a class and number (AREsp 9000002)"
    )


def mask_cnj(digits):
    digits = re.sub(r"\D", "", digits or "")
    if len(digits) != 20:
        return digits or None
    return f"{digits[:7]}-{digits[7:9]}.{digits[9:13]}.{digits[13]}.{digits[14:16]}.{digits[16:]}"


def mask_registro(digits):
    digits = re.sub(r"\D", "", digits or "")
    return f"{digits[:4]}/{digits[4:11]}-{digits[11:]}" if len(digits) == 12 else digits


def require_registro(value):
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) != 12:
        raise ValueError("STJ registration must have 12 digits")
    return digits


def record(row):
    """One ``getNumeroRegistro*`` answer row."""
    return {
        "registro": mask_registro(row.get("numeroRegistro")),
        "process": f"{row.get('siglaClasse', '')} {row.get('numeroProcessoClasse', '')}".strip(),
        "uf": row.get("uf"),
        "cnj": mask_cnj(row.get("numeroUnico")),
    }


def instant(value):
    """A CPE date or timestamp as ISO in Brasília time (``YYYY-MM-DD`` or ``YYYY-MM-DDTHH:MM:SS``); empty -> None.

    A timestamp with an offset (the lists' UTC) is moved to Brasília; one without (cover, phases) is already local.
    ``DD/MM/AAAA`` goes through ``responses.iso``; any other text is kept as is.
    """
    text = str(value or "").strip()
    if not text:
        return None
    if WITH_OFFSET.fullmatch(text):
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return text
        return moment.astimezone(BRASILIA).replace(tzinfo=None).isoformat(timespec="seconds")
    match = LOCAL.fullmatch(text)
    if match:
        clock = match[2] if len(match[2]) == 8 else f"{match[2]}:00"
        return f"{match[1]}T{clock}"
    return iso(text)


def local_date(value):
    """The Brasília day of a CPE date or timestamp (``instant``), or None."""
    moment = instant(value)
    return moment[:10] if moment and re.match(r"\d{4}-\d{2}-\d{2}", moment) else moment


def dated(item, key, value, convert=instant):
    """Set ``item[key]`` to the converted date; the portal's text stays in ``<key>Text`` for one cycle when it differs."""
    item[key] = convert(value)
    if value not in (None, "") and item[key] != value:
        item[f"{key}Text"] = value
    return item


def party(pole, role, name):
    return {"pole": pole, "role": role, "name": mask_cpf(name)}


def process_row(row):
    """One row of the "my processes" list. ``cnj``, ``plaintiff`` and ``defendant`` stay for one cycle."""
    number = mask_cnj(row.get("numeroUnico"))
    item = {
        "processNumber": number,
        "registro": mask_registro(row.get("numeroRegistro")),
        "process": row.get("processo"),
        "cnj": number,
        "active": row.get("tramitando") == "S",
        "parties": [
            party(pole, None, row.get(key))
            for pole, key in (("active", "nomeParteAutora"), ("passive", "nomeParteRe"))
            if row.get(key)
        ],
        "plaintiff": mask_cpf(row.get("nomeParteAutora")),
        "defendant": mask_cpf(row.get("nomeParteRe")),
        "lastPhase": row.get("textoFase"),
        "court": row.get("orgaoJulgador"),
        "rapporteur": row.get("ministroRelator"),
        "subject": row.get("assunto"),
        "secret": row.get("segredoJustica") == "S",
    }
    dated(item, "filedAt", row.get("dataAutuacao"), local_date)
    return dated(item, "lastPhaseAt", row.get("dataUltimaFase"))


def _name(value, key="nome"):
    return (value or {}).get(key) if isinstance(value, dict) else None


def rapporteurs(value):
    return [
        item["ministro"]["nomeMinistro"]
        for item in value or []
        if isinstance(item, dict) and isinstance(item.get("ministro"), dict) and item["ministro"].get("nomeMinistro")
    ]


def cover(data):
    """The process cover (``GET /processo/{registro}``)."""
    classe = data.get("classe") or {}
    origin = data.get("origem") or {}
    status = data.get("status") or {}
    number = data.get("numeroUnicoFormatado") or mask_cnj(data.get("numeroUnico"))
    item = {
        "processNumber": number,
        "registro": data.get("numeroRegistroFormatado") or mask_registro(data.get("numeroRegistro")),
        "process": data.get("nomeCompleto") or data.get("nome"),
        "class": classe.get("nomeClasse"),
        "classAbbreviation": classe.get("sigla"),
        "cnj": number,
        "origin": {
            "court": origin.get("nome"),
            "abbreviation": origin.get("sigla"),
            "place": data.get("nomeLocalOrigem"),
        },
        "court": _name(data.get("orgaoJulgador")) or _name(data.get("orgaoProcessante")),
        "rapporteurs": rapporteurs(data.get("ministroRelator")),
        "status": status.get("descricao"),
        "destination": _name(data.get("destino"), "descricao"),
        "subjects": [
            item.get("descricaoCompleta") or item.get("descAssunto")
            for item in data.get("processoAssunto") or []
            if isinstance(item, dict)
        ],
        "electronic": bool(data.get("processoEletronico")),
        "secret": bool(data.get("segredoJustica") or data.get("sigiloso")),
        "criminal": bool(data.get("criminal")),
        "freeJustice": bool(data.get("justicaGratuita")),
        "repetitive": bool(data.get("repetitivo")),
    }
    dated(item, "filedAt", data.get("dataAutuacao"), local_date)
    return dated(item, "protocolAt", data.get("dataRegistroProtocolo"), local_date)


def phase(row):
    item = {"text": row.get("textoFase"), "summary": row.get("descricaoSimplificada")}
    return dated(item, "at", row.get("dataHoraFase"))


def party_groups(rows):
    """Parties as ``{pole, role, name, lawyers}`` (``side`` is the old name of ``pole``, kept for one cycle). The
    CPE lists the lawyers right after the party, or the run of parties, they act for; every party of that run gets
    them. Lawyers listed before any party make an entry of their own, with pole ``other``."""
    groups, run, after_lawyer = [], [], False
    for row in rows or []:
        if row.get("tipo") == "Advogado":
            if not run:
                run = [{**party("other", None, None), "side": None, "lawyers": []}]
                groups.append(run[0])
            for item in run:
                item["lawyers"].append({"name": mask_cpf(row.get("nome")), "oab": row.get("codigoOAB")})
            after_lawyer = True
            continue
        if after_lawyer:
            run, after_lawyer = [], False
        side = POLES.get(row.get("indicadorAutorReu"))
        item = {
            **party(side or "other", row.get("descricaoTipoParte") or row.get("siglaTipoParte"), row.get("nome")),
            "side": side,
            "lawyers": [],
        }
        groups.append(item)
        run.append(item)
    return groups


def pieces(rows):
    """The document index, one entry per piece (``sequencialPeca``). Linked pieces (``tipo`` 2) are skipped."""
    found = {}
    for row in rows or []:
        if row.get("tipo") not in (1, None) or row.get("sequencialPeca") in (None, 0):
            continue
        identifier = str(row["sequencialPeca"])
        entry = found.get(identifier)
        if entry is None:
            found[identifier] = dated(
                {
                    "id": identifier,
                    "type": (row.get("descricaoTipoPeca") or "").strip() or None,
                    "pages": row.get("quantidadePagina") or 0,
                    "source": row.get("indicadorOrigemPeca"),
                    "page": row.get("numeroFolhaPeca"),
                },
                "attachedAt",
                row.get("dataJuntada"),
            )
        else:
            entry["pages"] += row.get("quantidadePagina") or 0
    return list(found.values())


def publication(row, numbers=None):
    """One DJe row. The row names only the STJ registration: ``processNumber`` comes from ``numbers`` (registration
    digits -> CNJ) and is None for a process outside it."""
    item = {
        "processNumber": (numbers or {}).get(re.sub(r"\D", "", str(row.get("numeroRegistro") or ""))),
        "registro": mask_registro(row.get("numeroRegistro")),
        "process": f"{row.get('siglaClasse', '')} {row.get('numeroProcessoClasse', '')}".strip() or None,
        "edition": row.get("numeroEdicao"),
        "section": row.get("nomeCapitulo"),
        "subsection": row.get("nomeSubcapitulo"),
        "title": row.get("descDocumento"),
    }
    dated(item, "publishedAt", row.get("dataPublicacao"), local_date)
    return dated(item, "releasedAt", row.get("dataDivulgacao"), local_date)


def tramitacao(rows):
    """``qtdprocessotramitacao`` rows to ``{"active": n, "closed": n, "total": n}``."""
    counts = {"S": 0, "N": 0}
    for row in rows or []:
        if row.get("tramitando") in counts:
            counts[row["tramitando"]] += int(row.get("qtd") or 0)
    return {"active": counts["S"], "closed": counts["N"], "total": counts["S"] + counts["N"]}


def represented_seqs(rows, oab):
    """The ``seq`` of every party the lawyer ``oab`` acts for: the CPE lists a lawyer right after the party, or the
    run of parties, he represents."""
    seqs, run, after_lawyer = [], [], False
    for row in rows or []:
        if row.get("tipo") == "Advogado":
            after_lawyer = True
            if row.get("codigoOAB") == oab:
                seqs.extend(item for item in run if item not in seqs)
            continue
        if after_lawyer:
            run, after_lawyer = [], False
        if row.get("seq") is not None:
            run.append(row["seq"])
    return seqs


def vista(row):
    """One open vista. The CPE answers an empty list for every process of the validation account, so only
    ``codTipoDocumento`` (which the CPE app itself reads) is certain; the plain fields it sends are kept."""
    scalars = {k: v for k, v in row.items() if isinstance(v, str | int | float | bool) and "cpf" not in k.lower()}
    return {"documentType": row.get("codTipoDocumento"), "fields": scalars}
