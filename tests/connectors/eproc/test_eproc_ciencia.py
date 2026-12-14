"""The ciência block of eproc process reads, over the real parsers and a session faked by URL."""

import asyncio
import json
import unittest
from unittest import mock

from jurisync.connectors.eproc import ciencia, client, notices, process, server
from jurisync.connectors.eproc.parsers import parse_panel
from jurisync.core import credentials, service
from jurisync.core.session_pool import SessionExpired
from tests.connectors.eproc.fakes import Response, Session

NUMBER = "5000001-00.2026.4.04.7207"
OTHER = "5000002-00.2026.4.04.7207"
BASE = "https://eproc.jfsc.jus.br/eprocV2/"
PANEL_URL = BASE + "controlador.php?acao=painel_adv_listar&hash=p"
SEARCH = '<form id="formPesquisaRapida" action="controlador.php?acao=processo_pesquisa_rapida&amp;hash=s" method="post"><input name="txtNumProcessoPesquisaRapida"><input name="btnPesquisaRapidaSubmit"><input name="acao_retorno_pesquisa_rapida" value="painel_adv_listar"></form>'
PANEL = SEARCH + '<a href="controlador.php?acao=citacao_intimacao_pendente_listar&amp;hash=q">Pendentes</a>'
EVENTS_URL = "controlador_ajax.php?acao_ajax=montar_tabela_eventos_filtrados&hash=e"
INTIMACAO = "Refer. ao Evento: 2 (AUTOR - Parte de teste) Prazo: 15 dias Status:AGUARD. ABERTURA"


def document(doc, event):
    href = f"controlador.php?acao=acessar_documento&amp;doc={doc}&amp;evento={event}&amp;key=k&amp;hash=h{doc}"
    return f'<a class="infraLinkDocumento" data-doc="{doc}" href="{href}" title="DOC{doc}">DOC{doc}</a>'


def event(number, description, extra="", documents=""):
    return (
        f'<tr id="trEvento{number}"><td>{number}</td><td>0{number}/11/2026 10:00:00</td>'
        f'<td><label class="infraEventoDescricao">{description}</label> {extra}</td>'
        f'<td><label class="infraEventoUsuario">u</label></td><td>{documents}</td></tr>'
    )


def timeline(intimacao=INTIMACAO):
    return (
        '<table id="tblEventos">'
        + event(3, "Expedida/certificada a intimação eletrônica", intimacao)
        + event(2, "Despacho/Decisão", documents=document(20, 2))
        + event(1, "Distribuído por sorteio", documents=document(10, 1))
        + "</table>"
    )


def detail(events_url=EVENTS_URL, intimacao=INTIMACAO):
    script = f"<script>var u = '{events_url}';</script>" if events_url else ""
    return f'<span id="txtNumProcesso">{NUMBER}</span>{script}{timeline(intimacao)}'


def queue(*numbers, total=None):
    rows = "".join(
        '<tr class="infraTrClara"><td><input class="infraCheckbox" value="7"></td>'
        f'<td><a href="controlador.php?acao=processo_selecionar&amp;hash=x">{number}</a></td>'
        "<td>Classe</td><td>Assunto</td><td>Intimação - 15 dias</td><td>03/11/2026 10:00:00</td><td></td><td></td></tr>"
        for number in numbers
    )
    header = "<tr>" + "<th>c</th>" * 8 + "</tr>"
    count = len(numbers) if total is None else total
    return f'<input name="hdnInfraNroItens" value="{count}"><table class="infraTable">{header}{rows}</table>'


class Portal(Session):
    """A session that answers by eproc action, so a test can say what was (not) requested."""

    def __init__(self, **pages):
        super().__init__()
        self.pages = {"detail": detail(), "events": timeline(), **pages}
        self.actions = []

    def route(self, method, url, data):
        action = url.split("acao_ajax=" if "acao_ajax=" in url else "acao=")[1].split("&")[0]
        self.actions.append(action)
        if action == "processo_pesquisa_rapida":
            return Response(
                status=302, url=BASE, headers={"Location": "controlador.php?acao=processo_selecionar&hash=d"}
            )
        if action in ("processo_selecionar", "montar_tabela_eventos_filtrados"):
            action = {"processo_selecionar": "detail"}.get(action, "events")
        if action == "acessar_documento":
            doc = url.split("doc=")[1].split("&")[0]
            target = f"{BASE}controlador.php?acao=acessar_documento_implementacao&doc={doc}&hash=i"
            return f'<iframe id="conteudoIframe" src="{target}"></iframe>'
        if action == "acessar_documento_implementacao":
            return f"<html><p>{NUMBER}</p><p>teor do documento</p></html>"
        return self.pages[action]

    @property
    def opened(self):
        return [action for action in self.actions if action.startswith("acessar_documento")]


