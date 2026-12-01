"""PJe parsers against real pages and API answers.

The fixtures come from real captures of 2026-11, anonymized by tools/anonymize.py (names, documents, process numbers
and ids are fake; structure, counts and dates are the portal's):

- trt3-1g_kz_expedientes.json: PJe-JT REST, ``/processos/id/{id}/expedientes`` (page 3 of 3).
- trt15-1g_kz_pauta.json: PJe-JT REST, ``/pauta-usuarios-externos`` (the lawyer's hearings, one on the page).
- tjba-1g_painel_buckets.html: PJe JSF TJBA 1G, lawyer panel Expedientes tab with its eight buckets.
- tjmt-1g_painel_caixa.html: PJe JSF TJMT 1G, one "Caixa de entrada" of the Expedientes panel.
"""

import json
import re
from pathlib import Path

from jurisync.connectors.pje import inbox, kz_search
from tools.anonymize import cnj_valid

FIXTURES = Path(__file__).parent / "fixtures" / "real"
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
ISO_MOMENT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")


def fixture(name):
    text = (FIXTURES / name).read_text(encoding="utf-8")
    return json.loads(text) if name.endswith(".json") else text


def valid_number(number):
    return bool(number) and cnj_valid(re.sub(r"\D", "", number))


def test_kz_expedientes_page_reads_every_communication():
    page = fixture("trt3-1g_kz_expedientes.json")
    items = kz_search.parse_expedientes(page["resultado"])
    assert page["pagina"] == page["qtdPaginas"] == 3
    assert len(items) == page["tamanhoPagina"] == page["totalRegistros"] - 2 * page["tamanhoPagina"]
    assert len({item["expedienteId"] for item in items}) == len(items)
    for item in items:
        assert item["expedienteId"].isdigit() and item["documentId"].isdigit()
        assert item["atoPath"] == f"documento/{item['documentId']}"
        assert item["tipo"] and item["parte"] and item["meio"]
        assert ISO_DATE.fullmatch(item["expedidoEm"])
        assert item["ciencia"] is None or ISO_DATE.fullmatch(item["ciencia"]["em"])
        if not item["semPrazo"]:
            assert item["prazoDias"] > 0 and ISO_DATE.fullmatch(item["limite"])
            assert item["expedidoEm"] <= item["limite"]


def test_kz_pauta_hearings_have_date_process_and_status():
    page = fixture("trt15-1g_kz_pauta.json")
    hearings = [kz_search.parse_hearing(item) for item in page["resultado"]]
    assert len(hearings) == page["tamanhoPagina"] <= page["totalRegistros"]
    for hearing in hearings:
        assert valid_number(hearing["processNumber"])
        assert hearing["processId"].isdigit()
        assert ISO_DATE.fullmatch(hearing["data"]) and re.fullmatch(r"\d{2}:\d{2}", hearing["hora"])
        assert ISO_MOMENT.fullmatch(hearing["start"]) and hearing["start"].startswith(hearing["data"])
        assert hearing["end"] is None or hearing["end"] >= hearing["start"]
        assert hearing["tipo"] and hearing["classe"] and hearing["orgaoJulgador"]
        assert " X " in hearing["partes"]
        assert hearing["situacao"] in {"designada", "cancelada", "realizada", "redesignada", "convertida"}


def test_tjba_panel_lists_the_eight_buckets_with_their_controls():
    buckets = inbox.parse_buckets(fixture("tjba-1g_painel_buckets.html"))
    assert [bucket["index"] for bucket in buckets] == list(range(8))
    assert all(bucket["label"] and isinstance(bucket["count"], int) for bucket in buckets)
    assert all(
        bucket["control"].startswith(f"formAbaExpediente:listaAgrSitExp:{bucket['index']}:") for bucket in buckets
    )
    labels = [bucket["label"].casefold() for bucket in buckets]
    assert "pendentes de ciência ou de resposta" in labels[0] and "sem prazo" in labels
    assert any("pelo judiciário" in label for label in labels)
    assert inbox.bucket_situation(buckets[0]["label"]) is None
    assert all(inbox.bucket_situation(bucket["label"]) for bucket in buckets[1:])
    assert buckets[0]["count"] >= buckets[1]["count"]


def test_tjmt_inbox_page_rows_match_its_total():
    page = inbox.parse_inbox(fixture("tjmt-1g_painel_caixa.html"))
    assert len(page["rows"]) == page["total"] == 4
    assert page["page"] == 1 and page["scroller"]
    for row in page["rows"]:
        assert row["expedienteId"].isdigit() and row["processId"].isdigit()
        assert valid_number(row["processNumber"]) and row["classe"]
        assert row["tipo"] and row["parte"] and row["meio"]
        assert ISO_DATE.fullmatch(row["expedidoEm"])
        assert row["ciencia"] is None or ISO_DATE.fullmatch(row["ciencia"]["em"])
        assert row["limite"] is None or ISO_DATE.fullmatch(row["limite"])
        assert row["ultimoMovimento"] is None or ISO_DATE.fullmatch(row["ultimoMovimento"]["em"])
        assert inbox.with_situation(row, today=None)["situacao"]
