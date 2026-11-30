"""The common answer format of the Projudi tools (docs/padroes.md, section 6): processNumber, ISO dates, parties with
their pole, cienciaPendente and the list envelope within the answer budget. Data is fictitious."""

import asyncio
import unittest
from unittest import mock

from mcp.client.client import Client

from jurisync.connectors.projudi import common, server
from jurisync.core.responses import BUDGET, compact
from jurisync.core.session_pool import SessionPool

CNJ = "0000001-23.2026.8.04.0001"


def desk_row(number, **extra):
    return {
        "processNumber": f"{number:07d}-23.2026.8.04.0001",
        "parte": "Parte Ficticia",
        "postagem": "02/01/2026",
        "dataIntimacao": "",
        "prazo": "15 dias",
        "partes": [
            {"role": "Promovente", "names": ["Autora Ficticia"]},
            {"role": "Promovido", "names": ["Ré Ficticia"]},
        ],
        **extra,
    }


class FormatTest(unittest.TestCase):
    def test_pole_reads_the_role_of_every_generation(self):
        cases = {
            "Polo Ativo | Autor": "active",
            "Polo Passivo | Réu": "passive",
            "Promovente": "active",
            "Promovido": "passive",
            "Recorrente": "active",
            "Recorrido": "passive",
            "Outras Partes | Testemunha": "other",
            "": "other",
        }
        for role, pole in cases.items():
            with self.subTest(role=role):
                self.assertEqual(common.pole(role), pole)

    def test_a_list_row_gets_iso_dates_parties_and_keeps_the_old_text(self):
        row = common.row(desk_row(1, distribuicao="03/01/2026", arquivamento=""))
        self.assertEqual((row["postagem"], row["postagemText"]), ("2026-01-02", "02/01/2026"))
        self.assertIsNone(row["dataIntimacao"])
        self.assertNotIn("dataIntimacaoText", row)
        self.assertEqual((row["distribuicao"], row["arquivamento"]), ("2026-01-03", None))
        self.assertEqual(
            row["parties"],
            [
                {"pole": "active", "role": "Promovente", "name": "Autora Ficticia"},
                {"pole": "passive", "role": "Promovido", "name": "Ré Ficticia"},
            ],
        )
        self.assertEqual(row["partes"][0]["names"], ["Autora Ficticia"])

    def test_a_flag_is_not_a_date(self):
        row = common.dates({"leituraAutomatica": True, "dataLeitura": "05/01/2026 10:30"})
        self.assertIs(row["leituraAutomatica"], True)
        self.assertEqual(row["dataLeitura"], "2026-01-05T10:30:00")

    def test_a_cpf_in_a_party_name_is_masked(self):
        self.assertEqual(common.party("Autor", "Fulano CPF 123.456.789-01")["name"], "Fulano CPF 123.***.***-01")

    def test_process_numbers_of_every_list(self):
        self.assertEqual(common.number_fields(CNJ), {"processNumber": CNJ})
        self.assertEqual(common.number_fields("00000012320268040001"), {"processNumber": CNJ})
        self.assertEqual(
            common.number_fields("5908387.98"), {"processNumber": "5908387-98", "shortNumber": "5908387-98"}
        )
        self.assertEqual(common.short_number("0000001-23.2026.8.09.0001"), "0000001-23")

    def test_a_process_answer_has_process_number_parties_and_iso_movements(self):
        result = common.process(
            {
                "portal": "tjgo-1g",
                "number": "0000001-23.2026.8.09.0001",
                "parties": [{"role": "Polo Ativo | Autor", "name": "Autora Ficticia", "lawyers": "Adv"}],
                "movements": [{"date": "02/01/2026 10:00:00", "intimacoes": [{"dataLeitura": "-"}]}],
                "intimacoes": [{"dataLeitura": "03/01/2026"}],
            }
        )
        self.assertEqual((result["processNumber"], result["shortNumber"]), (result["number"], "0000001-23"))
        self.assertEqual(
            result["parties"][0],
            {"pole": "active", "role": "Polo Ativo | Autor", "name": "Autora Ficticia", "lawyers": "Adv"},
        )
        self.assertEqual(result["movements"][0]["date"], "2026-01-02T10:00:00")
        self.assertEqual(result["intimacoes"][0]["dataLeitura"], "2026-01-03")


