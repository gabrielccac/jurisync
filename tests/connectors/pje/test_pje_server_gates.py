"""The PJe MCP server's own gates: draft writes need PJE_ALLOW_DRAFT_WRITES. A pending ciência is no gate (JURI-31):
the read happens and its ciencia block says what it did; a leftover acknowledgeCiencia is dropped in silence."""

import asyncio
import contextlib
import copy
import os
import tempfile
import typing
import unittest
from unittest import mock

from mcp.client.client import Client

from jurisync.connectors.pje import expedientes, search, server
from jurisync.core import credentials
from jurisync.core.session_pool import SessionExpired, SessionPool

NUMBER = "0003597-10.2026.4.05.8303"
URL = "https://pje1g.trf5.jus.br/pje/seam/resource/rest/pje-legacy/documento/download/TRF5/token/123/456"
CERTIDAO = (
    f"<html><p>PROCESSO : {NUMBER} EXPEDIENTES GERADOS Parte Documento Meio Prazo Pessoal "
    "LAERCIO JOSE (456 - Intimação) Diário Eletrônico 15 dias Não "
    "O(s) documento(s) ficará(ão) disponível(is)</p></html>"
).encode()
PENDING = {
    "expedienteId": "9",
    "documentId": "456",
    "tipo": "Intimação",
    "parte": "AUTORA",
    "prazoDias": 15,
    "limite": "2026-10-30",
    "ciencia": None,
    "atoPath": "/pje/Painel/painel_usuario/popup/visualizarExpediente.seam?idProcessoParteExpediente=9&x=2",
}
TIMELINE = [
    {"date": "05 out. 2026", "movements": [{"documents": [{"id": "456", "title": "Intimação", "download_url": URL}]}]}
]


def call_each(calls):
    async def run():
        async with Client(server.create_server()) as client:
            return [await client.call_tool(name, arguments) for name, arguments in calls]

    return [
        (result.content[0].text if result.is_error else result.structured_content, result.is_error)
        for result in asyncio.run(run())
    ]


def call(name, arguments):
    return call_each([(name, arguments)])[0]


class PjeServerCase(unittest.TestCase):
    def setUp(self):
        self.session = mock.MagicMock()
        self.logins = []
        pool = SessionPool(
            login=lambda key: self.logins.append(key) or self.session,
            refresh=lambda _key, session: session,
            close=lambda _session: None,
        )
        patcher = mock.patch.object(server, "sessions", pool)
        patcher.start()
        self.addCleanup(patcher.stop)


class DraftWriteGateTest(PjeServerCase):
    def setUp(self):
        super().setUp()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        env = mock.patch.dict(os.environ, {"JURISYNC_FILING_DIR": self.directory.name, "PJE_ALLOW_DRAFT_WRITES": ""})
        env.start()
        self.addCleanup(env.stop)
        stage = mock.patch.object(server.filing, "run_stage", return_value={"ok": True})
        self.run_stage = stage.start()
        self.addCleanup(stage.stop)

    def test_every_write_stage_and_the_delete_are_refused_without_the_flag(self):
        calls = [
            ("pje_fill_draft", {"runId": "run1", "stage": stage}) for stage in typing.get_args(server.DraftWriteStage)
        ]
        calls.append(("pje_delete_draft", {"draftId": "123", "authorName": "EXAMPLE", "authorCpf": "12345678909"}))
        jobs = dict(server.fill_jobs)
        # Locally the flag is unset; hosted, an office without it does not inherit the server's own "true".
        for server_flag, office in (
            ("", None),
            ("false", None),
            ("true", {}),
            ("true", {"PJE_ALLOW_DRAFT_WRITES": "no"}),
        ):
            scope = credentials.scope("office-a", office) if office is not None else contextlib.nullcontext()
            with mock.patch.dict(os.environ, {"PJE_ALLOW_DRAFT_WRITES": server_flag}), scope:
                results = call_each(calls)
            for (name, arguments), (text, error) in zip(calls, results, strict=True):
                with self.subTest(server_flag=server_flag, office=office, tool=name, stage=arguments.get("stage")):
                    self.assertTrue(error)
                    self.assertIn("PJE_ALLOW_DRAFT_WRITES=true", text)
        self.run_stage.assert_not_called()
        self.assertEqual(self.logins, [])
        self.assertEqual(server.fill_jobs, jobs)  # no background fill was started

    def test_reads_still_work_and_a_granted_write_is_never_repeated(self):
        _, error = call("pje_search_pending_drafts", {"name": "EXAMPLE"})
        self.assertFalse(error)
        self.assertEqual(self.run_stage.call_args.args[0], "pending-search")

        # A write runs once on the pooled session (sessions.session), never through sessions.run's retry.
        self.run_stage.reset_mock()
        self.run_stage.side_effect = SessionExpired("expired mid-write")
        with mock.patch.dict(os.environ, {"PJE_ALLOW_DRAFT_WRITES": "true"}):
            text, error = call(
                "pje_delete_draft", {"draftId": "123", "authorName": "EXAMPLE", "authorCpf": "12345678909"}
            )
        self.assertTrue(error, text)
        self.assertEqual(self.run_stage.call_count, 1)
        self.assertEqual(self.run_stage.call_args.args[0], "delete-draft")
        self.assertEqual(self.run_stage.call_args.kwargs["draft_id"], "123")


