"""The new ADVBOX tools as an agent calls them: arguments in, the shared response shapes out (validated with
TypeAdapter against ``core/contracts.py``), the answer budget, paging and the write guards."""

import json
import os
import unittest
from unittest import mock

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import TypeAdapter

from jurisync.connectors.advbox import server
from jurisync.connectors.advbox.client import AdvboxClient
from jurisync.core import responses
from jurisync.core.contracts import (
    AdvboxAgendaEvent,
    AdvboxCustomer,
    AdvboxCustomerLawsuit,
    AdvboxFinancialOptions,
    AdvboxLastMovement,
    AdvboxLawsuit,
    AdvboxMovement,
    AdvboxSettingRecord,
    AdvboxTimelineItem,
    AdvboxTransaction,
    Listing,
)
from tests.connectors.advbox import samples
from tests.connectors.advbox.helpers import WRITE_ENV, fake_session, listed_tools, tool

CID, LID = samples.CUSTOMER_ID, samples.LAWSUIT_ID
LISTING = TypeAdapter(Listing[dict[str, object]])


def valid(shape, value):
    return TypeAdapter(shape).validate_python(value, strict=True)


def check_listing(answer, key):
    """The list envelope of the answer, with its rows moved under ``items`` as the shared contract names them."""
    LISTING.validate_python({**answer, "items": answer[key]}, strict=True)
    assert answer["returned"] == len(answer[key])
    return answer


class ToolCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, WRITE_ENV))
        self.session = fake_session(exclusive=True)
        self.pages = {}
        self.answers = {}
        self.session.get_html.side_effect = lambda path: self.pages[path]
        self.session.post.side_effect = lambda path, params=None: self.answers.get(path, "")
        self.client = AdvboxClient(session=self.session)
        self.enterContext(mock.patch.object(server, "client", self.client))


