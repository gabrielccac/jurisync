"""The ciência of the tools that open a Projudi process is only reported, never a refusal (Gabriel's rule of
2026-11-30): the lawyer's pending lists are checked before the process is searched and the answer carries the
``ciencia`` block (pendente/nenhuma/desconhecida on the process, dada on a document read). Data is fictitious."""

import asyncio
import unittest
from unittest import mock

from mcp.client.client import Client

from jurisync.connectors.projudi import base, server, tjpr
from jurisync.core.session_pool import SessionPool

NUMBER = "0000001-23.2026.8.04.0001"
PENDING = [{"kind": "intimação aguardando leitura", "process": NUMBER}]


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
    fake.download.return_value = (b"%PDF-1.4 ficticio", "application/pdf")
    return fake


class ServerCase(unittest.TestCase):
    def setUp(self):
        pool = SessionPool(login=lambda portal: object(), refresh=lambda portal, s: s, close=lambda s: None)
        patcher = mock.patch.object(server, "sessions", pool)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, name, fake, **arguments):
        async def run():
            async with Client(server.create_server()) as client:
                return await client.call_tool(name, {"portal": "tjam-1g", "process_number": NUMBER, **arguments})

        with mock.patch.dict(server.ADAPTERS, {"legacy-local": fake}):
            return asyncio.run(run()).structured_content


class ProcessCienciaTest(ServerCase):
    def test_a_pending_process_opens_and_says_pendente(self):
        for tool in ("projudi_get_process", "projudi_list_documents"):
            with self.subTest(tool=tool):
                fake = adapter(PENDING)
                arguments = {"include_documents": False} if tool == "projudi_get_process" else {}
                result = self.call(tool, fake, **arguments)
                self.assertTrue(result["success"])
                self.assertEqual(result["ciencia"]["estado"], "pendente")
                self.assertIn("aviso", result["ciencia"])
                self.assertEqual(result["ciencia"]["intimacoes"][0]["process"], NUMBER)
                fake.pending_ciencia.assert_called_once()
                fake.open_process.assert_called_once()

    def test_the_get_shows_its_dates_and_the_pending_flag(self):
        result = self.call("projudi_get_process", adapter(PENDING), include_documents=False)
        self.assertEqual((result["processNumber"], result["movements"][0]["date"]), (NUMBER, "2026-01-02"))

    def test_unreadable_lists_open_with_ciencia_desconhecida(self):
        fake = adapter(unchecked="the desk's pending intimations could not be read")
        result = self.call("projudi_get_process", fake, include_documents=False)
        self.assertTrue(result["success"])
        self.assertEqual(result["ciencia"]["estado"], "desconhecida")
        self.assertEqual(result["ciencia"]["motivo"], "the desk's pending intimations could not be read")

    def test_a_generation_without_a_pending_list_is_desconhecida_never_nenhuma(self):
        fake = adapter()
        fake.pending_ciencia.return_value = None
        result = self.call("projudi_get_process", fake, include_documents=False)
        self.assertEqual(result["ciencia"]["estado"], "desconhecida")
        self.assertIn("no list of communications awaiting ciência", result["ciencia"]["motivo"])

    def test_nothing_pending_opens_with_ciencia_nenhuma(self):
        result = self.call("projudi_get_process", adapter(), include_documents=False)
        self.assertEqual((result["success"], result["ciencia"]), (True, {"estado": "nenhuma"}))
        listed = self.call("projudi_list_documents", adapter())
        self.assertEqual((listed["success"], listed["ciencia"]["estado"]), (True, "nenhuma"))

    def test_a_document_read_of_a_pending_process_is_never_refused_and_says_dada(self):
        fake = adapter(PENDING)
        result = self.call("projudi_read_documents", fake, document_ids=["1001"])
        self.assertEqual((result["success"], result["ciencia"]["estado"]), (True, "dada"))
        fake.download.assert_called_once()


RECURSO = "0000002-34.2026.8.04.0000"


def appeal(intimacoes):
    fake = adapter()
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

    def test_its_documents_are_read_and_the_block_says_desconhecida(self):
        fake = appeal([UNREAD])
        result = self.call("projudi_read_documents", fake, process_number=RECURSO, document_ids=["1001"])
        self.assertEqual((result["success"], result["ciencia"]["estado"]), (True, "desconhecida"))
        fake.download.assert_called_once()

    def test_read_rows_change_nothing(self):
        result = self.call("projudi_read_documents", appeal([READ]), process_number=RECURSO, document_ids=["1001"])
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
