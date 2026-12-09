"""Offline tests of the ADVBOX global search (advbox_search_records) and the CRM board (advbox_get_board). The answers
are invented and keep only the structure the real routes use."""

import asyncio
import json
import os
import unittest
from unittest import mock

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import TypeAdapter

from jurisync.connectors.advbox import board as board_module
from jurisync.connectors.advbox import server
from jurisync.connectors.advbox.client import AdvboxClient
from jurisync.connectors.advbox.records import AdvboxRecords
from jurisync.core import responses
from jurisync.core.contracts import (
    AdvboxBoard,
    AdvboxBoardCard,
    AdvboxCnjCheck,
    AdvboxFoundCustomer,
    AdvboxFoundLawsuit,
    AdvboxTaxIdCheck,
    Listing,
)
from jurisync.core.errors import InputError, PortalError
from tests.connectors.advbox import samples
from tests.connectors.advbox.helpers import WRITE_ENV, fake_session, tool

CID, LID = samples.CUSTOMER_ID, samples.LAWSUIT_ID
FOUND = TypeAdapter(Listing[AdvboxFoundCustomer | AdvboxFoundLawsuit])


def search_answer(extra=0):
    customers = [
        {
            "id": int(CID),
            "name": 'MARIA <span class="mark">FICT</span>ICIA',
            "identification": "123.456.789-09",
            "cellphone": "(11) 90000-0000",
            "email": "maria@example.invalid",
            "filter": "Maria Ficticia",
            "link": f"customers/{CID}/edit",
            "lawsuit": f"lawsuits/create?id={CID}",
            "docs": f"print/{CID}",
            "created_at": "09/12/2026",
        },
        {"id": 900002, "name": "EMPRESA FICTICIA LTDA", "identification": "11.222.333/0001-81", "created_at": ""},
    ] + [{"id": 910000 + n, "name": f"PESSOA FICTICIA {n:04d} " + "X" * 40, "identification": ""} for n in range(extra)]
    lawsuits = [
        {
            "link": f"lawsuits/{LID}/edit",
            "task": f"posts/create?lawsuit={LID}",
            "docs": f"print/{CID}/{LID}",
            "number": "0000001-00.2026.8.17.0001",
            "folder": '<span class="mark">PASTA</span> FICTICIA',
            "title": "Previdenciário",
            "tag": "",
            "customers": ["MARIA FICTICIA"],
        }
    ]
    return json.dumps({"customers": customers, "lawsuits": lawsuits, "total": len(customers) + len(lawsuits)})


class SearchCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, WRITE_ENV))
        self.session = fake_session(exclusive=True)
        self.answers = {}
        self.posted = []
        self.session.post.side_effect = self.post
        self.client = AdvboxClient(session=self.session)
        self.records = AdvboxRecords(self.client)

    def post(self, path, params=None):
        self.posted.append((path, params))
        return self.answers.get(path, "")


class SearchTest(SearchCase):
    def test_people_and_lawsuits_come_clean_with_their_ids_and_a_masked_cpf(self):
        self.answers["/search"] = search_answer()
        result = self.records.search("fict")
        self.assertEqual(self.posted, [("/search", {"search": "fict"})])
        person, company, lawsuit = result["records"]
        self.assertEqual(
            person,
            {
                "kind": "customer",
                "customerId": CID,
                "name": "MARIA FICTICIA",
                "taxId": "123.***.***-09",
                "createdAt": "2026-12-09",
            },
        )
        self.assertEqual((company["taxId"], company["createdAt"]), ("11.222.333/0001-81", None))
        self.assertEqual(
            lawsuit,
            {
                "kind": "lawsuit",
                "lawsuitId": LID,
                "processNumber": "0000001-00.2026.8.17.0001",
                "folder": "PASTA FICTICIA",
                "actionType": "Previdenciário",
                "parties": ["MARIA FICTICIA"],
            },
        )
        text = json.dumps(result)
        for private in ("maria@example.invalid", "90000-0000", "123.456.789-09", "<span"):
            self.assertNotIn(private, text)

    def test_the_answer_matches_the_listing_contract_and_pages_by_offset(self):
        self.answers["/search"] = search_answer(extra=120)
        first = self.records.search("pessoa")
        FOUND.validate_python({**first, "items": first["records"]}, strict=True)
        self.assertEqual((first["returned"], first["total"], first["next"]), (50, 123, {"offset": 50}))
        last = self.records.search("pessoa", offset=100)
        self.assertEqual((last["returned"], last["next"]), (23, None))
        self.assertEqual(last["records"][-1]["kind"], "lawsuit")

    def test_a_short_term_is_refused_before_anything_is_sent(self):
        for term in ("", "  ", "ab", " ab "):
            with self.assertRaises(InputError):
                self.records.search(term)
        self.assertEqual(self.posted, [])

    def test_an_answer_that_is_not_the_search_json_is_a_portal_error(self):
        self.answers["/search"] = "<html>login</html>"
        with self.assertRaises(PortalError):
            self.records.search("maria")
        self.answers["/search"] = "[]"
        with self.assertRaises(PortalError):
            self.records.search("maria")

    def test_a_huge_answer_stays_within_the_budget(self):
        self.answers["/search"] = search_answer(extra=3000)
        result = self.records.search("pessoa")
        self.assertLessEqual(len(responses.compact(result)), responses.BUDGET)
        self.assertIsNotNone(result["next"])