class ReadToolsTest(ToolCase):
    def test_get_customer_matches_the_contract_and_masks_the_cpf(self):
        self.pages[f"/customers/{CID}/edit"] = samples.customer_form()
        self.pages[f"/search/lawsuits/{CID}"] = samples.customer_lawsuits()
        answer = tool("advbox_get_customer")(customerId=CID)
        self.assertTrue(answer["success"])
        valid(AdvboxCustomer, answer["customer"])
        for row in answer["lawsuits"]:
            valid(AdvboxCustomerLawsuit, row)
        self.assertEqual(answer["customer"]["identification"], "123.***.***-09")
        self.assertNotIn("123.456.789-09", json.dumps(answer))

    def test_get_lawsuit_matches_the_contract(self):
        self.pages[f"/lawsuits/{LID}/edit"] = samples.lawsuit_form()
        answer = tool("advbox_get_lawsuit")(lawsuitId=LID)
        valid(AdvboxLawsuit, answer["lawsuit"])
        self.assertEqual(answer["lawsuit"]["subStage"], "1 - ATENDIMENTO")
        self.pages[f"/lawsuits/{LID}/edit"] = samples.lawsuit_form(complete=False)
        valid(
            AdvboxLawsuit, tool("advbox_get_lawsuit")(lawsuitId=LID)["lawsuit"]
        )  # a view-only form: nulls, same shape

    def test_movements_are_listed_by_origin_and_paged_with_an_offset(self):
        self.answers["/filter-movements"] = samples.MOVEMENTS_HTML
        answer = check_listing(tool("advbox_list_movements")(lawsuitId=LID), "movements")
        for row in answer["movements"]:
            valid(AdvboxMovement, row)
        self.assertEqual((answer["returned"], answer["total"], answer["next"]), (2, 2, None))
        manual = tool("advbox_list_movements")(lawsuitId=LID, origin="manual")
        self.assertEqual([item["movementId"] for item in manual["movements"]], ["3300001"])
        first = tool("advbox_list_movements")(lawsuitId=LID, limit=1)
        self.assertEqual((first["returned"], first["total"], first["next"]), (1, 2, {"offset": 1}))
        second = tool("advbox_list_movements")(lawsuitId=LID, limit=1, offset=1)
        self.assertEqual((second["movements"][0]["origin"], second["next"]), ("manual", None))

    def test_a_long_movement_text_is_cut_to_the_requested_size(self):
        self.answers["/filter-movements"] = samples.MOVEMENTS_HTML
        answer = tool("advbox_list_movements")(lawsuitId=LID, maxTextChars=10)
        self.assertEqual(answer["movements"][0]["text"], "Juntada de…")

    def test_history_filters_by_kind_and_status_and_matches_the_contract(self):
        self.answers[f"/lawsuits/history/{LID}"] = samples.HISTORY_HTML
        everything = check_listing(tool("advbox_get_lawsuit_history")(lawsuitId=LID), "items")
        for row in everything["items"]:
            valid(AdvboxTimelineItem, row)
        self.assertEqual(everything["total"], 7)
        pending = tool("advbox_get_lawsuit_history")(lawsuitId=LID, kinds=["task"], status="pending")
        self.assertEqual([item["id"] for item in pending["items"]], ["177000002"])
        done = tool("advbox_get_lawsuit_history")(lawsuitId=LID, kinds=["task"], status="completed")
        self.assertEqual([item["id"] for item in done["items"]], ["177000001"])
        self.session.post.assert_called_with(f"/lawsuits/history/{LID}", {"limit": "limit"})
        tool("advbox_get_lawsuit_history")(lawsuitId=LID, full=True)
        self.session.post.assert_called_with(f"/lawsuits/history/{LID}", {"limit": "unlimit"})

    def test_last_movements_cut_the_page_by_date_and_match_the_contract(self):
        row = [
            "[P] Maria Ficticia",
            '<a href="lawsuits/800001/edit" title="Previdenciário">Previdenciário</a>',
            '<a href="lawsuits/800001/edit">0000001-00.2026.8.17.0001</a>',
            "12/09/2024",
            '<a href="lawsuits/800001/edit?tab=movements" title="29/01/2025 - Juntada">x</a>',
            "29/01/2025",
        ]
        self.session.get_json.return_value = {"data": [row], "iTotalDisplayRecords": 40}
        answer = tool("advbox_list_last_movements")(captured="weekly", page=1, pageSize=1)
        check_listing(answer, "records")
        valid(AdvboxLastMovement, answer["records"][0])
        self.assertEqual((answer["total"], answer["next"]), (40, {"page": 2}))
        self.assertIn("captured=weekly", self.session.get_json.call_args.args[0])
        cut = tool("advbox_list_last_movements")(captured="weekly", dateFrom="2025-02-01")
        self.assertEqual(cut["records"], [])

    def test_agenda_is_paged_and_matches_the_contract(self):
        events = [{**samples.FULLCALENDAR[0], "id": number} for number in range(1, 6)]
        self.session.get_data.side_effect = lambda path: events if path.startswith("/fullcalendar") else {"count": 2}
        answer = check_listing(
            tool("advbox_list_agenda")(start="2026-12-30", end="2026-12-31", includeOverdue=True, limit=2), "events"
        )
        valid(AdvboxAgendaEvent, answer["events"][0])
        self.assertEqual((answer["total"], answer["overdueCount"], answer["next"]), (5, 2, {"offset": 2}))
        last = tool("advbox_list_agenda")(start="2026-12-30", end="2026-12-31", limit=2, offset=4)
        self.assertEqual((last["returned"], last["next"]), (1, None))
        self.assertNotIn("user=216759", self.session.get_data.call_args_list[0].args[0])
        tool("advbox_list_agenda")(start="2026-12-30", end="2026-12-31", responsible=216759)
        self.assertIn("user=216759", self.session.get_data.call_args.args[0])

    def test_settings_lists_and_the_financial_options_match_their_contracts(self):
        self.session.get_json.return_value = samples.settings_payload([samples.USER_ROW], total=75)
        answer = check_listing(tool("advbox_get_settings")(table="users", pageSize=1), "records")
        valid(AdvboxSettingRecord, {"id": answer["records"][0]["id"], "name": answer["records"][0]["name"]})
        self.assertEqual((answer["total"], answer["next"]), (75, {"page": 2}))
        self.pages["/transactions/create"] = samples.CREATE_TRANSACTION_FORM
        financial = tool("advbox_get_settings")(table="financial")
        valid(
            AdvboxFinancialOptions, {key: value for key, value in financial.items() if key not in ("success", "table")}
        )

    def test_get_transaction_matches_the_contract(self):
        self.pages[f"/transactions/{samples.TRANSACTION_ID}/edit"] = samples.TRANSACTION_FORM
        answer = tool("advbox_get_transaction")(transactionId=samples.TRANSACTION_ID)
        valid(AdvboxTransaction, answer["transaction"])

    def test_the_activity_text_is_cut_to_the_requested_size_and_says_so(self):
        self.pages["/posts/1/edit?autoread=0"] = (
            '<h1 class="task-title" style="x">TRF5 - Turma</h1><p class="description">' + "texto " * 50 + "</p>"
        )
        answer = tool("advbox_get_activity")(postId="1", maxTextChars=40)
        self.assertEqual(answer["title"], "TRF5 - Turma")
        self.assertEqual((len(answer["description"]), answer["truncated"]["shown"]), (40, 40))
        self.assertGreater(answer["truncated"]["total"], 40)
        self.assertNotIn("truncated", tool("advbox_get_activity")(postId="1"))