def read(portal, document_ids, *, panel=PANEL, **kwargs):
    return process.fetch_process(
        NUMBER, "page", document_ids, session=portal, panel_html=panel, panel_url=PANEL_URL, portal="jfsc", **kwargs
    )


READ = ["acessar_documento", "acessar_documento_implementacao"]


def test_pending_mcp_listing_refetches_after_opening_document(monkeypatch):
    key = "trf4-1g-sc"
    queue_action = "citacao_intimacao_pendente_listar"

    class PendingPortal(Portal):
        def route(self, method, url, data):
            result = super().route(method, url, data)
            if self.actions[-1] == "acessar_documento_implementacao":
                self.pages[queue_action] = queue()
            return result

    portal = PendingPortal(**{queue_action: queue(NUMBER)})
    monkeypatch.setenv("JURISYNC_READ_CACHE", "on")
    monkeypatch.setenv("JURISYNC_READ_CACHE_TTL_EPROC_LIST_INTIMACOES", "30")
    monkeypatch.setattr(service, "reads", service.ReadCache())
    monkeypatch.setattr(server.sessions, "run", lambda _, read: read((portal, PANEL, PANEL_URL)))
    mcp = server.create_server((key,))

    async def scenario():
        args = {"portal": key, "queue": "pending"}
        pending = await mcp.call_tool("eproc_list_intimacoes", args)
        assert pending.structured_content["items"][0]["cienciaPendente"] is True
        assert await mcp.call_tool("eproc_list_intimacoes", args) == pending
        assert portal.actions.count(queue_action) == 1
        opened = await mcp.call_tool(
            "eproc_get_process", {"portal": key, "processNumber": NUMBER, "documentIds": ["20"]}
        )
        assert opened.structured_content["ciencia"]["estado"] == "dada"
        updated = await mcp.call_tool("eproc_list_intimacoes", args)
        assert updated.structured_content["items"] == []
        assert portal.actions.count(queue_action) == 3

    with credentials.scope("office-p1"):
        asyncio.run(scenario())


def test_incomplete_pending_queue_is_retried_within_the_same_eproc_session():
    queue_action = "citacao_intimacao_pendente_listar"
    portal = Portal(**{queue_action: queue(OTHER, total=2)})
    panel = parse_panel(PANEL, BASE)

    first = notices.pending_queues(portal, panel, panel_url=PANEL_URL, portal="jfsc")
    assert first[0][2] is False and first[0][3] is None
    portal.pages[queue_action] = queue()
    recovered = notices.pending_queues(portal, panel, panel_url=PANEL_URL, portal="jfsc")
    assert recovered == [("pending", [], True, None)]
    assert notices.pending_queues(portal, panel, panel_url=PANEL_URL, portal="jfsc") == recovered
    assert portal.actions.count(queue_action) == 2


