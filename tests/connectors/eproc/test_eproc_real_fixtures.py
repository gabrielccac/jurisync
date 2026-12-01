"""Eproc parsers against real pages: captures of 2026-11 (TJSC 1G, TJRJ 1G, TRF4 2G, TRF6 2G) anonymized by tools/anonymize.py.

The fixtures under fixtures/real carry no client names: names, CPFs, process numbers and OABs were replaced by
fictitious values of the same shape (process numbers keep valid CNJ check digits). The tests check structure, counts
and formats, never a specific replaced value, which depends on the anonymizer's salt.
"""

import json
import re
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from jurisync import portals
from jurisync.connectors.eproc import arvore, listas, parsers
from tools.anonymize import cnj_valid

REAL = Path(__file__).parent / "fixtures" / "real"
CNJ = re.compile(r"\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4}")
STAMP = re.compile(r"\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}")
TJSC = portals.eproc("tjsc-1g").base_url
TJRJ = portals.eproc("tjrj-eproc-1g").base_url
TRF6 = portals.eproc("trf6-2g").base_url


def fixture(name):
    return (REAL / name).read_text(encoding="utf-8")


def caption_count(html):
    return int(re.search(r"\((\d+) registros?", html).group(1))


def query(url):
    return parse_qs(urlsplit(url).query)


class RealProcessNumbers(unittest.TestCase):
    def assert_cnj(self, number):
        self.assertRegex(number, CNJ)
        self.assertTrue(cnj_valid(re.sub(r"\D", "", number)), "check digits of the anonymized number")


class TjscPendingNotices(RealProcessNumbers):
    """TJSC 1G, Citações e Intimações Pendentes (citacao_intimacao_pendente_listar)."""

    html = fixture("tjsc-1g_intimacoes_pendentes.html")

    def test_every_row_the_caption_counts_is_read(self):
        page = parsers.parse_process_list_page(self.html, TJSC)
        total = caption_count(self.html)
        self.assertGreater(total, 0)
        self.assertEqual(len(page["items"]), total)
        self.assertEqual(
            page["pagination"],
            {"page": 0, "totalPages": None, "totalItems": total, "itemCount": total, "complete": True},
        )

    def test_rows_carry_number_link_parties_and_request_date(self):
        for item in parsers.parse_process_list(self.html, TJSC):
            self.assert_cnj(item["processNumber"])
            self.assertEqual(item["number"], item["processNumber"])
            self.assertTrue(item["url"].startswith(TJSC))
            self.assertEqual(query(item["url"])["acao"], ["processo_selecionar"])
            self.assertTrue(item["id"])
            self.assertTrue(item["court"])
            self.assertTrue(item["caseClass"] and item["subject"] and item["deadlineEvent"])
            self.assertRegex(item["requestedAt"], STAMP)
            self.assertRegex(item["caseClassCode"], r"^\d+$")
            self.assertRegex(item["competence"], r"^\d+$")
            self.assertEqual([party["role"] for party in item["parties"]], ["Autor", "Réu"])
            self.assertTrue(all(party["name"] for party in item["parties"]))

    def test_pending_deadlines_have_not_started(self):
        # Until the DJEN publishes the notice, "Início Prazo" holds that status and "Final Prazo" is empty.
        for item in parsers.parse_process_list(self.html, TJSC):
            self.assertTrue(item["deadlineStart"])
            self.assertNotRegex(item["deadlineStart"], STAMP)
            self.assertEqual(item["deadlineEnd"], "")


class TjrjDocumentTreePage(unittest.TestCase):
    """TJRJ 1G, Árvore de documentos page (arvore_documento_listar): its documents come from a jsTree JSON call."""

    page = fixture("tjrj-eproc-1g_arvore.html")

    def test_page_lists_no_document_and_points_to_the_json_call(self):
        page_url = TJRJ + "controlador.php?acao=arvore_documento_listar"
        self.assertEqual(arvore.parse_tree(self.page, TJRJ), [])
        url = arvore.tree_data_url(self.page, page_url)
        self.assertTrue(url.startswith(TJRJ))
        self.assertEqual(query(url)["acao_ajax"], ["carregar_eventos_arvore_documentos"])


