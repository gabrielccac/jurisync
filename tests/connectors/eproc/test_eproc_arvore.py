"""Árvore de documentos: the whole-case inventory of eproc_get_process, over fictitious pages faked by URL."""

import json
import unittest
from unittest import mock

from jurisync.connectors.eproc import arvore, client, notices, process
from jurisync.core.session_pool import SessionExpired
from tests.connectors.eproc.fakes import Response
from tests.connectors.eproc.test_eproc_ciencia import (
    BASE,
    EXAMS,
    EXTRAS,
    HEARINGS,
    INFORMATION,
    NUMBER,
    OTHER,
    PANEL,
    PANEL_URL,
    READ,
    Portal,
    detail,
    document,
    event,
    queue,
)

DIGITS = NUMBER.replace("-", "").replace(".", "")
TREE_BUTTON = (
    f'<a class="infraButton" href="controlador.php?acao=arvore_documento_listar&amp;txtNumProcesso={DIGITS}'
    '&amp;hash=t" target="_blank" title="Tecla de atalho: Alt+Y">Árvore</a>'
)


def tree_link(doc, event, label, tooltip=""):
    href = f"controlador.php?acao=acessar_documento&amp;doc={doc}&amp;evento={event}&amp;key=k&amp;hash=h{doc}"
    return f'<a class="infraLinkDocumento" href="{href}" title="{tooltip}">{label}</a>'


TREE = (
    "<ul>"
    "<li>Evento 1 - 01/10/2026 09:00:00 - DISTRIBUIÇÃO<ul>"
    f"<li>{tree_link(70, 1, 'INIC1', 'PETIÇÃO INICIAL')}</li>"
    f"<li>{tree_link(71, 1, 'PROC1', 'PROCURAÇÃO')}</li>"
    "</ul></li>"
    "<li>Evento 2 - 02/11/2026 10:00:00 - DESPACHO<ul>"
    f"<li>{tree_link(20, 2, 'DESPADEC1')}</li>"
    "</ul></li>"
    "</ul>"
)


TREE_SCRIPT = (
    "<script>function inicializarArvore() { var link = 'controlador_ajax.php?acao_ajax=carregar_eventos_arvore_documentos"
    f'&num_processo={DIGITS}&hash=a\'; }}</script><div id="divArvore"></div>'
)


def tree_node(doc, label, *, mime="pdf"):
    link = f"controlador.php?acao=acessar_documento&doc={doc}&key=k&mesmoGrau=S&&hash=h{doc}"
    return {
        "id": f"{doc}-9",
        "text": f'<a id="eventoDocumento_{doc}" href="javascript:void(0)" '
        f"onclick=\"beginVisualizacaoIndividual('{link}', '{doc}')\" aria-label=\"{label}\"></a>"
        f'<span class="unvisited">{label}</span><div>Copiar link para documento:</div>',
        "icon": mime,
        "children": False,
        "li_attr": {"seqSistema": "1", "seqDoc": 2, "bytes": "100", "mime": mime},
    }


def tree_event(number, identifier, heading, *documents):
    return {
        "id": identifier,
        "text": f'<a href="javascript:void(0);" id="evento_{identifier}"><u>({number}) - {heading}</u></a>',
        "icon": "pasta" if documents else False,
        "children": list(documents) or False,
        "li_attr": {"evento": "true"},
    }


TREE_DATA = json.dumps(
    {
        "exibirMemosObservacoes": "False",
        "arvore": {
            "id": "raiz",
            "text": "Processo",
            "children": [
                {
                    "id": "capa",
                    "text": "<a onclick=\"x('controlador.php?acao=arvore_documento_view&hash=c')\">Capa</a>",
                },
                tree_event(
                    1,
                    "9001",
                    "Distribuído Por Sorteio - 01/10/2026 09:00",
                    tree_node(70, "Petição Inicial 1"),
                    tree_node(71, "Procuração 2", mime="html"),
                ),
                tree_event(2, "9002", "Remetidos Os Autos - 01/10/2026 09:01"),
                tree_event(3, "9003", "Despacho - 02/11/2026 10:00", tree_node(20, "Despacho 1")),
            ],
        },
        "relevantes": [],
        "infoDocs": {},
        "ordemDocs": {},
    }
)