class ReadDocumentsCienciaTest(PjeServerCase):
    def read(self, **arguments):
        response = mock.Mock(status_code=200, headers={"Content-Type": "text/html;charset=UTF-8"})
        response.iter_content.return_value = iter([CERTIDAO])
        self.session.get.return_value = response
        found = {
            "success": True,
            "portal": "trf5-1g",
            "numero_processo": NUMBER,
            "processo_id": "123",
            "timeline": copy.deepcopy(TIMELINE),
            "expedientes": [dict(PENDING)],
        }
        with mock.patch.object(search, "search_process", return_value=found):
            return call(
                "pje_read_documents",
                {"processNumber": NUMBER, "portal": "trf5-1g", "documentIds": ["456"], **arguments},
            )

    def test_a_pending_communication_is_read_and_reported_dada(self):
        result, error = self.read()
        self.assertFalse(error, result)
        self.assertEqual(result["ciencia"]["estado"], "dada")
        self.assertEqual(result["ciencia"]["intimacoes"][0]["expedienteId"], "9")
        self.assertNotIn("acknowledgeCiencia", result)
        self.session.get.assert_called()

    def test_a_leftover_acknowledge_ciencia_is_dropped_in_silence(self):
        for value in (True, False):
            self.session.get.reset_mock()
            result, error = self.read(acknowledgeCiencia=value)
            self.assertFalse(error, result)
            self.assertEqual(result["ciencia"]["estado"], "dada")
            self.assertNotIn("acknowledgeCiencia", result)
            self.session.get.assert_called()


class ReadExpedienteAtoCienciaTest(PjeServerCase):
    def setUp(self):
        super().setUp()
        lookup = {"process_id": "123", "ca": "abc", "search_results": [], "referer": "https://pje1g.trf5.jus.br/pje/"}
        page = {
            "html": "<html></html>",
            "status": 200,
            "download_pattern": None,
            "first_timeline": [],
            "timeline": copy.deepcopy(TIMELINE),
            "pagination": None,
        }
        act = mock.Mock(status_code=200, content=b"<html><body>Intime-se a autora.</body></html>", headers={})
        for target in (
            mock.patch.object(search, "_recall", return_value=(None, None)),
            mock.patch.object(search, "_find_process", return_value=lookup),
            mock.patch.object(search, "_detail_page", return_value=page),
            mock.patch.object(search, "fetch_expedientes", side_effect=lambda *_: ([dict(PENDING)], True)),
        ):
            target.start()
            self.addCleanup(target.stop)
        opener = mock.patch.object(expedientes.jsf, "get", return_value=act)
        self.open_act = opener.start()
        self.addCleanup(opener.stop)

    def read(self, **arguments):
        result, error = call(
            "pje_read_expediente_ato", {"processNumber": NUMBER, "portal": "trf5-1g", "expedienteId": "9", **arguments}
        )
        self.assertFalse(error, result)
        return result

    def test_a_pending_act_is_opened_and_reported_dada(self):
        result = self.read()
        self.assertNotIn("error", result["ato"])
        self.assertEqual(result["ciencia"]["estado"], "dada")
        self.assertEqual(result["ciencia"]["intimacoes"][0]["expedienteId"], "9")
        self.assertIn("informe o usuário", result["ciencia"]["aviso"])
        self.open_act.assert_called_once()
        self.assertIn("idProcessoParteExpediente=9", self.open_act.call_args.args[1])

    def test_a_leftover_acknowledge_ciencia_false_does_not_keep_it_closed(self):
        result = self.read(acknowledgeCiencia=False)
        self.assertEqual(result["ciencia"]["estado"], "dada")
        self.assertNotIn("acknowledgeCiencia", result)
        self.open_act.assert_called_once()

    def test_an_act_request_that_reached_pje_and_failed_is_desconhecida(self):
        self.open_act.side_effect = RuntimeError("PJe expediente act returned HTTP 500")
        result = self.read()
        self.open_act.assert_called_once()
        self.assertIn("HTTP 500", result["ato"]["error"])
        self.assertEqual(result["ciencia"]["estado"], "desconhecida")
        self.assertIn("HTTP 500", result["ciencia"]["motivo"])
        self.assertIn("pode ter sido registrada", result["ciencia"]["aviso"])
        self.assertEqual(result["ciencia"]["intimacoes"][0]["expedienteId"], "9")

    def test_an_act_without_a_link_is_never_requested_and_stays_pendente(self):
        unlinked = {**PENDING, "atoPath": None}
        with mock.patch.object(search, "fetch_expedientes", side_effect=lambda *_: ([dict(unlinked)], True)):
            result = self.read()
        self.open_act.assert_not_called()
        self.assertIn("no readable act link", result["ato"]["error"])
        self.assertEqual(result["ciencia"]["estado"], "pendente")
        self.assertNotIn("motivo", result["ciencia"])