class CienciaNoticeTest(unittest.TestCase):
    def test_no_pending_intimacao_reads_and_says_none(self):
        portal = Portal(citacao_intimacao_pendente_listar=queue(OTHER))
        result = read(portal, ["20"])
        self.assertEqual(result["attachments"][0]["extractionStatus"], "extracted")
        self.assertIn("teor do documento", result["attachments"][0]["text"])
        self.assertEqual(portal.opened, READ)
        self.assertEqual(result["ciencia"], {"estado": "nenhuma"})
        # An empty queue that says it is empty is "nothing pending" too.
        result = read(Portal(citacao_intimacao_pendente_listar=queue()), ["10"])
        self.assertEqual(len(result["attachments"]), 1)
        self.assertEqual(result["ciencia"], {"estado": "nenhuma"})

    def test_without_document_ids_nothing_is_opened_and_a_pending_intimacao_is_announced(self):
        portal = Portal(citacao_intimacao_pendente_listar=queue(OTHER, NUMBER))
        result = read(portal, None)
        self.assertTrue(result["success"])
        self.assertEqual(portal.opened, [])
        notice = result["ciencia"]
        self.assertEqual(notice["estado"], "pendente")
        self.assertEqual(notice["intimacoes"][0]["queue"], "pending")
        self.assertIn("nenhum documento foi aberto", notice["aviso"])
        self.assertNotIn("documentosDaIntimacao", notice)
        result = read(Portal(citacao_intimacao_pendente_listar=queue(OTHER)), None)
        self.assertEqual(result["ciencia"], {"estado": "nenhuma"})
        portal = Portal(citacao_intimacao_pendente_listar=Response("erro", status=500))
        result = read(portal, None)
        self.assertTrue(result["success"])
        self.assertEqual(portal.opened, [])
        self.assertEqual(result["ciencia"]["estado"], "desconhecida")
        self.assertIn("Não foi possível verificar", result["ciencia"]["aviso"])
        self.assertTrue(result["ciencia"]["motivo"])

    def test_an_intimacao_awaiting_the_djen_says_so_and_the_read_lists_its_deadlines(self):
        waiting = queue(NUMBER).replace("<td></td><td></td></tr>", "<td>Aguarda publicação no DJEN</td><td></td></tr>")
        result = read(Portal(citacao_intimacao_pendente_listar=waiting), None)
        self.assertEqual(result["ciencia"]["estado"], "pendente")
        self.assertIn("aguarda a publicação no DJEN", result["ciencia"]["aviso"])
        self.assertEqual([item["eventId"] for item in result["prazos"]], ["3"])
        self.assertEqual(result["prazos"][0]["status"], "aguardando_abertura")
        result = read(Portal(citacao_intimacao_pendente_listar=queue(NUMBER)), None)
        self.assertNotIn("DJEN", result["ciencia"]["aviso"])

    def test_pending_queues_are_read_once_per_session_and_again_for_a_document_read(self):
        portal = Portal(citacao_intimacao_pendente_listar=queue(NUMBER))

        def reads():
            return portal.actions.count("citacao_intimacao_pendente_listar")

        with mock.patch.object(notices, "clock", return_value=1000.0):
            for _ in range(3):
                self.assertEqual(read(portal, None)["ciencia"]["estado"], "pendente")
            self.assertEqual(reads(), 1)
            opened = read(portal, ["20"])
            self.assertEqual(opened["ciencia"]["estado"], "dada")  # read now, then dropped
            self.assertEqual(reads(), 2)
            read(portal, None)
            self.assertEqual(reads(), 3)
            other = Portal(citacao_intimacao_pendente_listar=queue())
            read(other, None)  # another session (portal or office) reads its own
            self.assertEqual(other.actions.count("citacao_intimacao_pendente_listar"), 1)
        with mock.patch.object(notices, "clock", return_value=1000.0 + notices.PENDING_TTL):
            read(portal, None)
        self.assertEqual(reads(), 4)
        # A failed reading is not kept: the next call tries again.
        failing = Portal(citacao_intimacao_pendente_listar=Response("erro", status=500))
        read(failing, None)
        read(failing, None)
        self.assertEqual(failing.actions.count("citacao_intimacao_pendente_listar"), 2)

    def test_a_document_read_checks_the_queues_again_instead_of_the_memo(self):
        portal = Portal(citacao_intimacao_pendente_listar=queue())

        def reads():
            return portal.actions.count("citacao_intimacao_pendente_listar")

        with mock.patch.object(notices, "clock", return_value=1000.0):
            read(portal, None)
            read(portal, None)
            self.assertEqual(reads(), 1)
            # An intimação arrives within the memo's lifetime: the document read must not report the old reading.
            portal.pages["citacao_intimacao_pendente_listar"] = queue(NUMBER)
            self.assertEqual(read(portal, ["20"])["ciencia"]["estado"], "dada")
            self.assertEqual(reads(), 2)

    def test_a_queue_answering_the_login_page_expires_the_session_before_anything_opens(self):
        portal = Portal(citacao_intimacao_pendente_listar='<form><input name="username"></form>')
        with self.assertRaises(SessionExpired):
            read(portal, ["10"])
        self.assertEqual(portal.opened, [])

    def test_pending_intimacao_reads_and_tells_the_user(self):
        portal = Portal(citacao_intimacao_pendente_listar=queue(OTHER, NUMBER))
        result = read(portal, ["20"])
        self.assertEqual(portal.opened, READ)
        self.assertEqual(result["attachments"][0]["extractionStatus"], "extracted")
        notice = result["ciencia"]
        self.assertEqual(notice["estado"], "dada")
        self.assertEqual(
            notice["intimacoes"],
            [
                {
                    "queue": "pending",
                    "deadlineEvent": "Intimação - 15 dias",
                    "requestedAt": "03/11/2026 10:00:00",
                    "deadlineStart": "",
                    "deadlineEnd": "",
                }
            ],
        )
        self.assertEqual(notice["eventos"][0]["eventId"], "3")
        self.assertNotIn("documentosDaIntimacao", notice)  # the event link is not confirmed
        self.assertEqual(
            notice["aviso"],
            f"Este processo ({NUMBER}) tinha intimação aguardando ciência (Intimação - 15 dias, expedida em "
            "03/11/2026 10:00:00; na linha do tempo: evento 3 de 03/11/2026 10:00:00, referente ao evento 2); "
            "abrir os documentos pode ter registrado a ciência e iniciado o prazo de 15 dias. Informe o advogado.",
        )

    def test_notice_names_the_requested_documents_of_the_event_when_the_link_is_provable(self):
        pending = {"citacao_intimacao_pendente_listar": queue(NUMBER)}
        with mock.patch.object(ciencia, "EVENT_LINK_CONFIRMED", True):
            for ids, tied in ((["10"], []), (["20"], ["20"]), (["10", "20"], ["20"])):
                with self.subTest(ids=ids):
                    result = read(Portal(**pending), ids)
                    self.assertEqual(result["ciencia"]["documentosDaIntimacao"], tied)
                    self.assertEqual(len(result["attachments"]), len(ids))
            result = read(Portal(**pending, detail=detail(events_url=None)), ["20"])
            self.assertNotIn("documentosDaIntimacao", result["ciencia"])  # timeline not fully loaded

    def test_unreadable_pending_state_reads_and_says_it_was_not_verified(self):
        cases = {
            "queue answers an error": ({"citacao_intimacao_pendente_listar": Response("erro", status=500)}, PANEL),
            "queue has more rows than were read": (
                {"citacao_intimacao_pendente_listar": queue(OTHER, total=40)},
                PANEL,
            ),
            "queue page without a total": (
                {"citacao_intimacao_pendente_listar": queue(OTHER).replace("hdnInfraNroItens", "x")},
                PANEL,
            ),
            "panel does not show the pending queue": ({}, SEARCH),
            "pending queue link leaves the allowlist": (
                {},
                SEARCH + '<a href="https://evil.invalid/controlador.php?acao=citacao_intimacao_pendente_listar">x</a>',
            ),
        }
        for reason, (pages, panel) in cases.items():
            with self.subTest(reason=reason):
                portal = Portal(**pages)
                result = read(portal, ["10"], panel=panel)
                self.assertEqual(portal.opened, READ)
                notice = result["ciencia"]
                self.assertEqual(notice["estado"], "desconhecida")
                self.assertTrue(notice["motivo"])
                self.assertIn("Não foi possível verificar", notice["aviso"])
                self.assertIn("Informe o advogado", notice["aviso"])

    def test_every_pending_queue_the_panel_shows_is_checked(self):
        panel = PANEL + '<a href="controlador.php?acao=citacao_intimacao_pendente_listar_urgente&amp;hash=u">U</a>'
        portal = Portal(
            citacao_intimacao_pendente_listar=queue(), citacao_intimacao_pendente_listar_urgente=queue(NUMBER)
        )
        result = read(portal, ["10"], panel=panel)
        self.assertEqual(result["ciencia"]["intimacoes"][0]["queue"], "pending_urgent")
        # A kind the panel shows but that cannot be read leaves the state unknown.
        portal = Portal(
            citacao_intimacao_pendente_listar=queue(),
            citacao_intimacao_pendente_listar_urgente=Response("erro", status=500),
        )
        self.assertEqual(read(portal, ["10"], panel=panel)["ciencia"]["estado"], "desconhecida")

    def test_queue_links_of_a_state_panel_are_read_once(self):
        """TJSP-style panels publish the queue links through one ajax state payload instead of static links."""
        panel = SEARCH + (
            '<a data-urlassinadacarregamento="controlador_ajax.php?acao_ajax=retornar_citacao_intimacao_estado'
            '&amp;hash=st"></a>'
        )
        links = {
            "intimacaoPendente": "controlador.php?acao=citacao_intimacao_pendente_listar&hash=b",
            "citacaoArt334": "controlador.php?acao=citacao_art334_pendente_listar&hash=c",
            "intimacaoPendenteUrgente": "controlador.php?acao=sair&hash=x",  # not the queue it claims: ignored
        }
        state = json.dumps({"usuarios": [{"links": links}]})
        portal = Portal(
            retornar_citacao_intimacao_estado=state,
            citacao_intimacao_pendente_listar=queue(),
            citacao_art334_pendente_listar=queue(NUMBER),
        )
        result = read(portal, ["10"], panel=panel)
        self.assertEqual(result["ciencia"]["intimacoes"][0]["queue"], "art334")
        self.assertEqual(portal.actions.count("retornar_citacao_intimacao_estado"), 1)
        self.assertNotIn("sair", portal.actions)
        portal = Portal(retornar_citacao_intimacao_estado=Response("erro", status=500))
        self.assertEqual(
            read(portal, ["10"], panel=panel)["ciencia"]["motivo"],
            "the panel did not expose the pending queue",
        )


