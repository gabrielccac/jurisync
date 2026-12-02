"""Check the common shapes on MCP responses produced from offline portal fixtures."""

import asyncio
import re
from contextlib import contextmanager
from datetime import datetime

import pytest
from pydantic import TypeAdapter

from jurisync.connectors.eproc import server as eproc
from jurisync.connectors.esaj import common as esaj_http
from jurisync.connectors.esaj import dashboard, search
from jurisync.connectors.esaj import server as esaj
from jurisync.connectors.jpe import server as jpe
from jurisync.connectors.jte import client as jte_client
from jurisync.connectors.jte import server as jte
from jurisync.connectors.pje import kz_documents
from jurisync.connectors.pje import server as pje
from jurisync.connectors.projudi import server as projudi
from jurisync.connectors.projudi import tjgo_desk
from jurisync.connectors.stj import server as stj
from jurisync.connectors.tjnet import server as tjnet
from jurisync.core import ciencia, cnj, intimacao
from jurisync.core.contracts import Ciencia, IntimacaoFields, Listing, Party, Truncated
from tests.connectors.eproc import fakes as eproc_fakes
from tests.connectors.eproc import test_eproc_ciencia as eproc_read
from tests.connectors.eproc import test_eproc_intimacoes as eproc_panel
from tests.connectors.eproc import test_eproc_process_report as eproc_report
from tests.connectors.eproc import test_eproc_real_fixtures as eproc_pages
from tests.connectors.esaj import test_esaj_process as esaj_process
from tests.connectors.esaj import test_esaj_real_fixtures as esaj_pages
from tests.connectors.jpe import test_jpe as jpe_pages
from tests.connectors.jte import test_jte as jte_pages
from tests.connectors.pje import test_pje_kz as pje_kz
from tests.connectors.projudi import test_projudi as projudi_process
from tests.connectors.projudi import test_projudi_real_fixtures as projudi_pages
from tests.connectors.projudi import test_tjpr as tjpr_desk
from tests.connectors.stj import test_stj as stj_cpe
from tests.connectors.stj import test_stj_real_fixtures as stj_pages
from tests.connectors.tjnet import test_tjnet as tjnet_pages

CIENCIA = TypeAdapter(Ciencia)
INTIMACAO_FIELDS = TypeAdapter(IntimacaoFields)
LISTING = TypeAdapter(Listing[dict[str, object]])
PARTY = TypeAdapter(Party)
TRUNCATED = TypeAdapter(Truncated)


def offline_session(monkeypatch, connector, session):
    monkeypatch.setattr(connector.sessions, "run", lambda _portal, read: read(session))


def call(server, tool, **arguments):
    result = asyncio.run(server.call_tool(tool, arguments))
    assert not result.is_error, tool
    answer = result.structured_content
    assert isinstance(answer, dict) and answer["success"] is True
    return answer


def iso_date(value):
    if value is not None:
        assert isinstance(value, str) and re.fullmatch(
            r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?", value
        )
        datetime.fromisoformat(value)


def nonempty_text(value):
    assert isinstance(value, str) and value.strip()


def check_listing(answer, rows, *, next_call=None):
    LISTING.validate_python({**answer, "items": rows}, strict=True)
    returned, total, more = answer["returned"], answer["total"], answer["next"]
    assert returned == len(rows)
    assert total is None or total >= returned
    if more is not None:
        assert more
        assert total is None or returned < total
    assert more == next_call


def check_intimacoes(rows):
    assert rows
    for row in rows:
        INTIMACAO_FIELDS.validate_python(row, strict=True)
        assert row["situacao"] in intimacao.SITUATIONS
        end, kind = row["prazoFinal"], row["prazoFinalTipo"]
        iso_date(end)
        if end is None:
            assert kind is None
        else:
            assert kind in intimacao.DEADLINE_KINDS
        pending = row["cienciaPendente"]
        assert type(pending) is bool or (pending is None and row["situacao"] == intimacao.UNKNOWN)
        if row.get("cienciaDada") is not None:
            given = row["cienciaDada"]
            assert isinstance(given, dict)
            assert given["em"] is not None
            iso_date(given["em"])
            if given["por"] is not None:
                nonempty_text(given["por"])


