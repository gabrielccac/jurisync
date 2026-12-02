"""JTe connector offline: parsers, tools, paging and the response budget, errors and the host allowlist.

Every fixture is fictitious (invented names, CNJ numbers with check digits 00).
"""

import asyncio
import json
import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from jurisync.connectors.jte import client, parsers, server
from jurisync.core import cnj
from jurisync.core import mcp as core_mcp
from jurisync.core.http import UnsafeUrlError
from jurisync.core.responses import BUDGET, compact

FIXTURES = Path(__file__).parent / "fixtures"
NUMBER = "0000001-00.2026.5.05.0001"


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakeResponse:
    def __init__(self, status: int, payload: Any = None, *, content_type: str = "application/json", text: str = ""):
        self.status_code = status
        self.headers = {"content-type": content_type}
        self._payload = payload
        self._text = text

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeHttp:
    """Answers each GET with ``handler(path, params, grau)``; records what was asked."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, dict[str, str], str]] = []

    def get(self, url, *, params=None, headers=None, timeout=None, allow_redirects=True):
        assert allow_redirects is False and timeout
        path = url.split(client.API, 1)[1]
        grau = headers["X-Grau-Instancia"]
        self.calls.append((url, dict(params or {}), grau))
        return self.handler(path, dict(params or {}), grau)


@pytest.fixture
def http(monkeypatch):
    holder: dict[str, FakeHttp] = {}

    def install(handler):
        fake = FakeHttp(handler)
        holder["http"] = fake

        @contextmanager
        def opened():
            yield fake

        monkeypatch.setattr(client, "open_session", opened)
        return fake

    return install


def call(tool: str, **arguments) -> dict[str, Any]:
    result = asyncio.run(server.create_server().call_tool(tool, arguments))
    assert not result.is_error
    answer = result.structured_content
    assert isinstance(answer, dict) and answer["success"] is True
    return answer


def failure(tool: str, **arguments) -> str:
    with pytest.raises(ToolError) as raised:
        asyncio.run(server.create_server().call_tool(tool, arguments))
    return str(raised.value)


def pauta_handler(pages: dict[tuple[str, int], str]):
    def handler(path, params, grau):
        assert path == "audiencias"
        name = pages.get((params["data"], int(params["pagina"])), "pauta_empty.json")
        return FakeResponse(200, fixture(name))

    return handler


# -- parsers ---------------------------------------------------------------------------------------------------------


def test_orgao_keeps_the_id_and_drops_contacts():
    first, _, missing = (parsers.orgao(row) for row in fixture("orgaos_2g.json"))
    assert first == {
        "id": 9,
        "acronym": "T01",
        "name": "Primeira Turma",
        "collegiate": True,
        "active": True,
        "city": "SALVADOR",
        "state": "BA",
    }
    assert (missing["acronym"], missing["active"], missing["city"]) == (None, False, None)


def test_pauta_item_in_the_platform_shape():
    row = fixture("pauta_2g_page1.json")["resultado"][0]
    item = parsers.pauta_item(row)
    assert item["processNumber"] == NUMBER
    assert item["date"] == "2026-12-02"  # a sessão has no hour: midnight becomes the bare date
    assert (item["class"], item["status"], item["room"], item["order"]) == ("ROT", "Pendente", "PRINCIPAL", 1)
    assert item["parties"] == [
        {"pole": "active", "role": None, "name": "FULANA DE TAL EXEMPLO"},
        {"pole": "passive", "role": None, "name": "EMPRESA FICTÍCIA LTDA"},
        {"pole": "passive", "role": None, "name": "OUTRA EMPRESA INVENTADA S.A."},
    ]
    assert item["digitalCourt"] is True
    assert "videoUrl" not in item


def test_audiencia_keeps_its_hour_and_video_link():
    item = parsers.pauta_item(fixture("pauta_1g.json")["resultado"][0])
    assert item["date"] == "2026-12-03T08:30:00"
    assert item["videoUrl"] == "https://videoconferencia.exemplo.invalid/sala-1"


def test_process_number_is_masked_and_odd_text_kept():
    assert parsers.process_number("00000010020265050001") == NUMBER
    assert parsers.process_number(" 123 ") == "123"
    assert parsers.process_number(None) is None


def test_filters_ignore_case_and_accents():
    item = parsers.pauta_item(fixture("pauta_2g_page1.json")["resultado"][1])
    assert parsers.matches(item, party=parsers.folded("jose inventado"))
    assert parsers.matches(item, party=parsers.folded("Comércio"), status="adiado")
    assert not parsers.matches(item, status="julgado")
    assert not parsers.matches(item, number="00000010020265050001")
    assert parsers.matches(item, number="00000020020265050002")


def test_page_counts_tolerate_missing_fields():
    assert parsers.page_counts({}) == (0, 0)
    assert parsers.page_rows({"resultado": [{"indice": 1}, "x"]}) == [{"indice": 1}]


def test_basic_data():
    (row,) = parsers.basic_data(fixture("dadosbasicos.json"), "2g")
    assert row == {
        "instance": "2g",
        "processNumber": NUMBER,
        "processId": 101,
        "class": "RECURSO ORDINÁRIO TRABALHISTA",
        "orgaoJulgadorCode": "9",
        "secret": False,
        "digitalCourt": True,
    }


# -- client ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["trt5", "TRT5", "trt-5", "5", "05", " TRT 5 "])
def test_tribunal_key_accepts_the_usual_spellings(value):
    assert client.tribunal_key(value) == "trt5"


@pytest.mark.parametrize("value", ["tjba", "trt0", "trt25", "", "5a"])
def test_tribunal_key_refuses_what_is_not_a_trt(value):
    with pytest.raises(client.InputError):
        client.tribunal_key(value)


def test_tribunal_not_registered_is_not_supported(monkeypatch):
    monkeypatch.setattr(client, "tribunals", lambda: {"trt5": "pje.trt5.jus.br"})
    with pytest.raises(client.NotSupported, match="TRT8"):
        client.tribunal_key("trt8")


def test_the_registered_trts_come_from_the_portal_registry():
    hosts = client.tribunals()
    assert hosts["trt5"] == "pje.trt5.jus.br"
    assert all(key.startswith("trt") and host == f"pje.{key}.jus.br" for key, host in hosts.items())


def test_tribunal_of_a_process_number():
    assert client.tribunal_of(NUMBER) == "trt5"
    with pytest.raises(client.InputError, match="Justiça do Trabalho"):
        client.tribunal_of("0000001-00.2026.8.05.0001")
    with pytest.raises(client.NotSupported, match="TST"):
        client.tribunal_of("0000001-00.2026.5.00.0000")
    with pytest.raises(client.InputError):
        client.tribunal_of("123")


def test_url_stays_on_the_allowlisted_api(monkeypatch):
    assert client.url("trt5", "audiencias") == "https://pje.trt5.jus.br/pje-consulta-api/api/audiencias"
    monkeypatch.setattr(client, "tribunals", lambda: {"trt5": "pje.trt5.jus.br", "trt7": "evil.example.com"})
    with pytest.raises(UnsafeUrlError):
        client.url("trt7", "audiencias")
    assert "evil.example.com" not in client.HOSTS and len(client.HOSTS) == 24


def test_every_request_names_the_instance():
    fake = FakeHttp(lambda *_: FakeResponse(200, fixture("orgaos_2g.json")))
    client.orgaos_julgadores(fake, "trt5", "1g")
    url, params, grau = fake.calls[0]
    assert (url, params, grau) == (client.url("trt5", "orgaosjulgadores"), {"somenteOJCs": "true"}, "1")


@pytest.mark.parametrize(
    ("response", "error", "text"),
    [
        (FakeResponse(405, content_type="text/html"), client.PortalUnavailable, "without JSON"),
        (FakeResponse(202, content_type="text/html"), client.PortalUnavailable, "without JSON"),
        (FakeResponse(400, fixture("error_dv.json")), client.InputError, "ARQ-033"),
        (FakeResponse(404, fixture("error_grau.json")), client.NotFound, "ARQ-012"),
        (FakeResponse(500, fixture("error_grau.json")), client.PortalUnavailable, "ARQ-012"),
        (FakeResponse(429, {}), client.PortalUnavailable, "HTTP 429"),
        (FakeResponse(403, {}), client.PortalError, "403"),
        (FakeResponse(200, None), client.PortalError, "does not parse"),
    ],
)
def test_api_failures_map_to_the_standard_errors(response, error, text):
    fake = FakeHttp(lambda *_: response)
    with pytest.raises(error, match=text):
        client.get(fake, "trt5", "2g", "audiencias")


def test_unexpected_shapes_are_portal_errors():
    fake = FakeHttp(lambda *_: FakeResponse(200, {"not": "a list"}))
    with pytest.raises(client.PortalError):
        client.orgaos_julgadores(fake, "trt5", "2g")
    fake = FakeHttp(lambda *_: FakeResponse(200, []))
    with pytest.raises(client.PortalError):
        client.pauta_page(fake, "trt5", "2g", 9, "2026-12-02", 1)
    fake = FakeHttp(lambda *_: FakeResponse(200, {}))
    with pytest.raises(client.PortalError):
        client.basic_data(fake, "trt5", "2g", NUMBER)


def test_instance_must_be_known():
    with pytest.raises(client.InputError):
        client.instance_code("3g")


# -- tools -----------------------------------------------------------------------------------------------------------


def test_tools_are_read_only_and_named_by_the_vocabulary():
    tools = server.create_server()._tool_manager.list_tools()
    assert sorted(tool.name for tool in tools) == ["jte_get_process", "jte_list_orgaos_julgadores", "jte_list_pauta"]
    for tool in tools:
        assert tool.annotations is core_mcp.READ_ONLY
        assert tool.title
        assert len(tool.description or "") <= 800


def test_nothing_to_configure():
    assert server.configured_portals() == ()


def test_list_orgaos(http):
    fake = http(lambda path, params, grau: FakeResponse(200, fixture("orgaos_2g.json")))
    answer = call("jte_list_orgaos_julgadores", tribunal="TRT5")
    assert (answer["tribunal"], answer["instance"], answer["returned"], answer["total"], answer["next"]) == (
        "trt5",
        "2g",
        3,
        3,
        None,
    )
    assert answer["orgaos"][0]["id"] == 9
    assert fake.calls[0][2] == "2"


def test_pauta_reads_every_page_of_the_day(http):
    fake = http(pauta_handler({("2026-12-02", 1): "pauta_2g_page1.json", ("2026-12-02", 2): "pauta_2g_page2.json"}))
    answer = call("jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02")
    assert [item["processNumber"] for item in answer["items"]] == [
        NUMBER,
        "0000002-00.2026.5.05.0002",
        "0000003-00.2026.5.05.0003",
    ]
    assert (answer["returned"], answer["total"], answer["next"], answer["complete"]) == (3, 3, None, True)
    assert answer["ciencia"]["estado"] == "nenhuma" and "não registra ciência" in answer["ciencia"]["aviso"]
    assert [params["pagina"] for _, params, _ in fake.calls] == ["1", "2"]
    assert all(
        params["idOj"] == "9" and params["tamanhoPagina"] == str(client.PAGE_SIZE) for _, params, _ in fake.calls
    )


def test_pauta_period_reads_one_request_per_empty_day(http):
    fake = http(pauta_handler({("2026-12-03", 1): "pauta_1g.json"}))
    answer = call(
        "jte_list_pauta", tribunal="trt5", orgaoJulgadorId=85, instance="1g", dateFrom="2026-12-01", dateTo="2026-12-04"
    )
    assert [params["data"] for _, params, _ in fake.calls] == ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]
    assert {grau for _, _, grau in fake.calls} == {"1"}
    assert (answer["returned"], answer["total"], answer["dateFrom"], answer["dateTo"]) == (
        1,
        1,
        "2026-12-01",
        "2026-12-04",
    )


def test_pauta_page_limit_resumes_at_the_page_not_read(http):
    http(pauta_handler({("2026-12-02", 1): "pauta_2g_page1.json", ("2026-12-02", 2): "pauta_2g_page2.json"}))
    answer = call("jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02", maxPages=1)
    # The day was reached, so the API's count for the whole period is known even with a page left.
    assert (answer["returned"], answer["total"], answer["complete"]) == (2, 3, False)
    assert answer["next"] == {"dateFrom": "2026-12-02", "startPage": 2}
    rest = call("jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02", maxPages=1, startPage=2)
    assert [item["processId"] for item in rest["items"]] == [103]
    assert (rest["total"], rest["complete"], rest["next"]) == (None, True, None)  # started mid-day: no count


def test_pauta_total_is_unknown_while_a_day_was_not_reached(http):
    pages = {("2026-12-02", 1): "pauta_1g.json", ("2026-12-03", 1): "pauta_1g.json"}
    fake = http(pauta_handler(pages))
    answer = call(
        "jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02", dateTo="2026-12-03", maxPages=1
    )
    assert (answer["returned"], answer["total"], answer["complete"]) == (1, None, False)
    assert answer["next"] == {"dateFrom": "2026-12-03", "startPage": 1}
    assert [params["data"] for _, params, _ in fake.calls] == ["2026-12-02"]


def test_pauta_day_beyond_the_page_ceiling_still_has_a_next(http):
    def handler(path, params, grau):
        page = int(params["pagina"])
        row = {**fixture("pauta_2g_page2.json")["resultado"][0], "idProcesso": page}
        return FakeResponse(200, {"pagina": page, "qtdPaginas": 51, "totalRegistros": 51, "resultado": [row]})

    http(handler)
    answer = call("jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02", maxPages=50)
    assert (answer["returned"], answer["total"], answer["complete"]) == (50, 51, False)
    assert answer["next"] == {"dateFrom": "2026-12-02", "startPage": 51}
    last = call("jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02", maxPages=50, startPage=51)
    assert ([item["processId"] for item in last["items"]], last["complete"], last["next"]) == ([51], True, None)
    assert last["total"] is None
    filtered_last = call(
        "jte_list_pauta",
        tribunal="trt5",
        orgaoJulgadorId=9,
        dateFrom="2026-12-02",
        status="julgado",
        maxPages=50,
        startPage=51,
    )
    assert (filtered_last["returned"], filtered_last["total"], filtered_last["complete"]) == (1, None, True)


def test_pauta_filters_and_unknown_total_while_incomplete(http):
    http(pauta_handler({("2026-12-02", 1): "pauta_2g_page1.json", ("2026-12-02", 2): "pauta_2g_page2.json"}))
    answer = call("jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02", party="jose")
    assert [item["processId"] for item in answer["items"]] == [102]
    assert answer["total"] == 1
    partial = call(
        "jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02", status="julgado", maxPages=1
    )
    assert (partial["returned"], partial["total"]) == (0, None)
    assert partial["next"] == {"dateFrom": "2026-12-02", "startPage": 2}
    by_number = call(
        "jte_list_pauta",
        tribunal="trt5",
        orgaoJulgadorId=9,
        dateFrom="2026-12-02",
        processNumber="00000030020265050003",
    )
    assert [item["processId"] for item in by_number["items"]] == [103]


def test_pauta_answer_stays_under_the_budget_and_continues_with_offset(http):
    row = fixture("pauta_2g_page1.json")["resultado"][0]
    long_party = [{"nome": f"PARTE FICTÍCIA NÚMERO {index} " + "X" * 80} for index in range(10)]
    rows = [{**row, "indice": index, "idProcesso": index, "poloPassivo": long_party} for index in range(1, 101)]
    pages = {page: {"pagina": page, "qtdPaginas": 3, "totalRegistros": 300, "resultado": rows} for page in (1, 2, 3)}
    http(lambda path, params, grau: FakeResponse(200, pages[int(params["pagina"])]))
    first = call("jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02")
    assert len(compact(first)) <= BUDGET
    assert first["returned"] < 300 and first["total"] == 300
    assert first["next"] == {"offset": first["returned"]}
    second = call("jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02", offset=first["returned"])
    assert len(compact(second)) <= BUDGET
    assert second["returned"] > 0


HUGE = "Z" * 70_000  # one portal field larger than the whole answer budget


def test_pauta_single_huge_row_stays_under_the_budget(http):
    row = fixture("pauta_2g_page1.json")["resultado"][0]
    many = [{"nome": f"PARTE INVENTADA {index} {HUGE[:2000]}"} for index in range(200)]
    huge = {
        **row,
        "idProcesso": HUGE,
        "indice": HUGE,
        "sala": HUGE,
        "tipo": HUGE,
        "classeProcesso": HUGE,
        "status": HUGE,
        "poloPassivo": many,
    }
    payload = {"pagina": 1, "qtdPaginas": 1, "totalRegistros": 1, "resultado": [huge]}
    assert len(json.dumps(payload)) > 65_000
    http(lambda *_: FakeResponse(200, payload))
    answer = call("jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02")
    assert len(compact(answer)) <= BUDGET
    assert answer["returned"] == 1 and answer["next"] is None
    (item,) = answer["items"]
    assert len(item["processId"]) == parsers.TEXT_LIMIT and item["processId"].endswith("…")
    assert len(item["room"]) == parsers.TEXT_LIMIT and item["room"].endswith("…")
    assert len(item["parties"]) == parsers.PARTY_LIMIT and item["partiesOmitted"] == 201 - parsers.PARTY_LIMIT


def test_pauta_party_filter_matches_parties_beyond_the_display_limit(http):
    row = fixture("pauta_2g_page1.json")["resultado"][0]
    others = [{"nome": f"PARTE FICTÍCIA {index}"} for index in range(1, 20)]
    target = {"nome": "MARIA HELENA ALVO FICTÍCIA"}
    extra = [{"nome": f"PARTE EXTRA {index}"} for index in range(22, 26)]
    wide = {**row, "poloAtivo": [{"nome": "AUTOR FICTÍCIO"}], "poloPassivo": [*others, target, *extra]}
    http(lambda *_: FakeResponse(200, {"pagina": 1, "qtdPaginas": 1, "totalRegistros": 1, "resultado": [wide]}))
    answer = call("jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02", party="helena alvo")
    assert answer["returned"] == 1 and answer["total"] == 1
    assert len(answer["items"][0]["parties"]) == parsers.PARTY_LIMIT
    assert answer["items"][0]["partiesOmitted"] == 5


def test_orgaos_huge_id_stays_under_the_budget_without_looping_next(http):
    base = fixture("orgaos_2g.json")[0]
    http(lambda *_: FakeResponse(200, [{**base, "id": HUGE, "descricao": HUGE}]))
    answer = call("jte_list_orgaos_julgadores", tribunal="trt5")
    assert len(compact(answer)) <= BUDGET
    assert answer["returned"] == 1 and answer["next"] is None
    assert len(answer["orgaos"][0]["id"]) == parsers.TEXT_LIMIT


def test_orgaos_stay_under_the_budget_and_continue_with_offset(http):
    base = fixture("orgaos_2g.json")[0]
    rows = [{**base, "id": index, "descricao": f"Órgão fictício {index} {HUGE[:400]}"} for index in range(1, 401)]
    assert len(json.dumps(rows)) > 65_000
    http(lambda *_: FakeResponse(200, rows))
    first = call("jte_list_orgaos_julgadores", tribunal="trt5")
    assert len(compact(first)) <= BUDGET
    assert first["returned"] < 400 and first["total"] == 400
    assert first["next"] == {"offset": first["returned"]}
    second = call("jte_list_orgaos_julgadores", tribunal="trt5", offset=first["returned"])
    assert len(compact(second)) <= BUDGET and second["orgaos"][0]["id"] == first["returned"] + 1


def test_get_process_stays_under_the_budget(http):
    row = fixture("dadosbasicos.json")[0]
    rows = [{**row, "id": index, "classe": HUGE, "codigoOrgaoJulgador": HUGE} for index in range(400)]
    assert len(json.dumps(rows)) > 65_000
    http(lambda *_: FakeResponse(200, rows))
    answer = call("jte_get_process", processNumber=NUMBER)
    assert len(compact(answer)) <= BUDGET
    assert answer["complete"] is False and 0 < len(answer["instances"]) < 800
    assert "pje_get_process" in answer["note"]
    assert len(answer["instances"][0]["class"]) == parsers.TEXT_LIMIT


@pytest.mark.parametrize(
    ("arguments", "text"),
    [
        ({"dateFrom": "02/12/2026"}, "dateFrom must be a real day written AAAA-MM-DD"),
        ({"dateFrom": "20261202"}, "dateFrom must be a real day written AAAA-MM-DD"),
        ({"dateFrom": ""}, "dateFrom must be a real day written AAAA-MM-DD"),
        ({"dateFrom": "2026-02-31"}, "dateFrom must be a real day written AAAA-MM-DD"),
        ({"dateFrom": "2026-12-01", "dateTo": ""}, "dateTo must be a real day written AAAA-MM-DD"),
        ({"dateFrom": "2026-12-01", "dateTo": "31/02/2026"}, "dateTo must be a real day written AAAA-MM-DD"),
        ({"dateFrom": "2026-12-05", "dateTo": "2026-12-01"}, "before dateFrom"),
        ({"dateFrom": "2026-12-01", "dateTo": "2027-01-15"}, "at most 31 days"),
        ({"dateFrom": "2026-12-01", "processNumber": "123"}, "20 digits"),
        ({"dateFrom": "2026-12-01", "tribunal": "tjba"}, "must be a TRT"),
    ],
)
def test_pauta_input_errors(http, arguments, text):
    fake = http(pauta_handler({}))
    message = failure("jte_list_pauta", **{"tribunal": "trt5", "orgaoJulgadorId": 9, **arguments})
    assert "[invalid_input]" in message and text in message
    assert fake.calls == []


@pytest.mark.parametrize(
    "payload",
    [
        {"codigoErro": "ARQ-999", "mensagem": "erro fictício"},
        {"codigoErro": 0},
        {"pagina": 1, "tamanhoPagina": 100, "qtdPaginas": None, "totalRegistros": None},
        {"pagina": 1, "qtdPaginas": 1, "totalRegistros": True, "resultado": []},
        {"pagina": 1, "qtdPaginas": False, "totalRegistros": 0, "resultado": []},
        {"pagina": 1, "qtdPaginas": 1, "totalRegistros": 1, "resultado": [False]},
        {"pagina": 1, "qtdPaginas": 0, "totalRegistros": 1},
        {"pagina": 1},
        {"pagina": 1, "qtdPaginas": 1, "totalRegistros": 2},
        {"pagina": 1, "qtdPaginas": 1, "totalRegistros": 2, "resultado": None},
        {"pagina": 1, "qtdPaginas": 1, "totalRegistros": 2, "resultado": "x"},
    ],
)
def test_pauta_error_or_malformed_200_is_a_portal_error_not_an_empty_day(http, payload):
    http(lambda *_: FakeResponse(200, payload))
    message = failure("jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02")
    assert "[portal_error]" in message


def test_pauta_204_is_an_empty_day_without_waf_advice(http):
    http(lambda *_: FakeResponse(204, content_type=""))
    answer = call("jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02")
    assert (answer["returned"], answer["total"], answer["complete"], answer["next"]) == (0, 0, True, None)


def test_get_process_204_in_both_instances_is_not_found_without_waf_advice(http):
    http(lambda *_: FakeResponse(204, content_type=""))
    message = failure("jte_get_process", processNumber=NUMBER)
    assert "[not_found]" in message and "WAF" not in message


def test_orgaos_error_200_is_a_portal_error(http):
    http(lambda *_: FakeResponse(200, {"codigoErro": "ARQ-999", "mensagem": "erro fictício"}))
    assert "[portal_error]" in failure("jte_list_orgaos_julgadores", tribunal="trt5")


def test_get_process_never_logs_the_process_number(http, caplog):
    http(lambda path, params, grau: FakeResponse(200, fixture("dadosbasicos.json")))
    with caplog.at_level(logging.DEBUG):
        call("jte_get_process", processNumber=NUMBER)
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "dadosbasicos/{process}" in text
    assert cnj.digits(NUMBER) not in text and NUMBER not in text


def test_logged_url_masks_only_a_process_number():
    base = "https://pje.trt5.jus.br/pje-consulta-api/api/processos/dadosbasicos/"
    assert client.logged_url(base + "00000010020265050001") == base + "{process}"
    assert client.logged_url(base + "00000010020265050001?x=1") == base + "{process}?x=1"
    assert client.logged_url("https://pje.trt5.jus.br/pje-consulta-api/api/audiencias") == (
        "https://pje.trt5.jus.br/pje-consulta-api/api/audiencias"
    )


def test_portal_dates_in_brazilian_format_become_iso():
    assert parsers.moment("02/12/2026") == "2026-12-02"
    assert parsers.moment("02/12/2026 14:00") == "2026-12-02T14:00:00"
    assert parsers.moment("02/12/2026 00:00") == "2026-12-02"
    assert parsers.moment("2026-12-02T09:30:00") == "2026-12-02T09:30:00"
    assert parsers.moment("") is None
    row = {**fixture("pauta_1g.json")["resultado"][0], "data": "03/12/2026 08:30"}
    assert parsers.pauta_item(row)["date"] == "2026-12-03T08:30:00"


def test_descriptions_say_the_cost():
    for tool in server.create_server()._tool_manager.list_tools():
        assert "Cost:" in (tool.description or ""), tool.name
        assert len(tool.description or "") <= 800


def test_pauta_waf_answer_is_a_retryable_unavailability(http):
    http(lambda *_: FakeResponse(405, content_type="text/html"))
    message = failure("jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02")
    assert "[portal_unavailable]" in message and "AWS WAF" in message and "retryable=true" in message


def test_network_failure_is_portal_unavailable(http):
    def broken(*_):
        raise ConnectionError("reset")

    http(broken)
    assert "[portal_unavailable]" in failure("jte_list_orgaos_julgadores", tribunal="trt5")


def test_get_process_reads_both_instances(http):
    def handler(path, params, grau):
        assert path == "processos/dadosbasicos/00000010020265050001"
        return FakeResponse(200, fixture("dadosbasicos.json")) if grau == "2" else FakeResponse(200, [])

    fake = http(handler)
    answer = call("jte_get_process", processNumber="00000010020265050001")
    assert (answer["tribunal"], answer["processNumber"]) == ("trt5", NUMBER)
    assert [row["instance"] for row in answer["instances"]] == ["2g"]
    assert answer["ciencia"]["estado"] == "nenhuma"
    assert [grau for _, _, grau in fake.calls] == ["1", "2"]


def test_get_process_not_found(http):
    http(
        lambda path, params, grau: (
            FakeResponse(404, fixture("error_grau.json")) if grau == "1" else FakeResponse(200, [])
        )
    )
    assert "[not_found]" in failure("jte_get_process", processNumber=NUMBER)


def test_get_process_refuses_other_branches_before_any_request(http):
    fake = http(lambda *_: pytest.fail("no request expected"))
    assert "[invalid_input]" in failure("jte_get_process", processNumber="0000001-00.2026.8.05.0001")
    assert "[not_supported]" in failure("jte_get_process", processNumber="0000001-00.2026.5.00.0000")
    assert fake.calls == []


def test_get_process_bad_check_digits_come_back_as_input_error(http):
    http(lambda *_: FakeResponse(400, fixture("error_dv.json")))
    message = failure("jte_get_process", processNumber=NUMBER)
    assert "[invalid_input]" in message and "ARQ-033" in message