# The process page's "Informações Adicionais" legend and action buttons (TJMG and JFRS, 27/11/2026).
EXTRAS = (
    '<legend id="legInfAdicional" onclick="carregarInformacoesAdicionais(\'controlador.php?acao=processo_montar_'
    "informacoes_adicionais&num_processo=1&do_log=0&hash=i', {\n    'id_pessoa_entidade': '1,2',\n    'pagina': '',\n"
    '    \'ia_aberta\': false\n});">Informações Adicionais</legend><div id="fldInformacoesAdicionais_content"></div>'
    '<a class="infraButton" href="controlador.php?acao=audiencia_listar&amp;num_processo=1&amp;hash=a">Audiência</a>'
    '<a class="infraButton" href="controlador.php?acao=exame_listar&amp;num_processo=1&amp;hash=x">Perícia</a>'
)
INFORMATION = (
    '<div class="row"><div class="col"><div class="row"><span class="col">Justiça Gratuita:</span>'
    '<span class="col font-weight-bold"> Deferida</span></div></div><div class="col"><div class="row">'
    '<span class="col">Valor da Causa:</span><span class="col"> R$ 1.000,00 </span></div></div>'
    '<div class="col"><div class="row"><span class="col">Chave Processo:</span><span class="col"></span></div></div></div>'
)
HEARINGS = (
    '<table class="infraTable"><caption>Lista de Audiências (1 registro):</caption><tr><th>Sala</th>'
    "<th>Data/Hora Início</th><th>Data/Hora Fim</th><th>Descrição da Audiência</th><th>Magistrado</th>"
    '<th>Realizador</th><th>Situação</th></tr><tr class="infraTrClara"><td>Sala 1</td><td>12/05/2027 15:30</td>'
    '<td>12/05/2027 16:30</td><td><td>JUIZ DE TESTE<td><input type="hidden" value="" /></td><td>DESIGNADA</td></tr>'
    "</table>"
)
EXAMS = (
    '<table class="infraTable" id="tblExamesProcesso"><tr><th>Periciado</th><th>Data-Hora designada</th><th>Sala</th>'
    '<th>Perito</th><th>Especialidade</th></tr><tr class="infraTrClara"><td>FULANO</td>'
    "<td>08/01/2027  08:40 -  09:00</td><td>Sala de Perícias 01</td><td>PERITO TESTE</td><td>Médico</td></tr></table>"
)


