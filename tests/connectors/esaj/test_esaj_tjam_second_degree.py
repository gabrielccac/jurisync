"""TJAM consultations using invented process numbers, parties and account registrations."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.client.client import Client
from pydantic import TypeAdapter

from jurisync.connectors.esaj import account, common, documents, public, server
from jurisync.core.contracts import Ciencia, Listing, Party
from jurisync.core.session_pool import MissingLogin

HOST = "https://consultasaj.tjam.jus.br"
PORTAL = "tjam-esaj"
NUMBER = "0000001-00.2026.8.04.0001"
CODE = "RS0000000001"
FIXTURES = Path(__file__).parent / "fixtures"
DETAIL = f"""
<h1 id="numeroProcesso">{NUMBER}</h1>
<span id="classeProcesso">Apelação Cível</span>
<input type="hidden" name="cdProcesso" value="{CODE}">
<table id="tablePartesPrincipais"><tr><td>Apelante:</td><td>Banco Exemplo S/A</td></tr></table>
"""


def response(path, html="", status=200):
    return SimpleNamespace(
        url=f"{HOST}/{path.lstrip('/')}",
        content=html.encode(),
        text=html,
        status_code=status,
        json=lambda: json.loads(html),
    )


def results_page():
    return (
        (FIXTURES / "cposg_lista.html")
        .read_text(encoding="utf-8")
        .replace("/cposg/show.do?", "/cposgcr/show.do;jsessionid=FICTICIO.cposg3?")
        .replace(".8.26.", ".8.04.")
    )


@pytest.fixture
def anonymous(monkeypatch):
    def missing(portal, read):
        raise MissingLogin("No login configured")

    monkeypatch.setattr(server.sessions, "run", missing)
    monkeypatch.setattr(public, "run", lambda read: read(None))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("by", "term", "key", "value"),
    [
        ("oab", "000.001/AM", "NUMOAB", "000001AM"),
        ("advogado", "Advogada Exemplo", "NMADVOGADO", "Advogada Exemplo"),
    ],
)
async def test_public_search_reads_second_instance_links_with_a_session_suffix(
    monkeypatch, anonymous, by, term, key, value
):
    def request(session, portal, method, path, **kwargs):
        assert (portal, method, path) == (PORTAL, "GET", "cposgcr/search.do")
        assert kwargs["params"] == account.appeal_params(value, key)
        return response(path, results_page())

    monkeypatch.setattr(common, "request", request)
    async with Client(server.create_server([PORTAL])) as client:
        result = await client.call_tool("esaj_search_processes", {"searchBy": by, "term": term, "instancia": "2g"})
    assert not result.is_error
    data = result.structured_content
    listing = TypeAdapter(Listing[dict[str, object]]).validate_python(data, strict=True)
    assert (listing["returned"], listing["total"]) == (2, 2)
    assert listing["items"][0]["processNumber"] == NUMBER
    assert listing["items"][0]["codigo"] == CODE
    assert data["acesso"]["modo"] == "consulta_publica"


@pytest.mark.anyio
@pytest.mark.parametrize("code", [None, CODE])
async def test_public_detail_reads_by_number_or_code_without_legacy_ajax(monkeypatch, anonymous, code):
    def request(session, portal, method, path, **kwargs):
        assert (portal, method) == (PORTAL, "GET")
        if code:
            assert (path, kwargs["params"]) == ("cposgcr/show.do", {"processo.codigo": CODE})
        else:
            assert path == "cposgcr/search.do"
            assert kwargs["params"]["dePesquisaNuUnificado"] == [NUMBER, "UNIFICADO"]
        return response(path, DETAIL)

    monkeypatch.setattr(common, "request", request)
    async with Client(server.create_server([PORTAL])) as client:
        result = await client.call_tool(
            "esaj_get_process", {"processNumber": NUMBER, "instancia": "2g", "processCode": code}
        )
    assert not result.is_error
    data = result.structured_content
    assert (data["instancia"], data["processCode"]) == ("2g", CODE)
    assert data["fields"]["classeProcesso"] == "Apelação Cível"
    assert TypeAdapter(list[Party]).validate_python(data["parties"], strict=True)[0]["pole"] == "active"
    assert TypeAdapter(Ciencia).validate_python(data["ciencia"], strict=True)["estado"] == "nenhuma"
    assert data["movements"] == [] and "movementsTruncated" not in data


@pytest.mark.anyio
async def test_account_list_uses_cas_registrations_for_the_second_instance(monkeypatch):
    def request(session, portal, method, path, **kwargs):
        assert (portal, method) == (PORTAL, "GET")
        if path == "esaj/api/auth/session":
            return response(path, status=404)
        if path == "sajcas/conteudoIdentificacaoJson":
            assert kwargs["params"] == {"retorno": f"{HOST}/cposgcr/open.do"}
            good = {"numero": "000001", "uf": "am", "situacao": 1}
            return response(path, json.dumps({"usuarioLogado": True, "oabsUsuario": [good, good, {"numero": ""}]}))
        assert path == "cposgcr/search.do"
        assert kwargs["params"] == account.appeal_params("000001AM")
        return response(path, results_page())

    monkeypatch.setattr(common, "request", request)
    monkeypatch.setattr(account, "LIST_PAUSE", 0)
    monkeypatch.setattr(server.customers, "declared_method", lambda *_: None)
    monkeypatch.setattr(server.sessions, "run", lambda portal, read: read(SimpleNamespace()))
    async with Client(server.create_server([PORTAL])) as client:
        result = await client.call_tool("esaj_list_processes", {"instancias": ["2g"]})
    assert not result.is_error
    data = result.structured_content
    listing = TypeAdapter(Listing[dict[str, object]]).validate_python(data, strict=True)
    assert listing["returned"] == 2 and data["complete"]
    assert data["instancias"] == {"2g": "cposgcr"}
    assert len(data["oabs"]) == 1 and data["oabs"][0]["regular"]


def test_second_instance_records_accepts_the_tjam_detail_and_keeps_the_access_check(monkeypatch):
    def request(session, portal, method, path, **kwargs):
        assert (portal, method) == (PORTAL, "GET")
        if path.startswith("/cpopg/abrirConsultaProcessoSG.do?"):
            return response("cposgcr/show.do", DETAIL)
        assert path == "/cposgcr/verificarAcessoPastaDigital.do"
        assert kwargs["params"] == {"cdProcesso": CODE} and kwargs["accept"] == (403,)
        return response(path, status=403)

    first = response("cpopg/show.do", f'<a href="/cpopg/abrirConsultaProcessoSG.do?nuProcesso={NUMBER}">2º grau</a>')
    monkeypatch.setattr(common, "request", request)
    with pytest.raises(common.EsajBlocked) as error:
        documents.second_instance_records(None, PORTAL, NUMBER, first)
    assert error.value.reason == "password_required"
