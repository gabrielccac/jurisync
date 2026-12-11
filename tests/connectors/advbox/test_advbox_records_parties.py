"""Offline tests of the parties of a lawsuit in advbox_update_lawsuit (customerIds, contraryIds) against a fake session
that keeps the lawsuit's party lists and saves what the form sends."""

import asyncio
import os
import unittest
from unittest import mock

from mcp.server.mcpserver.exceptions import ToolError

from jurisync.connectors.advbox import server
from jurisync.connectors.advbox.client import AdvboxClient, UnconfirmedWriteError
from jurisync.core.errors import InputError, NotFound
from tests.connectors.advbox import samples
from tests.connectors.advbox.helpers import WRITE_ENV, fake_session, tool

CID, LID = samples.CUSTOMER_ID, samples.LAWSUIT_ID
OPPONENT, ANOTHER, GONE, OLD = "900002", "900003", "900004", "900005"
PEOPLE = {
    CID: "MARIA FICTICIA",
    OPPONENT: "JOSE FICTICIO",
    ANOTHER: "ANA FICTICIA",
    GONE: "RITA ARQUIVADA",
    OLD: "LUIZ FICTICIO",
}
PARTNER = '<option value="77478">PARCEIRO FICTICIO</option>'


def options(ids):
    return "".join(f'<option value="{item}" selected="selected">{PEOPLE[item]}</option>' for item in ids)


def lawsuit_page(customers, contrary, partner=False, **fields):
    page = samples.lawsuit_form(**fields)
    page = page.replace(
        f'<select multiple name="customer_list[]"><option value="{CID}" selected="selected">MARIA FICTICIA</option></select>',
        f'<select multiple name="customer_list[]">{options(customers)}</select>',
    )
    page = page.replace(
        '<select multiple name="contrary_list[]"></select>',
        f'<select multiple name="contrary_list[]">{options(contrary)}</select>',
    )
    return page.replace(PARTNER, PARTNER.replace("<option ", '<option selected="selected" ') if partner else PARTNER)


class PartiesCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, WRITE_ENV))
        self.session = fake_session(exclusive=True)
        self.customers, self.contrary, self.partner = [CID], [], False
        self.fields = {"folder": "PASTA FICTICIA", "notes": "Processo de teste"}
        self.archived = {GONE}
        self.saves = []
        self.apply = True
        self.session.get_html.side_effect = self.get_html
        self.session.get_json.side_effect = self.get_json
        self.session.post.side_effect = self.post
        self.client = AdvboxClient(session=self.session)

    def get_html(self, path):
        if path == f"/lawsuits/{LID}/edit":
            return lawsuit_page(self.customers, self.contrary, self.partner, **self.fields)
        person = path.split("/")[2] if path.startswith("/customers/") else ""
        if person in PEOPLE:
            return samples.customer_form(person, name=PEOPLE[person])
        raise RuntimeError(f"ADVBOX GET {path} failed (404)")

    def get_json(self, path):
        wanted = "archive=1" in path
        rows = [
            ["", f'<a href="customers/{item}/edit">{name}</a>', "", "", "09/12/2026"]
            for item, name in PEOPLE.items()
            if (item in self.archived) == wanted
        ]
        return {"data": rows, "iTotalDisplayRecords": len(rows)}

    def post(self, path, params=None):
        assert path == f"/lawsuits/{LID}", path
        self.saves.append(params)
        if self.apply:
            self.customers = list(params["customer_list[]"])
            self.contrary = list(params.get("contrary_list[]", []))
            self.fields = {key: params[key] for key in self.fields}
        return f'{{"url":"lawsuits/{LID}/edit"}}'


