"""Real TJMG JPe pages: the home counters, a "Meus processos" grid page, an empty comunicações grid and a process
window on its Andamentos tab.

The fixtures under ``fixtures/real/`` come from real captures of 2026-11 anonymized by ``tools/anonymize.py``:
names and numbers are fakes of the same shape, so no client's name is in them. The assertions are on counts, shapes
and formats, never on a fake value, which depends on the anonymizer's salt.
"""

import math
import re
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jurisync.connectors.jpe import client, parsers, process
from tools.anonymize import cnj_valid

REAL = Path(__file__).parent / "fixtures" / "real"
BR_DATETIME = re.compile(r"\d{2}/\d{2}/\d{4}(?: \d{2}:\d{2}(?::\d{2})?)?")
TJ_NUMBER = re.compile(r"\d\.\d{4}\.\d{2}\.\d{6}-\d/\d{3}")


def real(name):
    return (REAL / name).read_bytes().decode("utf-8")


def valid_cnj(number):
    return bool(parsers.CNJ.fullmatch(number or "")) and cnj_valid(re.sub(r"\D", "", number))


def test_the_home_page_gives_the_process_counters_by_pole():
    html = real("tjmg_home.html")
    assert parsers.is_authenticated(html)
    result = parsers.counters(html)
    assert result["communications"] == {}  # this home shows no comunicações panel
    assert set(result["processes"]) == {"active", "archived", "notFiled"}
    for value in result["processes"].values():
        assert set(value) == {"activePole", "passivePole"}
        assert all(number is None or number >= 0 for number in value.values())
    assert result["processes"]["active"]["activePole"] > 0


def test_a_process_grid_page_reads_its_rows_total_and_pager():
    entries, total, pager = process._grid_page(SimpleNamespace(html=real("tjmg_meus_processos_p3.html")))
    assert len(entries) == 10
    assert total == 32
    current, last, field, button = pager
    assert (current, last) == (3, math.ceil(total / len(entries))) == (3, 4)
    assert field and button is not None
    for item, row in entries:
        assert valid_cnj(item["number"])
        assert TJ_NUMBER.fullmatch(item["tjNumber"])
        assert item["sequence"].isdigit()
        assert item["class"] and item["court"] and item["activeParty"] and item["passiveParty"]
        assert row.name == "tr"


def test_an_empty_communications_grid_is_an_empty_complete_list():
    page = SimpleNamespace(html=real("tjmg_comunicacoes_pendentes_leitura.html"))
    assert parsers.find_grid(page.html, ("processo cnj",)) is not None
    with mock.patch.object(client, "open_menu", return_value=page):
        result = process.communications(None, "pendentes_leitura")
    assert result == {"status": "pendentes_leitura", "count": 0, "total": 0, "complete": True, "communications": []}


def test_the_process_window_has_its_tabs_data_and_movements():
    html = real("tjmg_processo_andamentos.html")
    found = parsers.tabs(html)
    assert {"dados de origem", "dados basicos", "partes", "andamentos"} <= set(found)
    assert all(header.get("onclick") for header, _ in found.values())
    assert found["andamentos"][1] is not None
    values = parsers.labelled_values(html)
    assert valid_cnj(values["Processo CNJ"])
    assert TJ_NUMBER.fullmatch(values["Processo TJ"])
    assert BR_DATETIME.fullmatch(values["Distribuição"])
    assert values["Classe"] and values["Comarca"]
    movements = process._movements(html)
    assert len(movements) == 11
    for movement in movements:
        assert BR_DATETIME.fullmatch(movement["date"])
        assert movement["description"]
    sequence = sorted(int(movement["otherColumns"]["no"]) for movement in movements)
    assert sequence == list(range(sequence[0], sequence[0] + 11))