class ProcessExtrasTest(unittest.TestCase):
    def test_additional_information_hearings_and_exams_come_with_the_process(self):
        portal = Portal(
            detail=detail() + EXTRAS,
            citacao_intimacao_pendente_listar=queue(OTHER),
            processo_montar_informacoes_adicionais=INFORMATION,
            audiencia_listar=HEARINGS,
            exame_listar=EXAMS,
        )
        result = read(portal, None)
        self.assertTrue(result["success"])
        self.assertEqual(
            result["metadata"]["additionalInformation"],
            {"Justiça Gratuita": "Deferida", "Valor da Causa": "R$ 1.000,00"},
        )
        self.assertEqual(
            result["audiencias"],
            [
                {
                    "location": "Sala 1",
                    "start": "12/05/2027 15:30",
                    "end": "12/05/2027 16:30",
                    "description": "",
                    "judge": "JUIZ DE TESTE",
                    "conductedBy": "",
                    "status": "DESIGNADA",
                }
            ],
        )
        self.assertEqual(result["pericias"][0]["scheduledAt"], "08/01/2027 08:40 - 09:00")
        self.assertEqual(result["pericias"][0]["specialty"], "Médico")
        self.assertEqual(portal.opened, [])
        self.assertEqual(result["diagnostics"], [])

    def test_optional_extras_skip_three_requests_and_keep_the_pending_check(self):
        portal = Portal(detail=detail() + EXTRAS, citacao_intimacao_pendente_listar=queue(OTHER))
        result = read(portal, None, include_extras=False)
        self.assertEqual(result["diagnostics"], ["extras_not_requested"])
        self.assertIn("citacao_intimacao_pendente_listar", portal.actions)
        self.assertTrue(
            {"processo_montar_informacoes_adicionais", "audiencia_listar", "exame_listar"}.isdisjoint(portal.actions)
        )

    def test_a_process_without_the_buttons_asks_nothing_more(self):
        portal = Portal(citacao_intimacao_pendente_listar=queue(OTHER))
        result = read(portal, None)
        self.assertEqual((result["audiencias"], result["pericias"]), (None, None))
        self.assertEqual(result["metadata"]["additionalInformation"], {})
        self.assertNotIn("audiencia_listar", portal.actions)

    def test_a_failing_list_is_a_diagnostic_and_a_login_page_expires_the_session(self):
        portal = Portal(
            detail=detail() + EXTRAS,
            citacao_intimacao_pendente_listar=queue(OTHER),
            processo_montar_informacoes_adicionais=Response("erro", status=500),
            audiencia_listar=HEARINGS,
            exame_listar=EXAMS,
        )
        result = read(portal, None)
        self.assertEqual(result["diagnostics"], ["additional_information_failed"])
        self.assertEqual(len(result["audiencias"]), 1)
        expired = Portal(
            detail=detail() + EXTRAS,
            processo_montar_informacoes_adicionais='<input name="username">',
        )
        with self.assertRaises(SessionExpired):
            read(expired, ["20"])
        self.assertEqual(expired.opened, [])