def portal(*, timeline_complete=False, tree=TREE, **pages):
    page = detail(
        events_url=None
        if not timeline_complete
        else "controlador_ajax.php?acao_ajax=montar_tabela_eventos_filtrados&hash=e"
    )
    pages = {"citacao_intimacao_pendente_listar": queue(OTHER), **pages}
    return Portal(detail=page + TREE_BUTTON, arvore_documento_listar=tree, **pages)


def read(fake, document_ids=None, **kwargs):
    return process.fetch_process(
        NUMBER, "page", document_ids, session=fake, panel_html=PANEL, panel_url=PANEL_URL, portal="jfsc", **kwargs
    )


class ParseTreeTest(unittest.TestCase):
    def test_anchors_give_id_event_title_and_date(self):
        extra = (
            f"<li>{tree_link(70, 1, 'REPETIDO')}</li>"
            '<li><a href="https://outro.example/eprocV2/controlador.php?acao=acessar_documento&amp;doc=99">X</a></li>'
            '<li><a href="controlador.php?acao=download_documentos_evento&amp;doc=98&amp;evento=1">Baixar</a></li>'
            f"<li>{tree_link(72, 9, 'CERT1', 'CERTIDÃO de 05/11/2026')}</li>"
        )
        documents = arvore.parse_tree(TREE.replace("</ul></li><li>Evento 2", extra + "</ul></li><li>Evento 2"), BASE)
        self.assertEqual([document["id"] for document in documents], ["70", "71", "72", "20"])
        first = documents[0]
        self.assertEqual(
            {key: first[key] for key in ("id", "eventId", "title", "description", "date")},
            {
                "id": "70",
                "eventId": "1",
                "title": "INIC1",
                "description": "PETIÇÃO INICIAL",
                "date": "01/10/2026 09:00:00",
            },
        )
        self.assertEqual(first["url"], BASE + "controlador.php?acao=acessar_documento&doc=70&evento=1&key=k&hash=h70")
        self.assertEqual(documents[2]["date"], "05/11/2026")  # its own date wins over the event's
        self.assertIsNone(documents[3]["description"])
        self.assertEqual(documents[3]["date"], "02/11/2026 10:00:00")

    def test_infra_arvore_script_nodes_are_read(self):
        page = (
            "<script>\n"
            'Nos[0] = new infraArvoreNo("EVENTO","E4",null,"","","Evento 4 - 01/10/2026 09:00:00","Evento 4");\n'
            'Nos[1] = new infraArvoreNo("DOCUMENTO","40","E4","controlador.php?acao=acessar_documento&doc=40'
            '&evento=4&hash=h","ifrVisualizacao","PETIÇÃO INICIAL","INIC1","imagens/pdf.gif");\n'
            "Nos[2] = new infraArvoreNo('DOCUMENTO','41','E4','controlador.php?acao=processo_agravar&doc=41','_blank',"
            "'Agravo','AGRAVO');\n"
            "</script>"
        )
        self.assertEqual(
            [
                {key: value for key, value in document.items() if key != "url"}
                for document in arvore.parse_tree(page, BASE)
            ],
            [
                {
                    "id": "40",
                    "eventId": "4",
                    "title": "INIC1",
                    "description": "PETIÇÃO INICIAL",
                    "date": "01/10/2026 09:00:00",
                }
            ],
        )

    def test_unknown_page_is_an_empty_list(self):
        self.assertEqual(arvore.parse_tree("<html><p>Sem documentos</p></html>", BASE), [])
        self.assertEqual(arvore.parse_tree("", BASE), [])

    def test_tree_link_must_name_this_process(self):
        self.assertEqual(
            arvore.tree_url(TREE_BUTTON, BASE, NUMBER),
            f"{BASE}controlador.php?acao=arvore_documento_listar&txtNumProcesso={DIGITS}&hash=t",
        )
        self.assertIsNone(arvore.tree_url(TREE_BUTTON, BASE, OTHER))
        self.assertIsNone(arvore.tree_url("<p>sem botão</p>", BASE, NUMBER))