class Trf6DocumentTreeData(unittest.TestCase):
    """TRF6 2G, the jsTree JSON of the Árvore (carregar_eventos_arvore_documentos)."""

    data = fixture("trf6-2g_arvore_eventos.json")

    def test_every_document_has_id_event_title_date_type_and_link(self):
        documents = arvore.parse_tree_data(self.data, TRF6)
        self.assertGreater(len(documents), 0)
        self.assertEqual(len({document["id"] for document in documents}), len(documents))
        for document in documents:
            self.assertRegex(document["id"], r"^\d+$")
            self.assertRegex(document["eventId"], r"^\d+$")
            self.assertTrue(document["title"] and document["description"] and document["type"])
            self.assertRegex(document["date"], r"^\d{2}/\d{2}/\d{4} \d{2}:\d{2}(:\d{2})?$")
            self.assertTrue(document["url"].startswith(TRF6))
            self.assertEqual(query(document["url"])["acao"], ["acessar_documento"])
            self.assertEqual(query(document["url"])["doc"], [document["id"]])

    def test_documents_hang_from_the_events_of_the_tree(self):
        events = set()

        def walk(nodes):
            for node in nodes or []:
                if (node.get("li_attr") or {}).get("evento"):
                    events.add(re.match(r"\D*\((\d+)\)", re.sub(r"<[^>]+>", "", node["text"])).group(1))
                walk(node.get("children"))

        walk(json.loads(self.data)["arvore"]["children"])
        found = {document["eventId"] for document in arvore.parse_tree_data(self.data, TRF6)}
        self.assertTrue(found)
        self.assertLessEqual(found, events)


class Trf4PanelCounters(unittest.TestCase):
    """TRF4 2G, one reply of the panel's counters call (listar_painel_advogado)."""

    counters = fixture("trf4-2g_painel_contadores.xml")

    def test_counters_reply_is_every_count_of_its_fieldset(self):
        values = parsers.parse_panel_counters(self.counters)
        self.assertEqual(re.search(r"<(fld\w+)>", self.counters).group(1), "fldCitacaoIntimacaoAdvogado")
        self.assertEqual(len(values), len(re.findall(r"</\w+>", self.counters)) - 1)
        self.assertTrue(all(isinstance(value, int) and value >= 0 for value in values.values()))
        self.assertIn("processoPrazoAberto", values)
        self.assertIn("citacaoIntimacao", values)


class Trf4Messages(unittest.TestCase):
    """TRF4 2G, Caixa de Mensagens, unread (caixa_mensagem_listar)."""

    html = fixture("trf4-2g_mensagens.html")

    def test_every_message_the_caption_counts_is_read(self):
        found = listas.parse_messages(self.html)
        total = caption_count(self.html)
        self.assertGreater(total, 0)
        self.assertEqual((found["filter"], found["page"], found["total"]), ("naoLidas", 0, total))
        self.assertEqual(len(found["items"]), total)

    def test_messages_carry_iso_date_title_and_text(self):
        items = listas.parse_messages(self.html)["items"]
        self.assertGreater(sum(item["sentAt"] is not None for item in items), len(items) // 2)
        for item in items:
            self.assertTrue(item["title"] and item["text"])
            if item["sentAt"] is None:
                # The portal leaves Data/Hora empty on some system messages: no date, and no text kept beside it.
                self.assertNotIn("sentAtText", item)
                continue
            self.assertRegex(item["sentAt"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")
            self.assertRegex(item["sentAtText"], STAMP)
            self.assertNotRegex(item["text"], r"\d{3}\.\d{3}\.\d{3}-\d{2}")


if __name__ == "__main__":
    unittest.main()
