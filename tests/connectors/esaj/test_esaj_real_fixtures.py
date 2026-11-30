"""Real e-SAJ pages: mailbox pages (``caixapostal/listaPaginada.do``, served as ISO-8859-1) from TJMS, TJAL and TJSP,
the TJMS task panel's intimações (``tarefas-adv/api/intimacoes``), a TJAL first-instance result list and a TJSP
second-instance detail page.

The fixtures under ``fixtures/real/`` come from real captures of 2026-11 anonymized by ``tools/anonymize.py``: names
and numbers are fakes of the same shape, so no client's name is in them. The assertions are on counts, shapes and
formats, never on a fake value, which depends on the anonymizer's salt.
"""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from jurisync.connectors.esaj import base, common, dashboard, intimacoes, parsers
from tools.anonymize import cnj_valid

REAL = Path(__file__).parent / "fixtures" / "real"
FULL = ["tjms_caixapostal_lista.html", "tjal_caixapostal_lista.html"]
EMPTY = "tjsp_caixapostal_lista_vazia.html"


def real(name):
    return (REAL / name).read_bytes().decode("iso-8859-1")


def serve(monkeypatch, name):
    page = SimpleNamespace(text=real(name), status_code=200, url="https://esaj.example.jus.br/x")
    monkeypatch.setattr(common, "request", lambda *args, **kwargs: page)


@pytest.mark.parametrize("name", FULL)
def test_a_full_mailbox_page_lists_its_twenty_messages_and_the_pager(name):
    html = real(name)
    messages = parsers.messages(html)
    assert len(messages) == dashboard.MAILBOX_PAGE == 20
    assert all(re.fullmatch(r"\d+", message["messageId"]) for message in messages)
    assert len({message["messageId"] for message in messages}) == 20
    assert all(message["subject"] for message in messages)
    assert sum(message["naoLida"] for message in messages) == len(parsers.soup(html).select("tr.msgNaoLida"))
    last, has_next = parsers.mailbox_pager(html)
    assert last is not None and last >= 2
    assert has_next is True


@pytest.mark.parametrize("name", FULL)
def test_list_messages_dates_a_full_page_and_offers_the_next_one(monkeypatch, name):
    serve(monkeypatch, name)
    result = base.list_messages(None, "tjms-esaj")
    assert result["returned"] == len(result["items"]) == 20
    assert result["next"] == {"page": 2}
    assert result["unread"] == sum(item["naoLida"] for item in result["items"])
    assert result["lastPageShown"] >= 2
    for item in result["items"]:
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?)?", item["sentAt"])
        assert re.fullmatch(r"\d{2}/\d{2}/\d{4}.*", item["sentAtText"])


def test_an_empty_mailbox_is_recognized_and_offers_no_next_page(monkeypatch):
    # The empty mailbox still links pages 2 to 20 and "Próxima": neither is a count.
    html = real(EMPTY)
    assert parsers.messages(html) == []
    assert parsers.mailbox_pager(html)[1] is True
    serve(monkeypatch, EMPTY)
    result = base.list_messages(None, "tjsp-esaj")
    assert (result["items"], result["unread"], result["next"]) == ([], 0, None)


# --- Task panel: tarefas-adv/api/intimacoes (TJMS) ---------------------------------------------------------------

ISO_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
CODE = re.compile(r"[A-Za-z0-9]{1,40}")


def panel_cards():
    return json.loads((REAL / "tjms_tarefas_intimacoes.json").read_text(encoding="utf-8"))