class TaxIdTest(SearchCase):
    def test_a_registered_cpf_names_the_person_and_the_path_carries_the_mask(self):
        self.answers["/customers/exists/123.456.789-09"] = (
            f'<p>Esta pessoa já está cadastrada.</p><a href="customers/{CID}/edit" class="popup">ver</a>'
        )
        result = self.records.tax_id("12345678909")
        TypeAdapter(AdvboxTaxIdCheck).validate_python(result, strict=True)
        self.assertEqual((result["exists"], result["customerId"], result["taxId"]), (True, CID, "123.***.***-09"))

    def test_an_empty_answer_means_it_is_free_and_a_cnpj_slash_becomes_a_bar(self):
        result = self.records.tax_id("11.222.333/0001-81")
        self.assertEqual(self.posted[0][0], "/customers/exists/11.222.333%7C0001-81")
        self.assertEqual((result["exists"], result["customerId"], result["taxId"]), (False, None, "11.222.333/0001-81"))

    def test_a_number_of_the_wrong_size_and_an_answer_without_an_id_are_refused(self):
        with self.assertRaises(InputError):
            self.records.tax_id("123")
        self.answers["/customers/exists/123.456.789-09"] = "<html>something else</html>"
        with self.assertRaises(PortalError):
            self.records.tax_id("123.456.789-09")

    def test_the_third_party_lookup_is_never_called(self):
        self.records.tax_id("123.456.789-09")
        self.assertNotIn("/finder", [path for path, _ in self.posted])


class CnjTest(SearchCase):
    def test_a_valid_number_names_the_court(self):
        self.answers["/autocomplete-process"] = (
            '{"judiciary":"Justi\\u00e7a Estadual Comum","courts_id":80,"year":2026,"j":8}'
        )
        result = self.records.cnj("0000001-00.2026.8.17.0001")
        TypeAdapter(AdvboxCnjCheck).validate_python(result, strict=True)
        self.assertEqual(self.posted, [("/autocomplete-process", {"cnj": "0000001-00.2026.8.17.0001"})])
        self.assertEqual(
            (result["valid"], result["courtId"], result["judiciary"]), (True, "80", "Justiça Estadual Comum")
        )

    def test_a_number_adviox_does_not_accept_is_not_valid_and_a_malformed_one_is_refused(self):
        self.answers["/autocomplete-process"] = "invalid"
        result = self.records.cnj("0000001-00.2026.8.17.0001")
        TypeAdapter(AdvboxCnjCheck).validate_python(result, strict=True)
        self.assertEqual(result, {"success": True, "mode": "cnj", "valid": False})
        with self.assertRaises(InputError):
            self.records.cnj("12345")
        self.assertEqual(len(self.posted), 1)


class SearchToolTest(SearchCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(server, "client", self.client))

    def test_the_mode_picks_the_lookup_and_the_tool_is_read_only(self):
        self.answers["/search"] = search_answer()
        self.answers["/autocomplete-process"] = "invalid"
        search = tool("advbox_search_records")
        self.assertEqual(search(term="maria")["mode"], "all")
        self.assertEqual(search(term="123.456.789-09", mode="tax_id")["mode"], "tax_id")
        self.assertEqual(search(term="0000001-00.2026.8.17.0001", mode="cnj")["mode"], "cnj")
        listed = {item.name: item for item in asyncio.run(server.create_server().list_tools())}
        self.assertTrue(listed["advbox_search_records"].annotations.read_only_hint)
        self.assertEqual(listed["advbox_search_records"].input_schema["properties"]["term"]["minLength"], 3)

    def test_an_error_reaches_the_agent_with_the_next_step(self):
        with self.assertRaises(ToolError) as caught:
            tool("advbox_search_records")(term="ab")
        self.assertIn("Próximo passo", str(caught.exception))


# -- the CRM board -----------------------------------------------------------------------------------------------------