class TimelineMarkerTest(unittest.TestCase):
    def test_awaiting_events_read_status_reference_and_days(self):
        events = [
            {
                "id": "5",
                "dateTime": "05/11",
                "description": "Intimação Refer. aos Eventos: 3 e 4 Prazo: 5 dias Status: AGUARDANDO ABERTURA",
            },
            {"id": "4", "description": "Intimação Refer. ao Evento: 2 Prazo: 15 dias Status:ABERTO"},
            {"id": "3", "description": "Despacho"},
        ]
        self.assertEqual(
            ciencia.awaiting_events(events),
            [{"eventId": "5", "dateTime": "05/11", "label": "", "refersTo": ["3", "4"], "deadlineDays": 5}],
        )
        self.assertEqual(ciencia.awaiting_events(None), [])

    def test_reference_reads_the_event_with_or_without_colon(self):
        for reference in ("Refer. ao Evento 6 (AUTOR - Parte de teste)", "Refer. ao Evento: 6", "Refer. ao Evento:6"):
            with self.subTest(reference=reference):
                events = [
                    {
                        "id": "7",
                        "description": f"Expedida/certificada a intimação eletrônica {reference} Status:AGUARD. ABERTURA",
                    }
                ]
                self.assertEqual(ciencia.awaiting_events(events)[0]["refersTo"], ["6"])

    def test_deadlines_read_the_live_event_format_with_its_djen_dates(self):
        # TJMG and JFRS timelines, 27/11/2026 (names replaced): an open deadline, one closed by its decurso, a perito's
        # deadline without days ("Status do Prazo"), and the DJEN events that refer to them.
        events = [
            {"id": "43", "description": "Publicado no DJEN - no dia 12/11/2026 - Refer. ao Evento: 41"},
            {"id": "42", "description": "Disponibilizado no DJEN - no dia 11/11/2026 - Refer. ao Evento: 41"},
            {
                "id": "41",
                "classes": ["infraTrClara", "infraEventoPrazoAberto"],
                "description": "Expedida/certificada a intimação eletrônica Refer. ao Evento 40 ( AUTOR - FULANO DE TAL) "
                "Prazo: 10 dias Status:ABERTO Data inicial da contagem do prazo: 13/11/2026 00:00:00 "
                "Data final: 27/11/2026 23:59:59",
            },
            {"id": "37", "description": "Decorrido prazo - Refer. aos Eventos: 33 e 34"},
            {"id": "35", "description": "Disponibilizado no DJEN - no dia 03/09/2026 - Refer. aos Eventos: 33, 34"},
            {
                "id": "34",
                "description": "Expedida/certificada a intimação eletrônica - URGENTE Refer. ao Evento 14 e ao Evento 15 "
                "( RÉU - EMPRESA X LTDA) Prazo: 15 dias Status:FECHADO ( 37 - Decorrido prazo ) Data inicial da "
                "contagem do prazo: 08/09/2026 00:00:00 Data final: 28/09/2026 23:59:59",
            },
            {
                "id": "18",
                "description": "Expedida/certificada a intimação eletrônica - Perito Refer. ( PERITO - BELTRANO) Status "
                "do Prazo: ABERTO Data inicial da contagem do prazo: 06/11/2026 00:00:00 Data final: 22/01/2027 23:59:59",
            },
            {"id": "2", "description": "Despacho"},
        ]
        found = ciencia.deadlines(events)
        self.assertEqual([item["eventId"] for item in found], ["18", "34", "41"])
        perito, closed, running = found
        self.assertEqual(
            {key: running[key] for key in ("refersTo", "party", "days", "status", "closedBy", "start", "end")},
            {
                "refersTo": ["40"],
                "party": "AUTOR",
                "days": 10,
                "status": "aberto",
                "closedBy": None,
                "start": "2026-11-13",
                "end": "2026-11-27",
            },
        )
        self.assertEqual((running["djenAvailable"], running["djenPublished"]), ("2026-11-11", "2026-11-12"))
        self.assertEqual(
            (
                closed["refersTo"],
                closed["status"],
                closed["closedBy"],
                closed["djenAvailable"],
                closed["djenPublished"],
            ),
            (["14", "15"], "fechado", "37 - Decorrido prazo", "2026-09-03", None),
        )
        self.assertEqual(
            (perito["party"], perito["days"], perito["status"], perito["end"]), ("PERITO", None, "aberto", "2027-01-22")
        )
        self.assertEqual(ciencia.awaiting_events(events), [])  # every deadline was opened already

    def test_a_deadline_neither_open_nor_closed_still_awaits_opening(self):
        events = [
            {
                "id": "9",
                "description": "Expedida/certificada a intimação eletrônica Refer. ao Evento 8 ( AUTOR - FULANO) Prazo: "
                "15 dias Status:AGUARDANDO",
            }
        ]
        self.assertEqual(ciencia.deadlines(events)[0]["status"], "aguardando")
        self.assertEqual([marker["eventId"] for marker in ciencia.awaiting_events(events)], ["9"])
        self.assertEqual(ciencia.awaiting_events(events)[0]["refersTo"], ["8"])

    def test_tied_documents_need_the_confirmed_link(self):
        events = [
            {"id": "5", "description": "Refer. ao Evento: 3 Status:AGUARD. ABERTURA", "documents": [{"id": "50"}]},
            {"id": "3", "description": "Despacho", "documents": [{"id": "30"}, {"id": "31"}]},
        ]
        markers = ciencia.awaiting_events(events)
        self.assertIsNone(ciencia.tied_documents(events, markers))
        with mock.patch.object(ciencia, "EVENT_LINK_CONFIRMED", True):
            self.assertEqual(ciencia.tied_documents(events, markers), {"50", "30", "31"})
            self.assertIsNone(ciencia.tied_documents(events, []))