def check_ciencia(block):
    CIENCIA.validate_python(block, strict=True)
    assert block["estado"] in ciencia.STATES
    for key in ("aviso", "motivo"):
        if key in block:
            nonempty_text(block[key])
    if block["estado"] != ciencia.NONE:
        nonempty_text(block["aviso"])
    if "intimacoes" in block:
        assert isinstance(block["intimacoes"], list) and block["intimacoes"]
        assert all(isinstance(item, dict) for item in block["intimacoes"])


def check_parties(parties, *, require_pole=True):
    assert isinstance(parties, list) and parties
    for party in parties:
        assert isinstance(party, dict)
        # Eproc notice queues do not include a pole, though the other party fields have the shared shape.
        PARTY.validate_python(party if require_pole else {"pole": "other", **party}, strict=True)
        nonempty_text(party["name"])
        for key in ("role", "taxId"):
            if party.get(key) is not None:
                nonempty_text(party[key])


def test_pje_inbox_contract(monkeypatch):
    offline_session(monkeypatch, pje, pje_kz.Session())
    answer = call(pje.create_server(), "pje_list_intimacoes", portal="trt7-1g")
    assert isinstance(answer["inboxes"], list)
    rows = []
    for inbox in answer["inboxes"]:
        assert isinstance(inbox["rows"], list)
        rows.extend(inbox["rows"])
    check_listing(answer, rows)
    check_intimacoes(rows)
    for row in rows:
        iso_date(row["expedidoEm"])


def test_pje_process_and_document_contracts(monkeypatch):
    offline_session(monkeypatch, pje, pje_kz.Session())
    source = "x" * 500
    monkeypatch.setattr(kz_documents, "extract_document_text", lambda *args, **kwargs: ("extracted", source))
    server = pje.create_server()
    arguments = {"processNumber": pje_kz.NUMBER, "portal": "trt7-1g"}
    process = call(server, "pje_get_process", **arguments)
    check_parties(process["parties"])
    for key in ("filedAt", "lastDistribution"):
        iso_date(process["metadata"][key])
    for day in process["timeline"]:
        iso_date(day["date"])

    read_args = {**arguments, "documentIds": ["9000005"], "textLimit": 200}
    offset = 0
    for _ in range(2):
        answer = call(server, "pje_read_documents", **read_args, offset=offset)
        check_ciencia(answer["ciencia"])
        (document,) = answer["documents"]
        cut = document["truncated"]
        TRUNCATED.validate_python(cut, strict=True)
        shown, total, next_offset = cut["shown"], cut["total"], cut["nextOffset"]
        assert shown == len(document["text"]) and 0 < shown < total == len(source)
        assert offset + shown == next_offset < total
        offset = next_offset

    last = call(server, "pje_read_documents", **read_args, offset=offset)
    check_ciencia(last["ciencia"])
    assert "truncated" not in last["documents"][0]
    assert last["documents"][0]["text"] == source[offset:]


def test_eproc_inbox_contract(monkeypatch):
    portal = "tjsc-1g"
    page = eproc_pages.fixture("tjsc-1g_intimacoes_pendentes.html")
    session = eproc_fakes.by_hash(q=page)
    offline_session(monkeypatch, eproc, (session, eproc_panel.PANEL, eproc_pages.TJSC))
    answer = call(eproc.create_server([portal]), "eproc_list_intimacoes", portal=portal, queue="pending")
    check_listing(answer, answer["items"])
    check_intimacoes(answer["items"])
    for row in answer["items"]:
        # deadlineStart is also the portal's publication status in this queue.
        iso_date(row["requestedAt"])
        iso_date(row["deadlineEnd"])
        check_parties(row["parties"], require_pole=False)