def card(lawsuit_id, parties="MARIA FICTICIA", group="Previdenciário", kind="Processo adm - beneficio", **extra):
    number, fees, stagnant = extra.get("number"), extra.get("fees"), extra.get("stagnant")
    markup = f'<a href="lawsuits/{lawsuit_id}/edit" class="link popup">'
    if stagnant:
        markup += f'<p class="tag stagnant" title="{stagnant} dias estagnado">{stagnant} dias</p>'
    markup += f'<p class="title">{parties}</p><p class="description margin-top">{group}<br />{kind}</p>'
    if number:
        markup += (
            f'<p class="description copy">{number}<i class="material-icons copy-clipboard" data-copy="{number}" '
            'title="Copiar número">content_copy</i></p>'
        )
    if fees:
        markup += f'<p class="description item"><i class="material-icons">attach_money</i> {fees}</p>'
    markup += '<div class="footer"><img src="https://img.example.invalid/1.jpg" title="Responsável: Ana Fictícia" class="user" /></div></a>'
    markup += f'<ul class="buttons"><li><a href="posts/create?lawsuit={lawsuit_id}" class="item">x</a></li></ul>'
    return {"id": int(lawsuit_id), "process": True, "title": markup}


def column(stage_id, name, count, cards):
    title = f'{name} <p class="kanban-title-count">{count}</p> <a href="stages/{stage_id}/edit" class="popup material-icons">more_vert</a>'
    return {"id": f"_{stage_id}", "title": title, "type": "processes", "item": cards}


PERFORMANCE = json.dumps(
    {
        "type": "crm",
        "processes": '<p class="total">6.678</p><p class="label">Processos</p>',
        "stagnant": '<p class="total">4.711</p><p class="label" title="x">Estagnado</p><i class="material-icons">help</i>',
        "recently": '<p class="total">7</p><p class="label">Recebidos este mês</p>',
        "fees": '<p class="total">3.332.430,60</p>',
    }
)


class BoardCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, WRITE_ENV))
        self.session = fake_session(exclusive=True)
        self.board_answer = json.dumps(
            [
                column(
                    "7090",
                    "1 - Atendimento",
                    "3.750",
                    [card(LID, number="0000001-00.2026.8.17.0001", fees="1.500,00", stagnant="14")]
                    + [card(str(810000 + n)) for n in range(6)],
                ),
                column("7091", "2 - Lead", "0", []),
            ]
        )
        self.posted = []
        self.session.post.side_effect = self.post
        self.client = AdvboxClient(session=self.session)
        self.board = board_module.AdvboxBoard(self.client)

    def post(self, path, params=None):
        self.posted.append((path, params))
        return PERFORMANCE if path == "/crm-performance" else self.board_answer


class BoardParserTest(unittest.TestCase):
    def test_a_card_gives_only_what_its_markup_holds(self):
        full = board_module.parse_card(card(LID, number="0000001-00.2026.8.17.0001", fees="1.500,00", stagnant="1.014"))
        TypeAdapter(AdvboxBoardCard).validate_python(full, strict=True)
        self.assertEqual(
            full,
            {
                "lawsuitId": LID,
                "parties": "MARIA FICTICIA",
                "group": "Previdenciário",
                "actionType": "Processo adm - beneficio",
                "processNumber": "0000001-00.2026.8.17.0001",
                "fees": 1500.0,
                "stagnantDays": 1014,
                "responsible": "Ana Fictícia",
            },
        )
        bare = board_module.parse_card(card("810001"))
        self.assertEqual((bare["processNumber"], bare["fees"], bare["stagnantDays"]), (None, None, None))

    def test_the_columns_and_the_totals_are_read_as_numbers(self):
        columns = board_module.parse_columns(
            [column("7090", "1 - Atendimento/análise", "3.750", [card(LID)]), column("7091", "2 - Lead", "0", [])]
        )
        self.assertEqual(
            (columns[0]["stageId"], columns[0]["name"], columns[0]["count"]), ("7090", "1 - Atendimento/análise", 3750)
        )
        self.assertEqual((columns[1]["count"], columns[1]["cards"]), (0, []))
        self.assertEqual(
            board_module.parse_totals(json.loads(PERFORMANCE)),
            {"processes": 6678, "stagnant": 4711, "recent": 7, "fees": 3332430.6},
        )

    def test_a_shape_that_is_not_the_board_is_a_portal_error(self):
        with self.assertRaises(PortalError):
            board_module.parse_columns({"error": 1})
        with self.assertRaises(PortalError):
            board_module.parse_totals([])