class CliTest(unittest.TestCase):
    def test_cli_reads_documents_and_offers_every_queue(self):
        seen = {}

        def fetch(*args, **kwargs):
            seen.update(kwargs, args=args)
            return {"success": True}

        argv = ["eproc", "process", "--portal", "trf4-1g-sc", "--process-number", NUMBER, "--document-id", "9"]
        with (
            mock.patch.object(process, "fetch_process", side_effect=fetch),
            mock.patch.object(client, "load_env_file"),
            mock.patch.object(client, "enable_request_logging"),
            mock.patch("builtins.print"),
        ):
            with mock.patch("sys.argv", argv):
                client.main()
            self.assertEqual(seen["args"], (NUMBER, "page", ["9"]))
            self.assertNotIn("acknowledge_ciencia", seen)
            with (
                mock.patch.object(notices, "list_notices", return_value={"success": True}) as listed,
                mock.patch("sys.argv", ["eproc", "queue", "--portal", "trf4-1g-sc", "--queue", "hearing_notice"]),
            ):
                client.main()
            listed.assert_called_once_with("hearing_notice", portal="trf4-1g-sc")


if __name__ == "__main__":
    unittest.main()


def test_followup_revalidates_the_process_and_pending_queues_but_skips_unchanged_history():
    portal = Portal(
        detail=detail() + EXTRAS,
        events=f"±{timeline()}±±{EVENTS_URL}±5",
        citacao_intimacao_pendente_listar=queue(OTHER),
        processo_montar_informacoes_adicionais=INFORMATION,
        audiencia_listar=HEARINGS,
        exame_listar=EXAMS,
    )
    first = read(portal, None)
    assert first["pagination"]["loadedPages"] == 5
    portal.actions.clear()
    portal.pages["citacao_intimacao_pendente_listar"] = queue(NUMBER)
    second = read(portal, ["20"])
    assert second["ciencia"]["estado"] == "dada"
    assert second["timeline"] == first["timeline"]
    assert second["audiencias"] == first["audiencias"]
    assert portal.actions == [
        "processo_selecionar",
        "montar_tabela_eventos_filtrados",
        "citacao_intimacao_pendente_listar",
        *READ,
    ]
    read(portal, None)
    assert portal.actions.count("processo_pesquisa_rapida") == 1


def test_history_refreshes_on_change_or_expiry_and_is_private_to_the_session():
    def fresh():
        return Portal(events=f"±{timeline()}±±{EVENTS_URL}±3", citacao_intimacao_pendente_listar=queue(OTHER))

    portal = fresh()
    with mock.patch.object(process.time, "monotonic", return_value=100) as clock:
        read(portal, None)
        portal.pages["events"] += " "
        read(portal, None)
        assert portal.actions.count("montar_tabela_eventos_filtrados") == 6
        assert portal.actions.count("processo_pesquisa_rapida") == 1
        other = fresh()
        read(other, None)
        assert other.actions.count("processo_pesquisa_rapida") == 1
        clock.return_value += process.REUSE_SECONDS + 1
        read(portal, None)
        assert portal.actions.count("processo_pesquisa_rapida") == 2
        assert portal.actions.count("montar_tabela_eventos_filtrados") == 9