class WrongCourtBeforeLoginTest(PjeServerCase):
    """A number of another court is refused before the session is taken: it never costs a login (natalia trt5-1g)."""

    CASES = [
        ("pje_get_process", {"processNumber": NUMBER, "portal": "trt5-1g"}),
        # Same region, other branch of justice: TJMG (8.13) is not TRT13 (5.13).
        ("pje_get_process", {"processNumber": "0000001-11.2026.5.13.0001", "portal": "tjmg-pje-1g"}),
        ("pje_read_documents", {"processNumber": NUMBER, "portal": "tjba-2g", "documentIds": ["1"]}),
        ("pje_read_expediente_ato", {"processNumber": NUMBER, "portal": "trt20-1g", "expedienteId": "9"}),
        ("pje_list_watched_processes", {"processNumber": NUMBER, "portal": "trf1-1g"}),
        ("pje_list_intimacoes", {"processNumber": NUMBER, "portal": "trf1-1g"}),
        ("pje_get_process", {"processNumber": "123", "portal": "trf5-1g"}),
    ]

    def test_a_number_of_another_court_is_refused_without_a_login(self):
        for name, arguments in self.CASES:
            with self.subTest(name=name, portal=arguments["portal"]):
                text, is_error = call(name, arguments)
                self.assertTrue(is_error)
                self.assertRegex(text, "does not belong to|format")
        self.assertEqual(self.logins, [])
        self.session.get.assert_not_called()

    def test_the_portal_own_number_still_logs_in(self):
        with mock.patch.object(server, "fetch_process", return_value={"success": True, "timeline": []}) as fetch:
            call("pje_get_process", {"processNumber": NUMBER, "portal": "trf5-1g"})
        self.assertEqual(self.logins, ["trf5-1g"])
        fetch.assert_called_once()


class PautaTest(PjeServerCase):
    def test_the_pauta_defaults_to_today_and_the_next_90_days(self):
        answer = {"success": True, "portal": "trf5-1g", "items": [], "complete": True}
        with (
            mock.patch.object(server, "read_pauta", return_value=answer) as read,
            mock.patch.object(server, "date", mock.Mock(wraps=server.date, today=lambda: server.date(2026, 11, 27))),
        ):
            result, is_error = call("pje_list_audiencias", {"portal": "trf5-1g"})
            self.assertFalse(is_error)
            self.assertEqual(read.call_args.args[1:], ("trf5-1g", "2026-11-27", "2027-02-25"))
            call("pje_list_audiencias", {"portal": "trf5-1g", "dateFrom": "2026-01-01", "dateTo": "2026-12-31"})
            self.assertEqual(read.call_args.args[2:], ("2026-01-01", "2026-12-31"))
        self.assertTrue(result["complete"])

    def test_an_impossible_date_is_an_input_error(self):
        for arguments in ({"dateFrom": "2026-13-01"}, {"dateFrom": "2026-12-01", "dateTo": "2026-11-01"}):
            text, is_error = call("pje_list_audiencias", {"portal": "trf5-1g", **arguments})
            self.assertTrue(is_error, text)
        self.assertEqual(self.logins, [])


if __name__ == "__main__":
    unittest.main()