def test_eproc_process_report_contract(monkeypatch):
    portal = "trf6-1g"
    session = eproc_report.report_session()
    offline_session(monkeypatch, eproc, (session, eproc_report.PANEL, eproc_report.BASE))
    answer = call(eproc.create_server([portal]), "eproc_list_processes", portal=portal)
    check_listing(answer, answer["items"])
    (item,) = answer["items"]
    check_parties(item["parties"])
    iso_date(item["lastEventAt"])
    iso_date(item["filedAt"])


def test_eproc_process_ciencia_contract(monkeypatch):
    portal = "trf4-1g-sc"
    session = eproc_read.Portal(citacao_intimacao_pendente_listar=eproc_read.queue(eproc_read.NUMBER))
    offline_session(monkeypatch, eproc, (session, eproc_read.PANEL, eproc_read.PANEL_URL))
    answer = call(eproc.create_server([portal]), "eproc_get_process", portal=portal, processNumber=eproc_read.NUMBER)
    block = answer["ciencia"]
    check_ciencia(block)
    assert block["estado"] == ciencia.PENDING
    (notice,) = block["intimacoes"]
    iso_date(notice["requestedAt"])
    assert notice["deadlineEnd"] is None


@pytest.fixture
def esaj_server(monkeypatch):
    monkeypatch.setattr(esaj.customers, "declared_method", lambda *_: None)
    offline_session(monkeypatch, esaj, None)
    return esaj.create_server(["tjms-esaj", "tjsp-esaj"])


def test_esaj_inbox_contract(monkeypatch, esaj_server):
    monkeypatch.setattr(dashboard, "intimations", lambda *_: esaj_pages.panel_cards())
    monkeypatch.setattr(dashboard, "dashboard_lookup", lambda *_: [])
    answer = call(
        esaj_server,
        "esaj_list_intimacoes",
        portal="tjms-esaj",
        situacao=["prazo_correndo", "desconhecida", "sem_prazo"],
    )
    check_listing(answer, answer["items"])
    check_intimacoes(answer["items"])
    for row in answer["items"]:
        iso_date(row["dataMovimentacao"])
        assert row["processNumber"] is None


def test_esaj_mailbox_continuation_contract(monkeypatch, esaj_server):
    esaj_pages.serve(monkeypatch, "tjms_caixapostal_lista.html")
    answer = call(esaj_server, "esaj_list_messages", portal="tjms-esaj")
    check_listing(answer, answer["items"], next_call={"page": 2})
    assert answer["total"] is None
    for row in answer["items"]:
        iso_date(row["sentAt"])


@pytest.mark.parametrize("unresolved_panel", [False, True])
def test_esaj_process_contract(monkeypatch, esaj_server, unresolved_panel):
    monkeypatch.setattr(dashboard, "intimations", lambda *_: esaj_pages.panel_cards() if unresolved_panel else [])
    monkeypatch.setattr(dashboard, "dashboard_lookup", lambda *_: [])
    monkeypatch.setattr(
        search, "consult", lambda *_args, **_kwargs: esaj_process.reply(esaj_process.fixture("cposg_show.html"))
    )
    monkeypatch.setattr(
        esaj_http,
        "request",
        lambda *_args, **kwargs: esaj_process.reply(
            esaj_process.SECOND_LAST_PAGE if "cursor" in kwargs["params"] else esaj_process.SECOND_FIRST_PAGE
        ),
    )
    answer = call(
        esaj_server, "esaj_get_process", portal="tjsp-esaj", processNumber=esaj_process.NUMBER, instancia="2g"
    )
    check_parties(answer["parties"])
    for movement in answer["movements"]:
        iso_date(movement["date"])
    block = answer["ciencia"]
    check_ciencia(block)
    assert block["estado"] == (ciencia.UNKNOWN if unresolved_panel else ciencia.NONE)
    if unresolved_panel:
        nonempty_text(block["motivo"])