def test_every_panel_card_becomes_an_intimacao_item():
    cards = panel_cards()
    items = [intimacoes.intimacao_item(card, {}) for card in cards]
    assert len(items) == len(cards) == 18
    assert {item["tipoCard"] for item in items} == {"intimacao", "movimento"}
    assert {item["instancia"] for item in items} <= {"1g", "2g", "colegio_recursal"}
    for item in items:
        assert CODE.fullmatch(item["cdProcesso"])
        assert ISO_DATETIME.fullmatch(item["dataMovimentacao"])
        assert item["cienciaPendente"] is False
        assert item["prazoDias"] is None or item["prazoDias"] > 0
        expected = {"intimacao": "prazo_correndo", "movimento": "desconhecida"}[item["tipoCard"]]
        assert item["situacao"] == ("sem_prazo" if item["cardFechado"] else expected)
    assert any(item["prazoDias"] for item in items)


def test_list_intimacoes_keeps_the_panel_count_and_its_cards(monkeypatch):
    monkeypatch.setattr(dashboard, "intimations", lambda session, portal: panel_cards())
    monkeypatch.setattr(dashboard, "dashboard_lookup", lambda session, portal, params: [])
    result = intimacoes.list_intimacoes(None, "tjms-esaj", situacoes=["prazo_correndo", "desconhecida", "sem_prazo"])
    assert result["cardsInPanel"] == 18
    assert result["total"] == len(result["items"]) == 18
    assert all(item["processNumber"] is None for item in result["items"])


def test_panel_items_puts_the_card_dates_in_plain_iso():
    items = dashboard.panel_items(parsers.public_json(panel_cards()))
    assert len(items) == 18
    assert all(ISO_DATETIME.fullmatch(item["dataMovimentacao"]) for item in items)


# --- First-instance list: cpopg/search.do (TJAL) ------------------------------------------------------------------


def test_the_first_instance_list_matches_its_own_counter():
    html = (REAL / "tjal_cpopg_lista.html").read_bytes().decode("utf-8")
    items, total = parsers.process_listing(html, "cpopg")
    assert total == len(items) == 5
    assert len({item["processNumber"] for item in items}) == 5
    for item in items:
        assert parsers.CNJ.fullmatch(item["processNumber"])
        assert cnj_valid(re.sub(r"\D", "", item["processNumber"]))
        assert CODE.fullmatch(item["codigo"])
        assert re.fullmatch(r"\d{1,6}", item["foro"])
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", item["recebidoEm"])
        assert item["classe"] and item["local"]
        assert item["partes"] and all(party["name"] and party["pole"] for party in item["partes"])


# --- Second-instance detail: cposg/show.do (TJSP) ---------------------------------------------------------------


def second_instance():
    html = (REAL / "tjsp_cposg_show.html").read_bytes().decode("utf-8")
    shown = parsers.soup(html).select_one("#numeroProcesso, #nuProcessoUnificadoFormatado")
    return html, parsers.CNJ.search(shown.get_text()).group(0)


def test_the_second_instance_page_gives_its_fields_parties_and_blocks():
    html, number = second_instance()
    assert cnj_valid(re.sub(r"\D", "", number))
    result = parsers.process(html, number)
    assert result["processNumber"] == number
    assert {"classeProcesso", "orgaoJulgadorProcesso", "relatorProcesso", "secaoProcesso"} <= set(result["fields"])
    assert all(result["fields"].values())
    poles = [party["pole"] for party in result["parties"]]
    assert "active" in poles and "passive" in poles
    assert all(party["name"] and party["role"] for party in result["parties"])
    assert any(party["advogados"] for party in result["parties"])
    assert result["tags"]
    (origin,) = result["numerosPrimeiraInstancia"]
    assert cnj_valid(re.sub(r"\D", "", origin["processNumber"]))
    assert result["composicaoJulgamento"] and all(row["magistrado"] for row in result["composicaoJulgamento"])
    for row in result["julgamentos"] + result["peticoesDiversas"]:
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", row["data"])


def test_the_second_instance_page_loads_its_movements_apart():
    # The page draws "Exibir movimentações" as #linkExibirMovimentacoes and lists none itself; the process code its
    # scripts keep is what the movement requests send.
    html, _ = second_instance()
    assert parsers.movements(html) == []
    assert CODE.fullmatch(parsers.hidden_process_code(html))
