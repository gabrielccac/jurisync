"""The ciência lock of the tools that open a Projudi process (projudi_get_process, projudi_list_documents): the lawyer's
pending lists are checked before the process is searched, as for the documents, and [projudi] ciencia_on_read in
settings.toml opens it by default. Data is fictitious."""

import asyncio
import unittest
from unittest import mock

from mcp.client.client import Client

from jurisync.connectors.projudi import base, server, tjpr
from jurisync.core.session_pool import SessionPool

NUMBER = "0000001-23.2026.8.04.0001"


def adapter(pending=None, unchecked=None):
    fake = mock.Mock(flavor="legacy-local")
    fake.normalize_number.side_effect = lambda value, portal: value
    fake.pending_ciencia.return_value = {"items": pending or [], "unchecked": unchecked}
    fake.open_process.return_value = {
        "number": NUMBER,
        "instance": "1",
        "fields": {},
        "parties": [{"role": "Promovente", "name": "Autora Ficticia", "lawyers": ""}],
        "movements": [
            {"sequence": "1", "movementId": "1", "description": "Juntada", "date": "02/01/2026", "files": []}
        ],
    }
    fake.process_details.side_effect = lambda session, portal, process, intimations=True: process
    fake.movement_files.return_value = []
    fake.fetch_index.return_value = [
        {"title": "1", "complement": "", "files": [{"id": "1001", "name": "a.pdf", "hash": "ab" * 10}]}
    ]
    fake.align_index.return_value = None
    return fake


class ServerCase(unittest.TestCase):
    def setUp(self):
        pool = SessionPool(login=lambda portal: object(), refresh=lambda portal, s: s, close=lambda s: None)
        for patcher in (
            mock.patch.object(server, "sessions", pool),
            mock.patch.object(server, "ciencia_on_read", return_value="ask"),
        ):
            self.setting = patcher.start()
            self.addCleanup(patcher.stop)

    def call(self, name, fake, **arguments):
        async def run():
            async with Client(server.create_server()) as client:
                return await client.call_tool(name, {"portal": "tjam-1g", "process_number": NUMBER, **arguments})

        with mock.patch.dict(server.ADAPTERS, {"legacy-local": fake}):
            return asyncio.run(run()).structured_content


class ProcessLockTest(ServerCase):
    def test_a_pending_process_is_refused_before_it_is_searched(self):
        for tool in ("projudi_get_process", "projudi_list_documents"):
            with self.subTest(tool=tool):
                fake = adapter([{"kind": "intimação aguardando leitura", "process": NUMBER}])
                result = (
                    self.call(tool, fake, include_documents=False)
                    if tool == "projudi_get_process"
                    else self.call(tool, fake)
                )
                self.assertEqual((result["success"], result["error"]), (False, "ciencia_pending"))
                self.assertEqual(result["ciencia"]["estado"], "pendente")
                fake.open_process.assert_not_called()

    def test_unreadable_lists_refuse_too(self):
        fake = adapter(unchecked="the desk's pending intimations could not be read")
        result = self.call("projudi_get_process", fake, include_documents=False)
        self.assertEqual((result["success"], result["error"]), (False, "ciencia_unchecked"))
        fake.open_process.assert_not_called()

    def test_acknowledged_it_opens_and_says_the_ciencia_may_be_given(self):
        fake = adapter([{"kind": "intimação aguardando leitura", "process": NUMBER}])
        result = self.call("projudi_get_process", fake, include_documents=False, acknowledgeCiencia=True)
        self.assertTrue(result["success"])
        self.assertEqual((result["processNumber"], result["ciencia"]["estado"]), (NUMBER, "dada"))
        self.assertIn("aviso", result["ciencia"])
        self.assertEqual(result["movements"][0]["date"], "2026-01-02")

    def test_nothing_pending_opens_with_ciencia_nenhuma(self):
        result = self.call("projudi_get_process", adapter(), include_documents=False)
        self.assertEqual((result["success"], result["ciencia"]), (True, {"estado": "nenhuma"}))
        listed = self.call("projudi_list_documents", adapter())
        self.assertEqual((listed["success"], listed["ciencia"]["estado"]), (True, "nenhuma"))

    def test_ciencia_on_read_allow_opens_by_default_and_an_explicit_false_still_refuses(self):
        self.setting.return_value = "allow"
        pending = [{"kind": "intimação aguardando leitura", "process": NUMBER}]
        opened = self.call("projudi_get_process", adapter(pending), include_documents=False)
        self.assertEqual((opened["success"], opened["ciencia"]["estado"]), (True, "dada"))
        self.setting.assert_called_with(system="projudi")
        refused = self.call("projudi_get_process", adapter(pending), include_documents=False, acknowledgeCiencia=False)
        self.assertEqual(refused["error"], "ciencia_pending")

    def test_document_reads_follow_the_setting_too(self):
        self.setting.return_value = "allow"
        fake = adapter([{"kind": "intimação aguardando leitura", "process": NUMBER}])
        fake.download.return_value = (None, "too_large")
        result = self.call("projudi_read_documents", fake, document_ids=["1001"])
        self.assertEqual((result["success"], result["ciencia"]["estado"]), (True, "dada"))