def test_interleaved_process_reads_skip_search_and_history_until_the_original_expiry():
    class TwoProcesses(Portal):
        def route(self, method, url, data):
            result = super().route(method, url, data)
            if self.actions[-1] == "processo_pesquisa_rapida":
                number = data["txtNumProcessoPesquisaRapida"]
                result.headers["Location"] += f"&process={number}"
            elif self.actions[-1] == "processo_selecionar" and f"process={OTHER}" in url:
                return result.replace(NUMBER, OTHER)
            return result

    queue_action = "citacao_intimacao_pendente_listar"
    portal = TwoProcesses(
        detail=detail() + EXTRAS,
        events=f"±{timeline()}±±{EVENTS_URL}±3",
        processo_montar_informacoes_adicionais=INFORMATION,
        audiencia_listar=HEARINGS,
        exame_listar=EXAMS,
        **{queue_action: queue(OTHER)},
    )

    def read_other():
        return process.fetch_process(OTHER, session=portal, panel_html=PANEL, panel_url=PANEL_URL, portal="jfsc")

    with mock.patch.object(process.time, "monotonic", return_value=100) as clock:
        first = read(portal, None)
        clock.return_value = 110
        other = read_other()
        assert first["ciencia"]["estado"] == "nenhuma"
        assert other["ciencia"]["estado"] == "pendente"
        portal.actions.clear()
        clock.return_value = 120
        assert read(portal, None) == first
        assert portal.actions == ["processo_selecionar", "montar_tabela_eventos_filtrados"]
        portal.actions.clear()
        clock.return_value = 100 + process.REUSE_SECONDS
        assert read(portal, None) == first
        assert portal.actions.count("processo_pesquisa_rapida") == 1
        assert portal.actions.count("montar_tabela_eventos_filtrados") == 3
        assert portal.actions.count("audiencia_listar") == 1
        portal.pages[queue_action] = queue(NUMBER)
        assert read(portal, ["20"])["ciencia"]["estado"] == "dada"
        portal.actions.clear()
        assert read_other()["ciencia"]["estado"] == "nenhuma"
        assert portal.actions.count("processo_pesquisa_rapida") == 1
        assert portal.actions.count(queue_action) == 1


def test_an_older_document_is_resolved_from_a_fresh_page_before_opening():
    class Older(Portal):
        def route(self, method, url, data):
            result = super().route(method, url, data)
            if "montar_tabela_eventos_filtrados" in url and data.get("pagina") == "1":
                row = event(4, "Documento", documents=document(40, 4))
                return f'<table id="tblEventos">{row}</table>'
            return result

    portal = Older(events=f"±{timeline()}±±{EVENTS_URL}±2", citacao_intimacao_pendente_listar=queue(OTHER))
    first = read(portal, None)
    assert first["metadata"]["eventCount"] == 4
    second = read(portal, None)
    assert first["timeline"] == second["timeline"]
    assert portal.actions.count("montar_tabela_eventos_filtrados") == 3
    read(portal, ["40"])
    assert portal.actions.count("montar_tabela_eventos_filtrados") == 5
    assert portal.opened == READ


def test_an_expired_link_is_resolved_once_and_a_denial_is_never_retried():
    for status in (410, 403):
        portal = Portal(citacao_intimacao_pendente_listar=queue(OTHER))
        read(portal, None)
        portal.pages["detail"] = Response(status=status)
        portal.actions.clear()
        result = read(portal, ["20"])
        assert not result["success"]
        assert portal.actions.count("processo_pesquisa_rapida") == int(status == 410)
        assert not portal.opened


def test_one_page_request_reports_partial_coverage_and_never_truncates_a_later_full_read():
    portal = Portal(events=f"±{timeline()}±±{EVENTS_URL}±5", citacao_intimacao_pendente_listar=queue(OTHER))
    full = read(portal, None)
    assert full["pagination"]["complete"]
    portal.actions.clear()
    brief = read(portal, None, max_event_pages=1, include_extras=False, inventory="timeline")
    assert portal.actions.count("montar_tabela_eventos_filtrados") == 1
    assert not brief["pagination"]["complete"]
    assert "event_pagination_limit" in brief["diagnostics"]
    assert read(portal, None)["pagination"]["loadedPages"] == 5
    assert portal.actions.count("montar_tabela_eventos_filtrados") == 6
