"""Use offline portal captures to catch reintroduced aliases in MCP responses."""

import asyncio

import pytest

from jurisync.connectors.eproc import parsers as eproc_parsers
from jurisync.connectors.eproc import server as eproc_server
from jurisync.connectors.pje import inbox, kz_documents
from jurisync.connectors.pje import server as pje_server
from jurisync.connectors.stj import server as stj_server
from tests.connectors.eproc.test_eproc_real_fixtures import TJSC
from tests.connectors.eproc.test_eproc_real_fixtures import fixture as eproc_fixture
from tests.connectors.pje import test_pje_kz as pje_kz
from tests.connectors.pje.test_pje_real_fixtures import fixture as pje_fixture
from tests.connectors.stj.test_stj_real_fixtures import answers


def assert_no_aliases(value, removed):
    if isinstance(value, list):
        for item in value:
            assert_no_aliases(item, removed)
    if isinstance(value, dict):
        aliases = removed.intersection(value)
        date_aliases = {key for key in value if key.endswith("Text") and key[:-4] in value}
        assert not aliases
        assert not date_aliases
        for item in value.values():
            assert_no_aliases(item, removed)


@pytest.mark.parametrize(
    ("system", "removed"),
    [
        ("pje", {"ciencia"}),
        ("eproc", {"number"}),
        ("stj", {"cnj", "defendant", "plaintiff"}),
    ],
)
def test_portal_captures_reach_mcp_without_response_aliases(monkeypatch, system, removed):
    if system == "pje":
        page = inbox.parse_inbox(pje_fixture("tjmt-1g_painel_caixa.html"))
        monkeypatch.setattr(
            pje_server.sessions,
            "run",
            lambda *_: {"success": True, "inboxes": [page]},
        )
        server, tool, args = pje_server, "pje_list_intimacoes", {"portal": "tjmt-1g"}
        row_path = ("inboxes", 0, "rows")
    elif system == "eproc":
        page = eproc_parsers.parse_process_list_page(eproc_fixture("tjsc-1g_intimacoes_pendentes.html"), TJSC)
        monkeypatch.setattr(eproc_server.sessions, "run", lambda *_: {"success": True, **page})
        server, tool, args = eproc_server, "eproc_list_intimacoes", {"portal": "tjsc-1g", "queue": "pending"}
        row_path = ("items",)
    else:
        page = answers("stj_cpe_listas.json", "/processosFiltro")[-1]
        monkeypatch.setattr(stj_server.sessions, "run", lambda _, read: read(object()))
        monkeypatch.setattr(stj_server.client, "list_processes", lambda *_: page)
        server, tool, args = stj_server, "stj_list_processes", {}
        row_path = ("processes",)
    result = asyncio.run(server.create_server().call_tool(tool, args))
    assert not result.is_error
    rows = result.structured_content
    for key in row_path:
        rows = rows[key]
    assert rows
    assert_no_aliases(result.structured_content, removed)


def test_pje_process_returns_the_canonical_number_and_structured_parties(monkeypatch):
    monkeypatch.setattr(pje_server.sessions, "run", lambda _, read: read(pje_kz.Session()))
    result = asyncio.run(
        pje_server.create_server().call_tool(
            "pje_get_process", {"portal": "trt7-1g", "processNumber": f"  {pje_kz.NUMBER}  "}
        )
    )
    assert not result.is_error
    assert result.structured_content["parties"]
    assert_no_aliases(result.structured_content, {"partiesByPole", "numeroProcesso", "numero_processo"})
    assert result.structured_content["processNumber"] == pje_kz.NUMBER


def test_pje_document_read_returns_the_truncation_block(monkeypatch):
    text = "Texto sintetico. " * 100
    monkeypatch.setattr(kz_documents, "extract_document_text", lambda *a, **k: ("extracted", text))
    monkeypatch.setattr(pje_server.sessions, "run", lambda _, read: read(pje_kz.Session()))
    result = asyncio.run(
        pje_server.create_server().call_tool(
            "pje_read_documents",
            {"portal": "trt7-1g", "processNumber": pje_kz.NUMBER, "documentIds": ["9000005"], "textLimit": 200},
        )
    )
    assert not result.is_error
    (document,) = result.structured_content["documents"]
    assert document["text"] == text[:200]
    assert document["truncated"] == {"shown": 200, "total": len(text), "nextOffset": 200}
    assert_no_aliases(result.structured_content, {"textTruncated"})
