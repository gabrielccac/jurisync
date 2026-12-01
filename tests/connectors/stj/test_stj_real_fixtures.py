"""STJ CPE parsers against real API answers.

The fixtures come from real CPE captures of 2026-11 (one list run and one process read), anonymized by
tools/anonymize.py: names, CPF/CNPJ, OAB codes and process numbers are fake, structure and counts are the portal's.
Each fixture is the list of ``{"path", "answer"}`` pairs the connector received, in order.
"""

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from jurisync.connectors.stj import parsers
from tools.anonymize import cnj_valid

FIXTURES = Path(__file__).parent / "fixtures" / "real"
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
ISO_MOMENT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?")
REGISTRO = re.compile(r"\d{4}/\d{7}-\d")


def answers(name, suffix):
    raw = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return [entry["answer"] for entry in raw if entry["path"].endswith(suffix)]


def valid_number(number):
    return cnj_valid(re.sub(r"\D", "", number))


@pytest.mark.parametrize("name", ["stj_cpe_listas.json", "stj_cpe_processo.json"])
def test_process_list_pages_match_their_declared_total(name):
    pages = answers(name, "/processosFiltro")
    assert pages
    for page in pages:
        rows = [parsers.process_row(row) for row in page]
        assert len(rows) == int(page[0]["qtdTotalProcessos"])
        for row in rows:
            assert REGISTRO.fullmatch(row["registro"])
            assert row["processNumber"] is None or valid_number(row["processNumber"])
            assert ISO_MOMENT.fullmatch(row["filedAt"])
            assert ISO_MOMENT.fullmatch(row["lastPhaseAt"])
            assert row["parties"] and {party["pole"] for party in row["parties"]} <= {"active", "passive"}
            assert row["lastPhase"] and row["court"]
        assert sum(row["processNumber"] is not None for row in rows) >= len(rows) - 1


def test_the_full_list_matches_the_tramitacao_counters():
    counts = parsers.tramitacao(answers("stj_cpe_listas.json", "/qtdprocessotramitacao")[0])
    rows = [parsers.process_row(row) for row in answers("stj_cpe_listas.json", "/processosFiltro")[-1]]
    assert counts["total"] == counts["active"] + counts["closed"] == len(rows)
    assert sum(row["active"] for row in rows) == counts["active"]


def test_publications_carry_dates_edition_and_the_registration():
    rows = answers("stj_cpe_listas.json", "/publicacoes")[0]
    listed = [parsers.process_row(row) for row in answers("stj_cpe_listas.json", "/processosFiltro")[-1]]
    numbers = {re.sub(r"\D", "", row["registro"]): row["processNumber"] for row in listed if row["processNumber"]}
    items = [parsers.publication(row, numbers) for row in rows]
    assert len(items) == 19
    for row, item in zip(rows, items, strict=True):
        assert REGISTRO.fullmatch(item["registro"])
        assert ISO_DATE.fullmatch(item["publishedAt"]) and ISO_MOMENT.fullmatch(item["releasedAt"])
        released_utc = datetime.fromisoformat(row["dataDivulgacao"])
        released_local = (released_utc - timedelta(hours=3)).replace(tzinfo=None)
        assert item["releasedAt"] == released_local.isoformat(timespec="milliseconds")
        assert item["releasedAt"][:10] <= item["publishedAt"]
        assert isinstance(item["edition"], int) and item["section"] and item["title"]
        assert item["processNumber"] is None or valid_number(item["processNumber"])


@pytest.mark.parametrize("name", ["stj_cpe_listas.json", "stj_cpe_processo.json"])
def test_parties_group_every_lawyer_under_a_party(name):
    for rows in answers(name, "/partesadvogados"):
        groups = parsers.party_groups(rows)
        lawyers = [row for row in rows if row.get("tipo") == "Advogado"]
        assert groups and {group["pole"] for group in groups} <= {"active", "passive"}
        assert len(groups) == len(rows) - len(lawyers)
        assert all(group["name"] and group["role"] for group in groups)
        named = {lawyer["oab"] for group in groups for lawyer in group["lawyers"]}
        assert named == {row["codigoOAB"] for row in lawyers}
        for lawyer in lawyers:
            assert parsers.represented_seqs(rows, lawyer["codigoOAB"])
        assert "cpfCnpj" not in json.dumps(groups)


def test_cover_phases_and_index_of_the_process():
    cover = parsers.cover(next(answer for answer in answers("stj_cpe_processo.json", "") if isinstance(answer, dict)))
    assert valid_number(cover["processNumber"])
    assert REGISTRO.fullmatch(cover["registro"])
    assert cover["class"] and cover["classAbbreviation"] and cover["origin"]["abbreviation"]
    assert cover["rapporteurs"] and cover["subjects"] and cover["status"]
    assert ISO_DATE.fullmatch(cover["filedAt"]) and ISO_DATE.fullmatch(cover["protocolAt"])
    assert cover["protocolAt"] <= cover["filedAt"]

    phases = [parsers.phase(row) for row in answers("stj_cpe_processo.json", "/faseprocessoext")[0]]
    assert len(phases) == 15
    assert all(ISO_MOMENT.fullmatch(item["at"]) and item["text"] for item in phases)
    assert [item["at"] for item in phases] == sorted((item["at"] for item in phases), reverse=True)

    rows = answers("stj_cpe_processo.json", "/indiceprocesso")[0]
    pieces = parsers.pieces(rows)
    own = {row["sequencialPeca"] for row in rows if row.get("tipo") == 1 and row.get("sequencialPeca")}
    assert len(pieces) == len(own) == 13
    assert len({piece["id"] for piece in pieces}) == len(pieces)
    assert all(piece["pages"] > 0 and ISO_MOMENT.fullmatch(piece["attachedAt"]) for piece in pieces)