class TableAnswersTest(ToolCase):
    def row(self, number, text="x"):
        return [
            f'<a href="customers/{number}/edit">{text}</a>',
            f'<a href="lawsuits/{number}/edit">tipo</a>',
            f'<a href="lawsuits/{number}/edit">0000001-00.2026.8.17.0001</a>',
            "01/01/2026",
            "",
            "02/01/2026",
        ]

    def test_a_listing_keeps_its_old_keys_and_adds_the_envelope(self):
        self.session.get_json.return_value = {
            "data": [self.row(1), self.row(2)],
            "iTotalDisplayRecords": 130,
            "iTotalPage": "2",
        }
        answer = check_listing(tool("advbox_list_lawsuits")(pageSize=2), "records")
        self.assertEqual(
            {"records", "returned", "total", "next", "filteredTotal", "totalPages", "page", "pageSize"} - set(answer),
            set(),
        )
        self.assertEqual((answer["total"], answer["next"], answer["records"][0]["lawsuitId"]), (130, {"page": 2}, "1"))
        self.assertIn("links", answer["records"][0])
        last = tool("advbox_list_lawsuits")(page=65, pageSize=2)
        self.assertIsNone(last["next"])

    def test_filters_become_the_screens_query(self):
        self.session.get_json.return_value = {"data": [], "iTotalDisplayRecords": 0}
        tool("advbox_list_lawsuits")(captured="no_update_90", customerId="9", stages=[3], responsible=7, archived=True)
        path = self.session.get_json.call_args.args[0]
        for part in ("captured=no_update_90", "customer=9", "steps_id%5B%5D=3", "users_id%5B%5D=7", "archive=1"):
            self.assertIn(part, path)
        tool("advbox_list_customers")(kind="birthdays", state="PE", originIds=[4], archived=True, dateFrom="2026-01-01")
        path = self.session.get_json.call_args.args[0]
        for part in (
            "type=birthdays",
            "state=PE",
            "customer_origin_id%5B%5D=4",
            "archive=1",
            "date_from=01%2F01%2F2026",
        ):
            self.assertIn(part, path)

    def test_a_page_over_the_budget_loses_its_links_first_and_then_says_it_was_cut(self):
        big = "y" * 3000
        rows = [self.row(number, big) for number in range(40)]
        self.session.get_json.return_value = {"data": rows, "iTotalDisplayRecords": 400, "iTotalPage": "40"}
        answer = tool("advbox_list_lawsuits")(pageSize=40)
        self.assertLessEqual(len(responses.compact(answer)), responses.BUDGET)
        self.assertNotIn("links", answer["records"][0])
        self.assertLess(answer["returned"], 40)
        self.assertEqual(answer["truncated"]["total"], 40)
        self.assertIn("pageSize", answer["note"])
        self.assertIsNone(answer["next"])  # a cut page cannot be continued by page number

    def test_a_listing_refused_with_413_says_to_narrow_it(self):
        self.session.get_json.side_effect = RuntimeError("ADVBOX GET /content/lawsuits failed (413)")
        with self.assertRaises(ToolError) as caught:
            tool("advbox_list_lawsuits")()
        self.assertIn("[invalid_input]", str(caught.exception))
        self.assertIn("retryable=true", str(caught.exception))