class EnvelopeTest(unittest.TestCase):
    def test_a_list_cut_by_max_pages_says_how_to_read_the_rest(self):
        group = {"list": "cumpridas", "total": 703, "returned": 100, "complete": False, "pages": 36}
        result = {"lists": [{**group, "rows": [desk_row(n) for n in range(100)]}], "complete": False}
        answer = server.intimations_answer(result, 5)
        self.assertEqual((answer["returned"], answer["total"], answer["next"]), (100, 703, {"maxPages": 36}))
        self.assertLess(len(compact(answer)), BUDGET)
        self.assertEqual(answer["lists"][0]["rows"][0]["postagem"], "2026-01-02")

    def test_the_mesa_items_get_iso_dates_and_the_deeper_pages(self):
        item = {
            "processNumber": CNJ,
            "kind": "intimação",
            "dataEnvio": "02/01/2026",
            "ultimoDia": "12/01/2026",
            "inicioPrazo": "",
            "finalPrazo": "",
            "djen": "",
            "situacao": "aguardando_ciencia",
            "cienciaPendente": True,
        }
        desk = [{"list": "intimacoesAguardandoCumprimento", "total": 250, "complete": False, "pages": 3}]
        answer = server.intimations_answer({"items": [item], "total": None, "desk": desk, "complete": False}, 2)
        row = answer["items"][0]
        self.assertEqual((row["dataEnvio"], row["ultimoDia"], row["inicioPrazo"]), ("2026-01-02", "2026-01-12", None))
        self.assertEqual((answer["returned"], answer["total"], answer["next"]), (1, None, {"maxPages": 3}))

    def test_max_pages_never_asks_more_than_the_tool_takes(self):
        group = {"total": 5000, "complete": False, "pages": 250, "rows": []}
        self.assertEqual(server.intimations_answer({"lists": [group]}, 10)["next"], {"maxPages": 50})
        self.assertIsNone(server.intimations_answer({"lists": [dict(group, rows=[])]}, 50)["next"])

    def test_rows_beyond_the_budget_come_with_next_offset(self):
        def result():
            rows = [desk_row(n, classe="x" * 600) for n in range(300)]
            return {
                "groups": [
                    {"instance": "1", "total": 300, "returned": 300, "complete": True, "pages": 15, "processes": rows}
                ]
            }

        first = server.grouped_answer(result(), "processes", None)
        shown = first["returned"]
        self.assertTrue(0 < shown < 300)
        self.assertLess(len(compact(first)), BUDGET)
        self.assertEqual((first["total"], first["next"]), (300, {"offset": shown}))
        self.assertEqual(first["groups"][0]["returned"], shown)
        second = server.grouped_answer(result(), "processes", None, offset=shown)
        self.assertEqual(second["groups"][0]["processes"][0]["processNumber"], f"{shown:07d}-23.2026.8.04.0001")
        rest = 300 - shown
        if second["next"] is None:
            self.assertEqual(second["returned"], rest)

    def test_tjgo_rows_name_the_short_number_and_say_what_awaits_ciencia(self):
        result = {
            "diario": [
                {
                    "id": "1",
                    "process": "5908387.98",
                    "movement": "Intimação",
                    "movementDate": "01/01/2026",
                    "publication": "05/01/2026",
                    "deadline": "20/01/2026",
                    "situacao": "prazo_correndo",
                    "prazoFinal": "2026-01-20",
                    "prazoFinalTipo": "estimado",
                },
                {
                    "id": "2",
                    "process": "1234567-01",
                    "movement": "Intimação",
                    "movementDate": "",
                    "publication": "30/12/2099",
                    "deadline": "",
                    "situacao": "aguardando_publicacao",
                    "prazoFinal": None,
                    "prazoFinalTipo": None,
                },
            ],
            "awaitingPublicationNotOnHome": [],
            "portalPending": [
                {
                    "process": "7654321-00",
                    "text": "Intimação",
                    "situacao": "aguardando_ciencia",
                    "prazoFinal": None,
                    "prazoFinalTipo": None,
                },
            ],
            "complete": True,
        }
        answer = server.intimations_answer(result, None)
        self.assertEqual((answer["returned"], answer["total"], answer["next"]), (3, 3, None))
        first, waiting = answer["diario"]
        self.assertEqual((first["processNumber"], first["shortNumber"]), ("5908387-98", "5908387-98"))
        self.assertEqual((first["publication"], first["publicationText"]), ("2026-01-05", "05/01/2026"))
        self.assertEqual([first["cienciaPendente"], waiting["cienciaPendente"]], [False, True])
        self.assertIsNone(waiting["movementDate"])
        self.assertTrue(answer["portalPending"][0]["cienciaPendente"])

    def test_tjgo_hearings_count_only_and_still_carry_the_envelope(self):
        answer = server.grouped_answer({"supported": False, "hearingsToday": [], "complete": False}, "hearings", None)
        self.assertEqual((answer["hearings"], answer["returned"], answer["total"], answer["next"]), ([], 0, None, None))


class ToolEnvelopeTest(unittest.TestCase):
    def setUp(self):
        pool = SessionPool(login=lambda portal: object(), refresh=lambda portal, s: s, close=lambda s: None)
        patcher = mock.patch.object(server, "sessions", pool)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, name, arguments):
        async def run():
            async with Client(server.create_server()) as client:
                return await client.call_tool(name, arguments)

        return asyncio.run(run()).structured_content

    def test_list_processes_takes_an_offset_and_answers_the_envelope(self):
        desk = mock.Mock(flavor="legacy-local")
        rows = [desk_row(n) for n in range(3)]
        desk.list_processes.side_effect = lambda *a, **k: {
            "situation": "ativos",
            "groups": [
                {"instance": "1", "total": 3, "returned": 3, "complete": True, "pages": 1, "processes": list(rows)}
            ],
            "complete": True,
        }
        with mock.patch.dict(server.ADAPTERS, {"legacy-local": desk}):
            answer = self.call("projudi_list_processes", {"portal": "tjam-1g", "offset": 1})
        self.assertEqual((answer["returned"], answer["total"], answer["next"]), (2, 3, None))
        self.assertEqual(answer["groups"][0]["processes"][0]["processNumber"], "0000001-23.2026.8.04.0001")
        self.assertEqual(answer["groups"][0]["processes"][0]["parties"][1]["pole"], "passive")


if __name__ == "__main__":
    unittest.main()
