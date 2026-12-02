"""JTe parsers: the PJe-JT consulta JSON in, the platform's dicts out. Pure functions, tested with fictitious fixtures."""

import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any

from jurisync.core import cnj
from jurisync.core.contracts import Party
from jurisync.core.responses import iso

POLES = (("poloAtivo", "active"), ("poloPassivo", "passive"))
TEXT_LIMIT = 300  # characters of one text field (a name, a room): a portal oddity never fills the answer
PARTY_LIMIT = 20  # parties kept per pauta item; the rest is counted in partiesOmitted


def _text(value: object) -> str | None:
    text = " ".join(str(value).split()) if value is not None else ""
    if len(text) > TEXT_LIMIT:
        text = text[: TEXT_LIMIT - 1] + "…"
    return text or None


def _id(value: object) -> int | str | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value if abs(value) < 10**30 else _text(value)
    return _text(value)


def folded(value: object) -> str:
    """Lower case without accents, for the local filters (``José`` matches ``jose``)."""
    text = unicodedata.normalize("NFKD", str(value or "")).casefold()
    return "".join(char for char in text if not unicodedata.combining(char))


def process_number(value: object) -> str | None:
    """The CNJ number with punctuation; the portal's text when it is not 20 digits."""
    text = _text(value)
    return cnj.mask(text) or text


def moment(value: object) -> str | None:
    """ISO 8601: ``AAAA-MM-DDTHH:MM:SS`` as the API sends it, a Brazilian ``DD/MM/AAAA[ HH:MM[:SS]]`` converted; the
    bare date when the time is midnight (a sessão has no hour)."""
    text = iso(_text(value))
    if text is None:
        return None
    if text.endswith("T00:00:00"):
        return text[:10]
    return text


def orgao(row: Mapping[str, Any]) -> dict[str, Any]:
    raw = row.get("endereco")
    address: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    return {
        "id": _id(row.get("id")),
        "acronym": _text(row.get("sigla")),
        "name": _text(row.get("descricao")),
        "collegiate": bool(row.get("ojc")),
        "active": row.get("ativo") is not False,
        "city": _text(address.get("municipio")),
        "state": _text(address.get("estado")),
    }


def parties(row: Mapping[str, Any]) -> list[Party]:
    """Every named party, active pole first (``pauta_item`` keeps the first ``PARTY_LIMIT``)."""
    found: list[Party] = []
    for key, pole in POLES:
        for party in row.get(key) or ():
            name = _text(party.get("nome")) if isinstance(party, Mapping) else None
            if name:
                found.append({"pole": "active" if pole == "active" else "passive", "role": None, "name": name})
    return found


def pauta_item(row: Mapping[str, Any], *, named: list[Party] | None = None) -> dict[str, Any]:
    """One row of the pauta: a process in a sessão de julgamento (2nd degree) or an audiência (1st degree)."""
    all_parties = parties(row) if named is None else named
    item: dict[str, Any] = {
        "processNumber": process_number(row.get("numeroProcesso")),
        "processId": _id(row.get("idProcesso")),
        "date": moment(row.get("data")),
        "order": _id(row.get("indice")),
        "class": _text(row.get("classeProcesso")),
        "kind": _text(row.get("tipo")),
        "status": _text(row.get("status")),
        "room": _text(row.get("sala")),
        "parties": all_parties[:PARTY_LIMIT],
        "digitalCourt": bool(row.get("juizoDigital")),
    }
    if len(all_parties) > PARTY_LIMIT:
        item["partiesOmitted"] = len(all_parties) - PARTY_LIMIT
    video = _text(row.get("urlAudienciaVirtual"))
    if video:
        item["videoUrl"] = video
    return item


def page_counts(payload: Mapping[str, Any]) -> tuple[int, int]:
    """``(total rows, pages)`` the API declares for one órgão and day."""
    total = payload.get("totalRegistros")
    pages = payload.get("qtdPaginas")
    return (
        total if isinstance(total, int) and not isinstance(total, bool) else 0,
        pages if isinstance(pages, int) and not isinstance(pages, bool) else 0,
    )


def page_rows(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    rows = payload.get("resultado") or []
    return [row for row in rows if isinstance(row, Mapping)]


def matches(
    item: Mapping[str, Any],
    *,
    number: str = "",
    party: str = "",
    status: str = "",
    all_parties: Iterable[Mapping[str, Any]] | None = None,
) -> bool:
    """Whether a parsed pauta item passes the local filters (all given ones must match)."""
    if number and cnj.digits(item.get("processNumber")) != number:
        return False
    party_list = item.get("parties") or () if all_parties is None else all_parties
    if party and not any(party in folded(entry["name"]) for entry in party_list):
        return False
    return not (status and status not in folded(item.get("status")))


def basic_data(rows: Iterable[Mapping[str, Any]], instance: str) -> list[dict[str, Any]]:
    """The public basic data of a process in one instance."""
    return [
        {
            "instance": instance,
            "processNumber": process_number(row.get("numero")),
            "processId": _id(row.get("id")),
            "class": _text(row.get("classe")),
            "orgaoJulgadorCode": _text(row.get("codigoOrgaoJulgador")),
            "secret": bool(row.get("segredoJustica")),
            "digitalCourt": bool(row.get("juizoDigital")),
        }
        for row in rows
    ]