class ParseTreeDataTest(unittest.TestCase):
    def test_jstree_json_gives_id_event_title_date_and_type(self):
        documents = arvore.parse_tree_data(TREE_DATA, BASE)
        self.assertEqual([document["id"] for document in documents], ["70", "71", "20"])
        self.assertEqual(
            {key: value for key, value in documents[1].items() if key != "url"},
            {
                "id": "71",
                "eventId": "1",
                "title": "Procuração 2",
                "description": "Distribuído Por Sorteio",
                "date": "01/10/2026 09:00",
                "type": "html",
            },
        )
        self.assertTrue(documents[2]["url"].startswith(f"{BASE}controlador.php?acao=acessar_documento&doc=20&"))

    def test_the_data_call_is_found_on_the_tree_page(self):
        url = arvore.tree_data_url(TREE_SCRIPT, f"{BASE}controlador.php?acao=arvore_documento_listar&hash=t")
        self.assertEqual(
            url, f"{BASE}controlador_ajax.php?acao_ajax=carregar_eventos_arvore_documentos&num_processo={DIGITS}&hash=a"
        )
        self.assertIsNone(arvore.tree_data_url(TREE, BASE))

    def test_other_hosts_and_unknown_answers_give_nothing(self):
        foreign = TREE_DATA.replace(
            "controlador.php?acao=acessar_documento&doc=70",
            "https://outro.example/x/controlador.php?acao=acessar_documento&doc=70",
        )
        self.assertEqual([document["id"] for document in arvore.parse_tree_data(foreign, BASE)], ["71", "20"])
        for body in ("", "<html>login</html>", "[]", '{"arvore": false}', '{"erro": "x"}'):
            with self.subTest(body=body):
                self.assertEqual(arvore.parse_tree_data(body, BASE), [])


class TreeRouteTest(unittest.TestCase):
    def test_tree_is_a_read_action_and_writes_stay_blocked(self):
        url = f"{BASE}controlador.php?acao=arvore_documento_listar&txtNumProcesso={DIGITS}&hash=t"
        self.assertEqual(client.require_route(url, portal="jfsc"), url)
        self.assertEqual(client.require_route(url, {arvore.TREE_ACTION}, portal="jfsc"), url)
        for action in (
            "selecionar_processos_agendar_arquivo_completo",
            "download_documentos_evento",
            "abrir_em_abas_documentos_evento",
            "intimacao_pauta_confirmar",
            "processo_agravar",
            "processo_movimentar",
            "peticionar",
        ):
            with self.subTest(action=action), self.assertRaises(RuntimeError):
                client.require_route(url.replace(arvore.TREE_ACTION, action), portal="jfsc")
        with self.assertRaises(RuntimeError):  # the tree read can never reach a document
            client.require_route(
                url.replace(arvore.TREE_ACTION, "acessar_documento"), {arvore.TREE_ACTION}, portal="jfsc"
            )

    def test_tree_data_call_is_its_own_ajax_route_on_the_portal_host(self):
        url = f"{BASE}controlador_ajax.php?acao_ajax={arvore.TREE_DATA_ACTION}&num_processo={DIGITS}&hash=a"
        allowed = {arvore.TREE_DATA_ACTION}
        self.assertEqual(client.require_route(url, allowed, ajax=True, portal="jfsc"), url)
        for other in (
            url.replace(arvore.TREE_DATA_ACTION, "montar_tabela_eventos_filtrados"),
            url.replace(arvore.TREE_DATA_ACTION, "acessar_documento"),
            "https://outro.example/eprocV2/" + url.removeprefix(BASE),
            url.replace("controlador_ajax.php", "controlador.php"),
        ):
            with self.subTest(url=other), self.assertRaises(RuntimeError):
                client.require_route(other, allowed, ajax=True, portal="jfsc")