class WriteToolsTest(ToolCase):
    def test_name_and_origin_are_arguments_not_fields(self):
        with self.assertRaises(ToolError) as caught:
            tool("advbox_create_customer")(
                name="Ana", originId="22", fields=server.CustomerFields(name="Outra"), dryRun=True
            )
        self.assertIn("as arguments", str(caught.exception))

    def test_a_customer_dry_run_goes_through_the_form_and_sends_nothing(self):
        self.pages["/customers/create"] = samples.customer_form(None)
        self.client.list_customers = mock.Mock(return_value={"records": []})
        answer = tool("advbox_create_customer")(
            name="Ana Ficticia",
            originId="22",
            fields=server.CustomerFields(email="ana@example.invalid", gender="F"),
            dryRun=True,
        )
        self.assertEqual((answer["success"], answer["dryRun"]), (True, True))
        self.assertEqual(answer["fields"], ["email", "gender", "name", "originId"])
        self.session.post.assert_not_called()

    def test_update_arguments_are_forwarded_as_only_the_fields_that_were_set(self):
        with mock.patch.object(self.client, "update_customer", return_value={"changed": []}) as update:
            tool("advbox_update_customer")(
                customerId=CID, changes=server.CustomerFields(notes="x", occupation=""), dryRun=True
            )
        self.assertEqual(update.call_args.args, (CID, {"notes": "x", "occupation": ""}))
        self.assertTrue(update.call_args.kwargs["dry_run"])
        with mock.patch.object(self.client, "update_lawsuit", return_value={"changed": []}) as update:
            tool("advbox_update_lawsuit")(
                lawsuitId=LID, changes=server.LawsuitFields(folder="X", closureDate=""), dryRun=True
            )
        self.assertEqual(update.call_args.args, (LID, {"folder": "X", "closureDate": ""}))

    def test_a_lawsuit_takes_its_classification_as_arguments(self):
        with self.assertRaises(ToolError):
            tool("advbox_create_lawsuit")(
                customerIds=[1], groupId=1, actionTypeId=1, stageId=1, subStageId=1,
                fields=server.LawsuitFields(groupId=2), dryRun=True,
            )  # fmt: skip
        with mock.patch.object(self.client, "create_lawsuit", return_value={"created": True}) as create:
            tool("advbox_create_lawsuit")(
                customerIds=[7], groupId=3, actionTypeId=4, stageId=1, subStageId=2,
                fields=server.LawsuitFields(folder="P"), contraryIds=[8], dryRun=True,
            )  # fmt: skip
        self.assertEqual(create.call_args.args, ({"folder": "P", "groupId": 3, "actionTypeId": 4}, [7]))
        self.assertEqual(
            {key: create.call_args.kwargs[key] for key in ("stage_id", "sub_stage_id", "contrary_ids", "dry_run")},
            {"stage_id": 1, "sub_stage_id": 2, "contrary_ids": [8], "dry_run": True},
        )

    def test_a_transaction_forwards_zero_as_no_link(self):
        with mock.patch.object(self.client, "create_transaction", return_value={"created": True}) as create:
            tool("advbox_create_transaction")(
                entryType="income",
                accountId=1,
                costCenterId=2,
                categoryId=3,
                amount="10.5",
                dueDate="2027-01-02",
                dryRun=True,
            )
        self.assertEqual((create.call_args.kwargs["customer_id"], create.call_args.kwargs["lawsuit_id"]), ("", ""))
        self.assertEqual(
            (create.call_args.kwargs["date_due"], create.call_args.kwargs["amount"]), ("2027-01-02", "10.5")
        )

    def test_the_write_tools_are_not_read_only_and_delete_is_destructive(self):
        annotations = {name: tool_object.annotations for name, tool_object in self.listed().items()}
        for name in (
            "advbox_create_customer", "advbox_update_customer", "advbox_create_lawsuit", "advbox_update_lawsuit",
            "advbox_create_movement", "advbox_delete_movement", "advbox_create_transaction",
        ):  # fmt: skip
            self.assertFalse(annotations[name].read_only_hint, name)
        for name in ("advbox_update_customer", "advbox_update_lawsuit", "advbox_delete_movement"):
            self.assertTrue(annotations[name].destructive_hint, name)
        for name in ("advbox_get_customer", "advbox_get_lawsuit", "advbox_get_settings", "advbox_list_agenda"):
            self.assertTrue(annotations[name].read_only_hint, name)

    def listed(self):
        import asyncio

        return {item.name: item for item in asyncio.run(server.create_server().list_tools())}

    def test_no_tool_offers_to_archive_or_delete_a_person_a_lawsuit_or_an_entry(self):
        names = self.listed()
        for forbidden in (
            "advbox_delete_customer",
            "advbox_delete_lawsuit",
            "advbox_delete_transaction",
            "advbox_archive_customer",
        ):
            self.assertNotIn(forbidden, names)