class BoardTest(BoardCase):
    def test_the_overview_sends_the_minimal_form_and_shows_a_few_cards_per_stage(self):
        result = self.board.overview(1, per_stage=3)
        TypeAdapter(AdvboxBoard).validate_python(result, strict=True)
        board_form = self.posted[0]
        self.assertEqual(board_form[0], "/board-crm")
        self.assertEqual(
            board_form[1],
            {"sEcho": "1", "steps_id": "1", "display_stagnant": "1", "search": "", "report_url": "report/lawsuits"},
        )
        self.assertEqual(self.posted[1], ("/crm-performance", board_form[1]))
        first, second = result["stages"]
        self.assertEqual((first["count"], len(first["cards"])), (3750, 3))
        self.assertEqual(first["next"], {"stageId": "7090", "offset": 3})
        self.assertEqual((second["count"], second["next"]), (0, None))
        self.assertEqual(result["totals"]["processes"], 6678)
        self.assertNotIn("note", result)

    def test_the_filters_are_sent_as_the_screen_does(self):
        self.board.overview(3, stagnant="only", search="maria", customer_id=77, archived=True)
        form = self.posted[0][1]
        self.assertEqual(
            (form["steps_id"], form["display_stagnant"], form["search"], form["customer"], form["archived"]),
            ("3", "2", "maria", "77", "1"),
        )
        self.board.overview(3, stagnant="none")
        self.assertEqual(self.posted[2][1]["display_stagnant"], "0")
        self.assertNotIn("archived", self.posted[2][1])
        self.assertNotIn("customer", self.posted[2][1])
        for unsupported in ("users_id", "groups_id[]", "type_lawsuits_id[]"):
            self.assertNotIn(unsupported, form)

    def test_one_stage_is_read_from_an_offset_with_the_load_more_call(self):
        self.board_answer = json.dumps(
            [column("7090", "1 - Atendimento", "3.750", [card(str(900000 + n)) for n in range(20)])]
        )
        result = self.board.column(1, 7090, 20)
        self.assertEqual(
            self.posted[0][1],
            {
                "sEcho": "1",
                "steps_id": "1",
                "display_stagnant": "1",
                "search": "",
                "report_url": "report/lawsuits",
                "stages_id": 7090,
                "items": 20,
            },
        )
        FOUND = TypeAdapter(Listing[AdvboxBoardCard])
        FOUND.validate_python({**result, "items": result["cards"]}, strict=True)
        self.assertEqual((result["returned"], result["total"], result["next"]), (20, 3750, {"offset": 40}))
        self.assertEqual(len(self.posted), 1)  # the counters are not asked again

    def test_the_end_of_a_stage_has_no_next(self):
        self.board_answer = json.dumps([column("7090", "1 - Atendimento", "3.750", [])])
        self.assertEqual(
            (self.board.column(1, 7090, 3750)["cards"], self.board.column(1, 7090, 3750)["next"]), ([], None)
        )
        self.board_answer = "[]"
        self.assertEqual(self.board.column(1, 7090, 20)["returned"], 0)  # past the last card: no column at all
        with self.assertRaisesRegex(ValueError, "not a stage of phase 1"):  # a stage of another phase
            self.board.column(1, 7090, 0)

    def test_many_long_cards_are_cut_to_fit_and_the_answer_says_so(self):
        long = "NOME MUITO LONGO " * 12
        self.board_answer = json.dumps(
            [
                column(
                    str(7000 + n),
                    f"{n} - Etapa",
                    "500",
                    [card(str(820000 + n * 100 + m), parties=long) for m in range(20)],
                )
                for n in range(20)
            ]
        )
        result = self.board.overview(1, per_stage=20)
        self.assertLessEqual(len(responses.compact(result)), responses.BUDGET)
        shown = len(result["stages"][0]["cards"])
        self.assertLess(shown, 20)
        self.assertIn("note", result)
        self.assertEqual(result["stages"][0]["next"], {"stageId": "7000", "offset": shown})

    def test_an_answer_that_is_not_json_is_a_portal_error(self):
        self.board_answer = "<html>login</html>"
        with self.assertRaises(PortalError):
            self.board.overview(1)


class BoardToolTest(BoardCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(server, "client", self.client))

    def test_the_tool_reads_the_overview_or_one_stage_and_is_read_only(self):
        get_board = tool("advbox_get_board")
        overview = get_board(stepId=1, perStage=2, stagnant="only", customerId=5)
        TypeAdapter(AdvboxBoard).validate_python(overview, strict=True)
        self.assertEqual(self.posted[0][1]["display_stagnant"], "2")
        self.assertEqual(self.posted[0][1]["customer"], "5")
        self.board_answer = json.dumps(
            [column("7090", "1 - Atendimento", "60", [card(str(900000 + n)) for n in range(20)])]
        )
        one = get_board(stepId=1, stageId=7090, offset=20)
        self.assertEqual(one["next"], {"offset": 40})
        listed = {item.name: item for item in asyncio.run(server.create_server().list_tools())}
        self.assertTrue(listed["advbox_get_board"].annotations.read_only_hint)
        self.assertEqual(listed["advbox_get_board"].input_schema["required"], ["stepId"])
        self.assertNotIn("users_id", listed["advbox_get_board"].input_schema["properties"])


if __name__ == "__main__":
    unittest.main()
