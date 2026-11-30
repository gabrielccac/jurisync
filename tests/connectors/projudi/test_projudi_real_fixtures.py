"""Projudi parsers against real pages: captures of 2026-11 (TJPR, TJAM, TJRR, TJGO) anonymized by
tools/anonymize.py, so every name, number and identifier in them is fake (no client names). The checks are counts,
formats and the page's own counters, never a specific fake value (those depend on the anonymizer's salt)."""

import datetime
import json
import re
from pathlib import Path

import pytest

from jurisync.connectors.projudi import parsers, tjam, tjgo_desk, tjpr
from jurisync.core import cnj, intimacao
from tools.anonymize import cnj_valid

REAL = Path(__file__).parent / "fixtures" / "real"
DATE = re.compile(r"\d{2}/\d{2}/\d{4}")
DATE_TIME = re.compile(r"\d{2}/\d{2}/\d{4} \d{2}:\d{2}(:\d{2})?")
CAPTURED = datetime.date(2026, 11, 30)
DESK = "tjpr_mesa_intimacoes_aguardando_ciencia.html"
# Mesa do advogado, "Últimas movimentações": (fixture, total, first, last) as each page's footer declares them.
RECENT = [
    ("tjam_mesa_ultimas_movimentacoes.html", 24, 1, 20),
    ("tjrr_mesa_ultimas_movimentacoes.html", 2, 1, 2),
]


def page(name):
    return parsers.decode((REAL / name).read_bytes())


def valid_cnj(number):
    return bool(cnj.NUMBER.fullmatch(number)) and cnj_valid(re.sub(r"\D", "", number))


def moment(value):
    return datetime.datetime.strptime(value[:16], "%d/%m/%Y %H:%M")


# TJPR, Mesa do advogado, intimações to the lawyer awaiting ciência (both instances in one list).


def test_tjpr_desk_lists_every_intimation_the_page_counts():
    desk = tjpr.parse_desk_page(page(DESK), "intimação")
    assert desk["total"] == len(desk["rows"]) == 16
    _kind, _to, awaiting, radios = tjpr.DESK_LISTS["intimacoesAguardandoCiencia"]
    assert awaiting and desk["checked"] == radios


def test_tjpr_desk_rows_carry_process_party_event_and_reading_dates():
    rows = tjpr.parse_desk_page(page(DESK), "intimação")["rows"]
    assert {row["instance"] for row in rows} == {"1", "2"}
    for row in rows:
        assert valid_cnj(row["processNumber"])
        assert row["processNumber"] in row["_numbers"]
        assert all(valid_cnj(number) for number in row["_numbers"])
        assert row["parte"] and row["evento"] and row["prazo"]
        assert DATE.fullmatch(row["dataEnvio"]) and DATE.fullmatch(row["ultimoDia"])
        assert tjpr.iso(row["dataEnvio"]) <= tjpr.iso(row["ultimoDia"])
        assert row["inicioPrazo"] == row["finalPrazo"] == ""
    assert any(len(row["_numbers"]) > 1 for row in rows)


def test_tjpr_desk_rows_awaiting_ciencia_take_the_last_reading_day_as_the_estimated_deadline():
    for row in tjpr.parse_desk_page(page(DESK), "intimação")["rows"]:
        situation = tjpr.desk_situation(row, True)
        assert situation == {
            "situacao": intimacao.AWAITING_CIENCIA,
            "prazoFinal": tjpr.iso(row["ultimoDia"]),
            "prazoFinalTipo": "estimado",
        }
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", situation["prazoFinal"])


# Mesa do advogado, first tab: the process counters of both instances.


def test_tjpr_desk_counts_both_instances():
    assert tjam.desk_counts(page("tjpr_mesa_inicio.html")) == {
        "1": {
            "ativos": 260,
            "suspensos": 9,
            "arquivados provisoriamente": 0,
            "arquivados sem distribuição": 2,
            "arquivados em definitivo": 26,
        },
        "2": {"ativos": 28, "suspensos": 2, "arquivados provisoriamente": 0, "arquivados em definitivo": 36},
    }


def test_tjrr_desk_counts_both_instances():
    assert tjam.desk_counts(page("tjrr_mesa_inicio.html")) == {
        "1": {
            "ativos": 5,
            "suspensos": 1,
            "arquivados provisoriamente": 0,
            "arquivados sem distribuição": 0,
            "arquivados em definitivo": 1,
        },
        "2": {"ativos": 0, "suspensos": 0, "arquivados provisoriamente": 0, "arquivados em definitivo": 0},
    }


# Mesa do advogado, "Últimas movimentações".


@pytest.mark.parametrize(("name", "total", "first", "last"), RECENT)
def test_recent_movements_page_matches_its_footer(name, total, first, last):
    recent = tjam.parse_recent_movements(page(name))
    assert (recent["total"], recent["first"], recent["last"]) == (total, first, last)
    assert len(recent["rows"]) == last - first + 1


@pytest.mark.parametrize("name", [name for name, *_counts in RECENT])
def test_recent_movements_rows_fall_within_the_window_the_heading_names(name):
    recent = tjam.parse_recent_movements(page(name))
    days = int(re.search(r"(\d+)\s+dias", recent["window"]).group(1))
    rows = recent["rows"]
    assert {row["instance"] for row in rows} == {"1", "2"}
    for row in rows:
        assert DATE_TIME.fullmatch(row["dataHora"])
        assert valid_cnj(row["processNumber"])
        assert row["parte"] and row["movimentacao"]
    moments = [moment(row["dataHora"]) for row in rows]
    assert (max(moments) - min(moments)).days <= days
    assert any(row["complemento"] for row in rows)


# TJGO, a page of the read communications JSON (PendenciaJson): rows plus two paging entries.


def test_tjgo_read_communications_page_reads_every_row():
    content = (REAL / "tjgo_pendencias_lidas.json").read_bytes()
    entries = json.loads(content.decode("iso-8859-1"))
    rows, awaiting = tjgo_desk.parse_read_page(content, "lidas", now=CAPTURED)
    paging = [entry for entry in entries if str(entry["id"]).startswith("-")]
    assert len(rows) == len(entries) - len(paging) == 15
    assert awaiting == []
    for row in rows:
        assert row["id"].isdigit() and row["process"] and row["_key"] is not None
        assert row["kind"] and row["movement"]
        assert DATE_TIME.match(row["publication"])
        assert tjpr.iso(row["publication"]) <= CAPTURED.isoformat()
        assert row["awaitingPublication"] is False


# TJGO, the lawyer's home page (own-process categories and the Diário pendências).


def test_tjgo_home_reads_categories_and_the_diario_block():
    home = tjgo_desk.parse_home(page("tjgo_usuario_home.html"), now=CAPTURED)
    assert len(home["categories"]) == 2 and home["hearings"] == []
    for category in home["categories"]:
        assert category["label"] and category["subtype"].isdigit() and category["count"] > 0
        assert tjgo_desk.grau(category["label"]) == "1"
    dje = home["dje"]
    assert dje["declared"] == len(dje["items"]) == 4
    for item in dje["items"]:
        assert item["id"].isdigit() and item["_key"] is not None
        assert item["movement"] and DATE_TIME.match(item["movementDate"])
        assert DATE.match(item["publication"]) and item["awaitingPublication"] is False
    assert home["portal"] == {"items": [], "complete": True, "text": ""}