class TreeInventoryTest(unittest.TestCase):
    def test_incomplete_timeline_lists_the_tree_without_opening_anything(self):
        fake = portal()
        result = read(fake)
        self.assertEqual(result["inventorySource"], "tree")
        self.assertIn("arvore_documento_listar", fake.actions)
        self.assertEqual(fake.opened, [])
        self.assertEqual([document["id"] for document in result["documentInventory"]], ["20", "10", "70", "71"])
        self.assertEqual(
            result["documentInventory"][2],
            {
                "id": "70",
                "eventId": "1",
                "title": "INIC1",
                "description": "PETIÇÃO INICIAL",
                "date": "01/10/2026 09:00:00",
            },
        )
        self.assertEqual(result["inventory"], {"returned": 4, "total": 4, "next": None})
        self.assertEqual(result["metadata"]["documentCount"], 4)
        self.assertEqual(result["diagnostics"], ["event_refresh_unavailable"])
        self.assertNotIn("hash", str(result["documentInventory"]))

    def test_a_tree_page_that_loads_its_data_is_listed_from_the_json(self):
        fake = portal(tree=TREE_SCRIPT, carregar_eventos_arvore_documentos=TREE_DATA)
        result = read(fake)
        self.assertEqual(result["inventorySource"], "tree")
        self.assertEqual(fake.actions[-1:], ["citacao_intimacao_pendente_listar"])
        self.assertIn("carregar_eventos_arvore_documentos", fake.actions)
        self.assertEqual(fake.opened, [])
        self.assertEqual([document["id"] for document in result["documentInventory"]], ["20", "10", "70", "71"])
        self.assertEqual(result["documentInventory"][2]["date"], "01/10/2026 09:00")  # ISO at the server
        self.assertNotIn("hash", str(result["documentInventory"]))

    def test_a_tree_data_call_that_fails_leaves_the_timeline_inventory(self):
        for answer, problem in (
            (Response("erro", status=500), "document_tree_failed"),
            ('{"arvore": {"children": []}}', "document_tree_empty"),
        ):
            with self.subTest(problem=problem):
                result = read(portal(tree=TREE_SCRIPT, carregar_eventos_arvore_documentos=answer))
                self.assertEqual(result["inventorySource"], "timeline")
                self.assertEqual(result["diagnostics"], ["event_refresh_unavailable", problem])
        with self.assertRaises(SessionExpired):
            read(portal(tree=TREE_SCRIPT, carregar_eventos_arvore_documentos='<input name="username">'))

    def test_a_tree_data_call_for_another_process_is_not_requested(self):
        fake = portal(tree=TREE_SCRIPT.replace(DIGITS, "0" * len(DIGITS)), carregar_eventos_arvore_documentos=TREE_DATA)
        result = read(fake)
        self.assertNotIn("carregar_eventos_arvore_documentos", fake.actions)
        self.assertEqual(result["inventorySource"], "timeline")
        self.assertEqual(result["diagnostics"], ["event_refresh_unavailable", "document_tree_unavailable"])

    def test_timeline_mode_and_complete_timeline_do_not_request_the_tree(self):
        for fake, kwargs in ((portal(), {"inventory": "timeline"}), (portal(timeline_complete=True), {})):
            with self.subTest(kwargs=kwargs):
                result = read(fake, **kwargs)
                self.assertNotIn("arvore_documento_listar", fake.actions)
                self.assertEqual(result["inventorySource"], "timeline")
                self.assertEqual([document["id"] for document in result["documentInventory"]], ["20", "10"])

    def test_tree_mode_lists_it_even_with_a_complete_timeline(self):
        fake = portal(timeline_complete=True)
        result = read(fake, inventory="tree")
        self.assertEqual(result["inventorySource"], "tree")
        self.assertEqual(result["inventory"]["total"], 4)

    def test_a_document_only_in_the_tree_is_read_through_the_existing_flow(self):
        fake = portal(timeline_complete=True)
        result = read(fake, ["70"])
        self.assertEqual(result["inventorySource"], "tree")
        self.assertEqual(fake.opened, READ)
        self.assertEqual(result["attachments"][0]["id"], "70")
        self.assertEqual(result["attachments"][0]["extractionStatus"], "extracted")
        self.assertEqual(result["ciencia"]["estado"], "nenhuma")
        # The tree was listed before anything was opened.
        self.assertLess(fake.actions.index("arvore_documento_listar"), fake.actions.index("acessar_documento"))

    def test_tree_documents_are_reported_in_the_ciencia_block(self):
        pending = portal(citacao_intimacao_pendente_listar=queue(OTHER, NUMBER))
        result = read(pending, ["70"])
        self.assertIn("arvore_documento_listar", pending.actions)
        self.assertEqual(pending.opened, READ)
        self.assertEqual(result["ciencia"]["estado"], "dada")
        unchecked = portal(citacao_intimacao_pendente_listar=Response("erro", status=500))
        result = read(unchecked, ["71"])
        self.assertEqual(unchecked.opened, READ)
        self.assertEqual(result["ciencia"]["estado"], "desconhecida")

    def test_the_tree_comes_with_the_process_hearings_exams_and_deadlines(self):
        fake = portal(processo_montar_informacoes_adicionais=INFORMATION, audiencia_listar=HEARINGS, exame_listar=EXAMS)
        fake.pages["detail"] += EXTRAS
        result = read(fake)
        self.assertEqual(result["inventorySource"], "tree")
        self.assertEqual(result["audiencias"][0]["status"], "DESIGNADA")
        self.assertEqual(result["pericias"][0]["specialty"], "Médico")
        self.assertIn("prazos", result)
        self.assertEqual(result["diagnostics"], ["event_refresh_unavailable"])
        self.assertEqual(fake.opened, [])

    def test_a_tree_document_read_checks_the_queues_again_instead_of_the_memo(self):
        fake = portal()
        with mock.patch.object(notices, "clock", return_value=1000.0):
            read(fake)
            fake.pages["citacao_intimacao_pendente_listar"] = queue(NUMBER)
            self.assertEqual(read(fake, ["70"])["ciencia"]["estado"], "dada")
        self.assertEqual(fake.actions.count("citacao_intimacao_pendente_listar"), 2)

    def test_a_tree_that_cannot_be_listed_leaves_the_timeline_inventory(self):
        for fake, problem in (
            (portal(tree=Response("erro", status=500)), "document_tree_failed"),
            (portal(tree="<p>vazio</p>"), "document_tree_empty"),
            (
                Portal(detail=detail(events_url=None), citacao_intimacao_pendente_listar=queue(OTHER)),
                "document_tree_unavailable",
            ),
        ):
            with self.subTest(problem=problem):
                result = read(fake)
                self.assertEqual(result["inventorySource"], "timeline")
                self.assertEqual(result["diagnostics"], ["event_refresh_unavailable", problem])
                self.assertEqual(fake.opened, [])

    def test_tree_answering_the_login_page_expires_the_session(self):
        with self.assertRaises(SessionExpired):
            read(portal(tree='<input name="username">'))

    def test_a_long_tree_inventory_is_shown_in_pages_and_next_opens_nothing(self):
        tree = "".join(f"<li>{tree_link(1000 + index, 1, f'DOC{index}')}</li>" for index in range(160))
        result = read(portal(tree=tree), ["1000"])
        following = result["inventory"]["next"]
        self.assertEqual(result["inventory"]["returned"], 150)
        self.assertEqual(result["inventory"]["total"], 162)
        self.assertEqual(following, {"inventory": "tree", "inventoryOffset": 150, "documentIds": [], "save": False})
        fake = portal(tree=tree)
        rest = read(
            fake,
            following["documentIds"] or None,
            inventory=following["inventory"],
            inventory_offset=following["inventoryOffset"],
            save=following["save"],
        )
        self.assertEqual(fake.opened, [])
        self.assertEqual(rest["attachments"], [])
        self.assertEqual(rest["inventory"], {"returned": 12, "total": 162, "next": None})
        self.assertEqual(rest["documentInventory"][-1]["id"], "1159")

    def test_a_timeline_inventory_goes_out_whole_as_before(self):
        documents = "".join(document(100 + index, 4) for index in range(160))
        page = detail(events_url="controlador_ajax.php?acao_ajax=montar_tabela_eventos_filtrados&hash=e")
        events = '<table id="tblEventos">' + event(4, "Juntada", documents=documents) + "</table>"
        fake = Portal(detail=page, events=events, citacao_intimacao_pendente_listar=queue(OTHER))
        result = read(fake, inventory_offset=150)
        self.assertEqual(result["inventorySource"], "timeline")
        self.assertEqual(len(result["documentInventory"]), 162)
        self.assertEqual(result["inventory"], {"returned": 162, "total": 162, "next": None})

    def test_bad_inventory_arguments_are_refused_before_any_request(self):
        for kwargs in ({"inventory": "all"}, {"inventory_offset": -1}, {"inventory_offset": True}):
            fake = portal()
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                read(fake, **kwargs)
            self.assertEqual(fake.actions, [])


if __name__ == "__main__":
    unittest.main()


def test_inventory_continuation_reuses_the_tree_but_document_opening_reads_it_again():
    tree = "".join(f"<li>{tree_link(1000 + index, 1, f'DOC{index}')}</li>" for index in range(160))
    fake = portal(timeline_complete=True, tree=tree)
    read(fake, inventory="tree")
    rest = read(fake, inventory="tree", inventory_offset=150)
    assert rest["documentInventory"][-1]["id"] == "1159"
    assert fake.actions.count("arvore_documento_listar") == 1
    read(fake, ["1159"], inventory="tree")
    assert fake.actions.count("arvore_documento_listar") == 2
    assert fake.opened == READ