RECURSO = "0000002-34.2026.8.04.0000"


def appeal(intimacoes):
    fake = adapter()
    fake.normalize_number.side_effect = lambda value, portal: value
    fake.open_process.return_value = {
        "number": RECURSO,
        "instance": "2",
        "fields": {},
        "parties": [],
        "movements": [
            {"sequence": "1", "movementId": "1", "description": "Juntada", "date": "02/01/2026", "files": []}
        ],
        "intimacoes": intimacoes,
        "sessoes": [],
        "publicacoes": [],
    }
    fake.download.return_value = (b"%PDF-1.4 ficticio", "application/pdf")
    return fake


READ = {"dataLeitura": "26/11/2026", "prazo": "15", "status": "Em andamento", "tipo": "Intimação"}
UNREAD = {"dataLeitura": "", "prazo": "15", "status": "Aguardando início", "tipo": "Intimação"}


class UnreadIntimationTest(ServerCase):
    def test_only_rows_without_any_closing_date_count(self):
        process = {
            "intimacoes": [READ, UNREAD, {**UNREAD, "status": "CANCELADA"}],
            "movements": [{"intimacoes": [{"destinatario": "Parte", "dataLeitura": "", "dataDecurso": "-"}]}],
        }
        self.assertEqual(len(base.unread_intimations(process)), 2)
        self.assertEqual(base.unread_intimations({"intimacoes": [READ], "movements": [{}]}), [])

    def test_the_process_opens_with_ciencia_desconhecida(self):
        result = self.call(
            "projudi_get_process", appeal([READ, UNREAD]), process_number=RECURSO, include_documents=False
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["ciencia"]["estado"], "desconhecida")
        self.assertEqual(result["ciencia"]["intimacoes"][0]["status"], "Aguardando início")
        self.assertEqual(result["intimacoes"][0]["dataLeitura"], "2026-11-26")

    def test_its_documents_are_refused_before_any_is_opened(self):
        fake = appeal([UNREAD])
        result = self.call("projudi_read_documents", fake, process_number=RECURSO, document_ids=["1001"])
        self.assertEqual((result["success"], result["error"]), (False, "ciencia_unchecked"))
        fake.download.assert_not_called()

    def test_acknowledged_the_documents_open_and_the_block_says_desconhecida(self):
        fake = appeal([UNREAD])
        result = self.call(
            "projudi_read_documents", fake, process_number=RECURSO, document_ids=["1001"], acknowledgeCiencia=True
        )
        self.assertEqual((result["success"], result["ciencia"]["estado"]), (True, "desconhecida"))
        fake.download.assert_called_once()

    def test_read_rows_change_nothing(self):
        fake = appeal([READ])
        result = self.call("projudi_read_documents", fake, process_number=RECURSO, document_ids=["1001"])
        self.assertEqual((result["success"], result["ciencia"]["estado"]), (True, "nenhuma"))


class LastDayTest(unittest.TestCase):
    def test_a_row_awaiting_ciencia_takes_its_last_day_as_estimated_deadline(self):
        awaiting = tjpr.desk_situation({"ultimoDia": "12/01/2026"}, True)
        self.assertEqual(
            awaiting, {"situacao": "aguardando_ciencia", "prazoFinal": "2026-01-12", "prazoFinalTipo": "estimado"}
        )
        self.assertIsNone(tjpr.desk_situation({"ultimoDia": ""}, True)["prazoFinal"])


if __name__ == "__main__":
    unittest.main()