class SavingPartiesTest(PartiesCase):
    def test_an_opposing_party_is_added_and_the_rest_of_the_form_is_saved_as_it_was(self):
        self.partner = True
        result = self.client.update_lawsuit(LID, None, contrary_ids=[int(OPPONENT)])
        (body,) = self.saves
        self.assertEqual((body["customer_list[]"], body["contrary_list[]"]), ([CID], [OPPONENT]))
        self.assertEqual(body["account_list[]"], ["77478"])  # the sharing with a partner office stays as it was
        self.assertEqual(
            (body["_method"], body["steps_id"], body["stages_id"], body["users_id"]), ("PUT", "1", "7090", "216759")
        )
        for never in ("send_sms", "send_email"):
            self.assertNotIn(never, body)
        self.assertEqual(result["changed"], ["contraryParties"])
        self.assertEqual([party["id"] for party in result["lawsuit"]["contraryParties"]], [OPPONENT])

    def test_the_whole_client_list_is_replaced_in_the_order_given(self):
        result = self.client.update_lawsuit(LID, None, customer_ids=[int(OPPONENT), int(CID)])
        self.assertEqual(self.saves[0]["customer_list[]"], [OPPONENT, CID])
        self.assertEqual(result["changed"], ["customers"])
        self.assertNotIn("contrary_list[]", self.saves[0])  # not asked: still empty, as the form had it

    def test_an_empty_contrary_list_clears_it_and_a_party_can_move_to_the_other_side(self):
        self.customers, self.contrary = [CID, OPPONENT], [ANOTHER]
        result = self.client.update_lawsuit(LID, None, contrary_ids=[])
        self.assertEqual((self.saves[0]["contrary_list[]"], self.saves[0]["customer_list[]"]), ([], [CID, OPPONENT]))
        self.assertEqual(result["lawsuit"]["contraryParties"], [])
        self.client.update_lawsuit(LID, None, customer_ids=[int(CID)], contrary_ids=[int(OPPONENT)])
        self.assertEqual((self.customers, self.contrary), ([CID], [OPPONENT]))

    def test_fields_and_parties_are_saved_together(self):
        result = self.client.update_lawsuit(
            LID, {"folder": "OUTRA PASTA"}, contrary_ids=[int(OPPONENT)], customer_ids=[int(CID)]
        )
        self.assertEqual(self.saves[0]["folder"], "OUTRA PASTA")
        self.assertEqual(self.saves[0]["contrary_list[]"], [OPPONENT])
        self.assertEqual(result["changed"], ["contraryParties", "folder"])

    def test_lists_that_already_are_the_lawsuits_are_not_saved(self):
        self.customers, self.contrary = [CID, OPPONENT], [ANOTHER]
        result = self.client.update_lawsuit(
            LID, None, customer_ids=[int(OPPONENT), int(CID)], contrary_ids=[int(ANOTHER)]
        )
        self.assertEqual((result["unchanged"], result["changed"], self.saves), (True, [], []))
        dry = self.client.update_lawsuit(LID, None, contrary_ids=[int(ANOTHER)], dry_run=True)
        self.assertEqual((dry["unchanged"], dry["dryRun"]), (True, True))

    def test_only_the_list_that_differs_is_sent_with_the_fields(self):
        self.customers = [CID, OPPONENT]
        self.client.update_lawsuit(LID, {"notes": "x"}, customer_ids=[int(CID), int(OPPONENT)])
        self.assertEqual(self.saves[0]["customer_list[]"], [CID, OPPONENT])
        self.assertEqual(self.saves[0]["notes"], "x")

    def test_the_dry_run_names_the_people_and_sends_nothing(self):
        result = self.client.update_lawsuit(LID, None, contrary_ids=[int(OPPONENT)], dry_run=True)
        self.assertEqual(self.saves, [])
        self.assertEqual(result["fields"], ["contraryParties"])
        self.assertEqual(result["parties"], {"contraryParties": [{"id": OPPONENT, "name": PEOPLE[OPPONENT]}]})

    def test_an_edit_that_the_form_does_not_show_afterwards_is_not_confirmed(self):
        self.apply = False
        with self.assertRaisesRegex(UnconfirmedWriteError, "contraryParties"):
            self.client.update_lawsuit(LID, None, contrary_ids=[int(OPPONENT)])
        self.assertEqual(len(self.saves), 1)


class RefusedPartiesTest(PartiesCase):
    def refused(self, error, **parties):
        with self.assertRaises(error):
            self.client.update_lawsuit(LID, None, **parties)
        self.assertEqual(self.saves, [])

    def test_a_lawsuit_keeps_at_least_one_client_and_needs_something_to_change(self):
        self.refused(ValueError, customer_ids=[])
        self.refused(ValueError)

    def test_nobody_is_on_both_sides(self):
        self.refused(InputError, customer_ids=[int(CID)], contrary_ids=[int(CID)])
        self.refused(InputError, contrary_ids=[int(CID)])  # the current client would end up on both

    def test_the_people_must_exist_and_be_active(self):
        self.refused(NotFound, contrary_ids=[999])
        with self.assertRaisesRegex(InputError, "archived"):
            self.client.update_lawsuit(LID, None, contrary_ids=[int(GONE)])

    def test_a_person_already_on_the_lawsuit_is_not_checked_again(self):
        self.archived.add(OPPONENT)
        self.contrary = [OPPONENT]
        result = self.client.update_lawsuit(LID, {"notes": "x"}, contrary_ids=[int(OPPONENT)])
        self.assertEqual((result["changed"], self.saves[0]["contrary_list[]"]), (["notes"], [OPPONENT]))


class UpdateLawsuitToolTest(PartiesCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(server, "client", self.client))

    def test_the_parties_are_forwarded_and_the_old_call_shape_still_works(self):
        with mock.patch.object(self.client, "update_lawsuit", return_value={"changed": []}) as update:
            tool("advbox_update_lawsuit")(lawsuitId=LID, changes=server.LawsuitFields(folder="X"), dryRun=True)
            self.assertEqual(update.call_args.args, (LID, {"folder": "X"}))
            self.assertEqual(
                (update.call_args.kwargs["customer_ids"], update.call_args.kwargs["contrary_ids"]), (None, None)
            )
            tool("advbox_update_lawsuit")(lawsuitId=LID, customerIds=[1, 2], contraryIds=[], dryRun=True)
            self.assertEqual(update.call_args.args, (LID, {}))
            self.assertEqual(
                (update.call_args.kwargs["customer_ids"], update.call_args.kwargs["contrary_ids"]), ([1, 2], [])
            )

    def test_the_tool_saves_the_parties_end_to_end_and_the_schema_refuses_an_empty_client_list(self):
        answer = tool("advbox_update_lawsuit")(lawsuitId=LID, contraryIds=[int(OPPONENT)])
        self.assertEqual((answer["success"], answer["changed"]), (True, ["contraryParties"]))
        listed = {item.name: item for item in asyncio.run(server.create_server().list_tools())}
        schema = listed["advbox_update_lawsuit"].input_schema
        self.assertEqual(schema["required"], ["lawsuitId"])
        self.assertEqual(schema["properties"]["customerIds"]["anyOf"][0]["minItems"], 1)
        with self.assertRaises(ToolError):
            tool("advbox_update_lawsuit")(lawsuitId=LID)


if __name__ == "__main__":
    unittest.main()