if __name__ == "__main__":
    unittest.main()


class CutAnswersTest(ToolCase):
    def test_the_history_says_when_the_screen_cut_its_tasks(self):
        self.answers[f"/lawsuits/history/{LID}"] = samples.HISTORY_HTML
        answer = tool("advbox_get_lawsuit_history")(lawsuitId=LID)
        self.assertTrue(answer["moreTasks"])
        self.assertIn("full=true", answer["note"])
        complete = samples.HISTORY_HTML.replace(
            '<li class="progress more hidden"><a href="x">Mostrar todas</a></li>', ""
        )
        self.answers[f"/lawsuits/history/{LID}"] = complete
        self.assertNotIn("moreTasks", tool("advbox_get_lawsuit_history")(lawsuitId=LID, full=True))

    def test_a_customer_with_a_huge_lawsuit_list_is_cut_and_says_so(self):
        self.pages[f"/customers/{CID}/edit"] = samples.customer_form()
        rows = tuple(
            (str(800000 + n), "Tipo " + "x" * 200, "Parte", f"{n:07d}-00.2026.8.17.0001", "9 dez 2026")
            for n in range(400)
        )
        self.pages[f"/search/lawsuits/{CID}"] = samples.customer_lawsuits(rows)
        answer = tool("advbox_get_customer")(customerId=CID)
        self.assertLessEqual(len(responses.compact(answer)), responses.BUDGET)
        self.assertLess(len(answer["lawsuits"]), 400)
        self.assertEqual(answer["truncated"]["total"], 400)

    def test_a_text_limit_of_zero_is_not_in_the_schema(self):
        import asyncio

        schemas = {item.name: item.input_schema for item in asyncio.run(server.create_server().list_tools())}
        self.assertEqual(schemas["advbox_list_movements"]["properties"]["maxTextChars"]["minimum"], 1)


class ToolSchemaTitles(unittest.TestCase):
    def test_no_argument_carries_the_title_pydantic_derives_from_its_name(self):
        for name, listed in listed_tools().items():
            schema = listed.input_schema
            with self.subTest(tool=name):
                self.assertNotIn("title", schema)
                self.assertFalse([key for key, field in schema.get("properties", {}).items() if "title" in field])
