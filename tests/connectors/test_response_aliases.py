"""Use offline portal captures to catch reintroduced aliases in MCP responses."""

import asyncio

import pytest

from jurisync.connectors.eproc import parsers as eproc_parsers
from jurisync.connectors.eproc import server as eproc_server
from jurisync.connectors.pje import inbox
from jurisync.connectors.pje import server as pje_server
from jurisync.connectors.stj import server as stj_server
from tests.connectors.eproc.test_eproc_real_fixtures import TJSC
from tests.connectors.eproc.test_eproc_real_fixtures import fixture as eproc_fixture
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
        ("pje", {"ciencia", "partiesByPole", "textTruncated"}),
        ("eproc", {"number", "textTruncated"}),
        ("stj", {"cnj", "defendant", "plaintiff", "textTruncated"}),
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