def test_projudi_inbox_contract(monkeypatch):
    desk = tjpr_desk.DeskTest()
    pages = desk.pages()
    pages[("false", "1", False)] = projudi_pages.page(projudi_pages.DESK)
    offline_session(monkeypatch, projudi, desk.routes(pages))
    monkeypatch.setattr(tjgo_desk, "today", lambda: datetime(2026, 11, 27).date())
    answer = call(projudi.create_server([tjpr_desk.KEY]), "projudi_list_intimacoes", portal=tjpr_desk.KEY)
    check_listing(answer, answer["items"])
    check_intimacoes(answer["items"])


def test_projudi_process_contract(monkeypatch):
    offline_session(monkeypatch, projudi, object())
    monkeypatch.setitem(projudi.ADAPTERS, "tjgo-servlet", projudi_process.FakeAdapter({}))
    answer = call(projudi.create_server(["tjgo-1g"]), "projudi_get_process", process_number=projudi_process.NUMBER)
    check_parties(answer["parties"])
    check_ciencia(answer["ciencia"])
    for movement in answer["movements"]:
        iso_date(movement["date"])


def test_stj_inbox_and_process_limited_page_contracts(monkeypatch):
    routes = {
        **stj_cpe.READ_ROUTES,
        ("GET", f"/api/processo/{stj_cpe.REGISTRO}/partesadvogados"): stj_cpe.FakeResponse(
            payload=stj_cpe.PARTIES_LAWYER
        ),
        ("GET", f"/api/processo/{stj_cpe.REGISTRO}/vistasEmAberto"): stj_cpe.FakeResponse(payload=[stj_cpe.VISTA]),
    }
    offline_session(monkeypatch, stj, stj_cpe.session_with(routes))
    monkeypatch.setattr(stj.djen, "fetch_page", lambda *_: {"count": 1, "items": [stj_cpe.DJEN_ITEM]})
    server = stj.create_server()
    answer = call(server, "stj_list_intimacoes")
    check_listing(answer, answer["intimacoes"])
    check_intimacoes(answer["intimacoes"])

    page = stj_pages.answers("stj_cpe_listas.json", "/processosFiltro")[-1][:1]
    routes[("POST", "/api/advogados/processosFiltro")] = stj_cpe.FakeResponse(payload=page)
    processes = call(server, "stj_list_processes", page_size=1)
    check_listing(processes, processes["processes"], next_call={"page": 1})
    (row,) = processes["processes"]
    check_parties(row["parties"])
    iso_date(row["filedAt"])
    iso_date(row["lastPhaseAt"])

    process = call(server, "stj_get_process", process=stj_cpe.REGISTRO)
    check_parties(process["parties"])
    check_ciencia(process["ciencia"])


@pytest.mark.parametrize(("deadline", "expected"), [("15/12/2026", "2026-12-15"), ("15 dias", None)])
def test_jpe_inbox_contract(monkeypatch, deadline, expected):
    routes = jpe_pages.home_routes()
    path = jpe_pages.HOST + "/rupe/portaljus/jpe/comunicacoes.rupe?situacao=PL"
    page = jpe_pages.fixture("synthetic_pendentes_leitura.html")
    page = page.replace(b"<th>Urgente", b"<th>Prazo</th><th>Urgente")
    page = page.replace(b'<td><input type="checkbox"', f'<td>{deadline}</td><td><input type="checkbox"'.encode())
    routes[("GET", path)] = jpe_pages.Response(body=page)
    session, http = jpe_pages.logged_in(routes)
    offline_session(monkeypatch, jpe, session)
    server = jpe.create_server()

    answer = call(server, "jpe_list_intimacoes")
    check_listing(answer, answer["communications"])
    check_intimacoes(answer["communications"])
    (row,) = answer["communications"]
    assert answer["status"] == "pendentes_leitura" and answer["count"] == answer["total"] == 1
    assert row["situacao"] == intimacao.AWAITING_CIENCIA and row["cienciaPendente"] is True
    assert (row["deadline"], row["prazoFinal"], row["prazoFinalTipo"]) == (
        deadline,
        expected,
        "portal" if expected else None,
    )

    empty = call(server, "jpe_list_intimacoes", status="lidas")
    check_listing(empty, empty["communications"])
    assert empty["total"] == 0
    assert http.posted() == []


def test_jpe_process_list_contract(monkeypatch):
    session, _ = jpe_pages.logged_in()
    offline_session(monkeypatch, jpe, session)
    server = jpe.create_server()

    answer = call(server, "jpe_list_processes")
    check_listing(answer, answer["processes"])
    assert answer["total"] == 2 and answer["complete"]

    filtered = call(server, "jpe_list_processes", query="000202")
    check_listing(filtered, filtered["processes"])
    assert filtered["count"] == filtered["total"] == 1
    assert filtered["portalTotal"] == 2 and filtered["complete"]
    assert filtered["processes"][0]["number"] == jpe_pages.N_FREE


def test_tjnet_process_and_document_contracts(monkeypatch):
    portal = tjnet.client.config()
    session = tjnet.client.Session(
        tjnet_pages.FakeHttp(tjnet_pages.api_routes()),
        portal,
        tjnet.client.Page(portal.url(tjnet.client.HOME), tjnet_pages.fixture("synthetic_frameset.html")),
    )
    offline_session(monkeypatch, tjnet, session)
    server = tjnet.create_server()
    arguments = {"process_number": tjnet_pages.NUMBER}

    process = call(server, "tjnet_get_process", **arguments, include_documents=True)
    check_parties(process["parties"])
    iso_date(process.get("distributedAt"))
    for movement in process["movements"]:
        iso_date(movement["date"])
    assert process["documents"][0]["documentId"] == tjnet_pages.DOCUMENT

    read = call(server, "tjnet_read_documents", **arguments, document_ids=[tjnet_pages.DOCUMENT])
    check_ciencia(read["ciencia"])
    assert read["ciencia"]["estado"] == ciencia.UNKNOWN


def test_jte_pauta_orgaos_and_process_contracts(monkeypatch):
    pages = {
        ("2026-12-02", 1): "pauta_2g_page1.json",
        ("2026-12-02", 2): "pauta_2g_page2.json",
        ("2026-12-03", 1): "pauta_1g.json",
    }

    def handler(path, params, grau):
        if path == "orgaosjulgadores":
            return jte_pages.FakeResponse(200, jte_pages.fixture("orgaos_2g.json"))
        if path.startswith("processos/dadosbasicos/"):
            return jte_pages.FakeResponse(200, jte_pages.fixture("dadosbasicos.json") if grau == "2" else [])
        name = pages.get((params["data"], int(params["pagina"])), "pauta_empty.json")
        return jte_pages.FakeResponse(200, jte_pages.fixture(name))

    fake = jte_pages.FakeHttp(handler)

    @contextmanager
    def opened():
        yield fake

    monkeypatch.setattr(jte_client, "open_session", opened)
    server = jte.create_server()

    orgaos = call(server, "jte_list_orgaos_julgadores", tribunal="trt5")
    check_listing(orgaos, orgaos["orgaos"])

    pauta = call(
        server, "jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02", dateTo="2026-12-03"
    )
    check_listing(pauta, pauta["items"])
    check_ciencia(pauta["ciencia"])
    for item in pauta["items"]:
        iso_date(item["date"])
        assert re.fullmatch(cnj.TEXT, item["processNumber"])
        if item["parties"]:
            check_parties(item["parties"])

    partial = call(server, "jte_list_pauta", tribunal="trt5", orgaoJulgadorId=9, dateFrom="2026-12-02", maxPages=1)
    check_listing(partial, partial["items"], next_call={"dateFrom": "2026-12-02", "startPage": 2})

    process = call(server, "jte_get_process", processNumber=jte_pages.NUMBER)
    check_ciencia(process["ciencia"])
    assert process["processNumber"] == jte_pages.NUMBER
