"""Offline tests of the ADVBOX archive and restore (advbox_update_archive) against a fake session that remembers what
was archived. Every page is a short, invented copy of the structure ADVBOX's screens use."""

import asyncio
import json
import os
import unittest
from unittest import mock

from curl_cffi.requests.exceptions import Timeout
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import TypeAdapter

from jurisync.connectors.advbox import server
from jurisync.connectors.advbox.client import AdvboxClient, UnconfirmedWriteError
from jurisync.connectors.advbox.records import AdvboxRecords
from jurisync.core.contracts import AdvboxArchiveResult
from jurisync.core.errors import InputError, NotFound, PortalError, WritesDisabled
from tests.connectors.advbox import samples
from tests.connectors.advbox.helpers import WRITE_ENV, fake_session, tool

CID, LID = samples.CUSTOMER_ID, samples.LAWSUIT_ID
WID, TID = "5501", "6601"


def lawsuit_page(archived, lawsuit_id=LID, *, buttons=True):
    """The lawsuit popup: the trash button is hidden once the lawsuit is archived, the restore button when it is not."""
    hidden = {"delete": " hidden" if archived else "", "active": "" if archived else " hidden"}
    toggles = "".join(
        f'<button type="button" class="toggle {name}{hide}" data-q="x" data-page="lawsuits/{lawsuit_id}" '
        f'data-id="{lawsuit_id}" title="x"></button>'
        for name, hide in hidden.items()
    )
    return samples.lawsuit_form(lawsuit_id) + (toggles if buttons else "")


def library_page(ids):
    return "".join(
        f'<li class="item"><a href="document?documents[]={item}" class="item-preview" title="MODELO FICTICIO" '
        f'data-id="{item}"></a></li>'
        for item in ids
    )


class ArchiveCase(unittest.TestCase):
    """The office's records: ``archived`` holds the (kind, id) the fake has in the trash."""

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, WRITE_ENV))
        self.session = fake_session(exclusive=True)
        self.archived = set()
        self.sent = []
        self.answer = json.dumps({"status": "OK", "event": "x", "target": "y"})
        self.session.get_html.side_effect = self.get_html
        self.session.get_json.side_effect = self.get_json
        self.session.post.side_effect = self.post
        self.session.delete.side_effect = self.delete
        self.client = AdvboxClient(session=self.session)
        self.records = AdvboxRecords(self.client)

    def get_html(self, path):
        if path == f"/lawsuits/{LID}/edit":
            return lawsuit_page(("lawsuit", LID) in self.archived)
        if path == f"/customers/{CID}/edit":
            return samples.customer_form(CID)
        if path == f"/documents/{TID}/edit":
            return '<form class="document" action="documents/6601"><input name="name" value="MODELO FICTICIO"></form>'
        raise RuntimeError(f"ADVBOX GET {path} failed (404)")

    def get_json(self, path):
        if path.startswith("/content/customers"):
            listed = (("customer", CID) in self.archived) == ("archive=1" in path)
            rows = [["", f'<a href="customers/{CID}/edit">MARIA FICTICIA</a>', "", "", "09/12/2026"]] if listed else []
            return {"data": rows, "iTotalDisplayRecords": len(rows)}
        assert path.startswith("/content/workflow"), path
        listed = (("workflow", WID) in self.archived) == ("report=inactive" in path)
        rows = [[f'<a href="workflows/{WID}/edit" class="link popup">FLUXO FICTICIO</a>', "2", "", "09/12/2026"]]
        return {"data": rows if listed else [], "iTotalDisplayRecords": 1 if listed else 0}

    def post(self, path, params=None):
        assert path == "/library" and params["type"] == "deleted", (path, params)
        return library_page([TID] if ("template", TID) in self.archived else [])

    def delete(self, path, params=None):
        self.sent.append((path, params))
        kind = {"customers": "customer", "lawsuits": "lawsuit", "workflows": "workflow", "documents": "template"}[
            path.split("/")[1]
        ]
        key = (kind, path.rsplit("/", 1)[1])
        if params["action"] == "arquivar":
            self.archived.add(key)
        else:
            self.archived.discard(key)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class ArchiveFlowTest(ArchiveCase):
    def test_a_lawsuit_is_archived_once_with_the_fixed_action_and_confirmed_by_reading_it_again(self):
        result = self.records.archive("lawsuit", LID, True)
        self.assertEqual(self.sent, [(f"/lawsuits/{LID}", {"action": "arquivar"})])
        self.assertEqual((result["changed"], result["state"], result["confirmedBy"]), (True, "archived", "read again"))
        self.assertEqual(result["label"], "PASTA FICTICIA")

    def test_asking_for_the_state_it_already_has_sends_nothing(self):
        self.assertFalse(self.records.archive("lawsuit", LID, False)["changed"])
        self.archived.add(("lawsuit", LID))
        self.assertFalse(self.records.archive("lawsuit", LID, True)["changed"])
        self.assertEqual(self.sent, [])

    def test_restoring_sends_desarquivar_and_every_kind_goes_to_its_route(self):
        for kind, record_id, route in (
            ("customer", CID, "customers"),
            ("lawsuit", LID, "lawsuits"),
            ("workflow", WID, "workflows"),
            ("template", TID, "documents"),
        ):
            with self.subTest(kind=kind):
                self.archived.add((kind, record_id))
                self.sent.clear()
                result = self.records.archive(kind, record_id, False)
                self.assertEqual(self.sent, [(f"/{route}/{record_id}", {"action": "desarquivar"})])
                self.assertEqual((result["changed"], result["state"]), (True, "active"))

    def test_archiving_a_person_a_workflow_and_a_template_is_read_from_their_own_lists(self):
        for kind, record_id, label in (
            ("customer", CID, "MARIA FICTICIA"),
            ("workflow", WID, "FLUXO FICTICIO"),
            ("template", TID, "MODELO FICTICIO"),
        ):
            with self.subTest(kind=kind):
                result = self.records.archive(kind, record_id, True)
                self.assertEqual((result["changed"], result["state"], result["label"]), (True, "archived", label))

    def test_the_dry_run_sends_nothing_and_says_what_archiving_does(self):
        for kind, record_id in (("customer", CID), ("lawsuit", LID), ("workflow", WID), ("template", TID)):
            with self.subTest(kind=kind):
                result = self.records.archive(kind, record_id, True, dry_run=True)
                self.assertEqual((result["dryRun"], result["changed"], result["action"]), (True, True, "arquivar"))
                self.assertIn("note", result)
        self.assertEqual(self.sent, [])
        self.assertNotIn("note", self.records.archive("lawsuit", LID, False, dry_run=True))

    def test_a_record_that_does_not_exist_is_not_found(self):
        with self.assertRaises(NotFound):
            self.records.archive("template", "1", True)
        with self.assertRaises(NotFound):
            self.records.archive("workflow", "1", True)
        self.assertEqual(self.sent, [])

    def test_an_unknown_kind_is_refused(self):
        with self.assertRaises(InputError):
            self.records.archive("transaction", "1", True)


class ArchiveRefusalTest(ArchiveCase):
    def test_a_lawsuit_with_linked_items_is_refused_with_adviboxs_message(self):
        self.answer = json.dumps({"status": "has_items", "message": "O processo possui <b>3 tarefas</b> pendentes."})
        with self.assertRaisesRegex(PortalError, "3 tarefas pendentes"):
            self.records.archive("lawsuit", LID, True)

    def test_a_refusal_for_lack_of_permission_is_explained(self):
        self.answer = RuntimeError("ADVBOX DELETE /lawsuits/800001 failed (402)")
        with self.assertRaisesRegex(PortalError, "no permission"):
            self.records.archive("lawsuit", LID, True)

    def test_an_answer_that_changed_nothing_is_not_confirmed(self):
        self.session.delete.side_effect = lambda path, params=None: self.sent.append((path, params)) or "{}"
        with self.assertRaisesRegex(UnconfirmedWriteError, "still active"):
            self.records.archive("lawsuit", LID, True)
        self.assertEqual(len(self.sent), 1)  # never replayed

    def test_no_answer_but_archived_afterwards_counts_as_done(self):
        self.answer = Timeout("no answer")
        result = self.records.archive("lawsuit", LID, True)
        self.assertEqual((result["changed"], result["state"]), (True, "archived"))

    def test_a_server_error_that_left_the_state_alone_is_reported_as_unconfirmed(self):
        self.session.delete.side_effect = RuntimeError("ADVBOX DELETE /lawsuits/800001 failed (503)")
        with self.assertRaisesRegex(UnconfirmedWriteError, "NOT confirmed"):
            self.records.archive("lawsuit", LID, True)

    def test_a_lawsuit_page_that_cannot_be_read_afterwards_is_not_confirmed(self):
        pages = [lawsuit_page(False), RuntimeError("ADVBOX GET failed (500)")]
        self.session.get_html.side_effect = lambda path: pages.pop(0) if len(pages) > 1 else pages[0]
        with self.assertRaisesRegex(UnconfirmedWriteError, "NOT confirmed"):
            self.records.archive("lawsuit", LID, True)

    def test_a_user_without_the_buttons_cannot_archive(self):
        self.session.get_html.side_effect = lambda path: lawsuit_page(False, buttons=False)
        with self.assertRaisesRegex(PortalError, "no trash/restore button"):
            self.records.archive("lawsuit", LID, True)
        self.assertEqual(self.sent, [])

    def test_writes_must_be_allowed_unless_it_is_a_dry_run(self):
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}):
            with self.assertRaises(WritesDisabled):
                self.records.archive("lawsuit", LID, True)
            self.assertTrue(self.records.archive("lawsuit", LID, True, dry_run=True)["dryRun"])
        self.assertEqual(self.sent, [])


class ArchiveToolTest(ArchiveCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(server, "client", self.client))

    def test_the_tool_takes_a_flag_never_the_raw_action(self):
        listed = {item.name: item for item in asyncio.run(server.create_server().list_tools())}
        archive = listed["advbox_update_archive"]
        self.assertEqual(set(archive.input_schema["properties"]), {"kind", "id", "archived", "dryRun"})
        self.assertEqual(set(archive.input_schema["required"]), {"kind", "id", "archived"})
        self.assertEqual(
            archive.input_schema["properties"]["kind"]["enum"], ["customer", "lawsuit", "workflow", "template"]
        )
        self.assertTrue(archive.annotations.destructive_hint and archive.annotations.idempotent_hint)
        self.assertFalse(archive.annotations.read_only_hint)

    def test_the_answer_matches_the_contract_and_the_flag_picks_the_action(self):
        answer = tool("advbox_update_archive")(kind="lawsuit", id=LID, archived=True)
        TypeAdapter(AdvboxArchiveResult).validate_python(answer, strict=True)
        self.assertEqual(self.sent, [(f"/lawsuits/{LID}", {"action": "arquivar"})])
        tool("advbox_update_archive")(kind="lawsuit", id=LID, archived=False)
        self.assertEqual(self.sent[-1][1], {"action": "desarquivar"})
        dry = tool("advbox_update_archive")(kind="customer", id=CID, archived=True, dryRun=True)
        TypeAdapter(AdvboxArchiveResult).validate_python(dry, strict=True)

    def test_a_refusal_reaches_the_agent_as_a_tool_error(self):
        self.answer = json.dumps({"status": "has_items", "message": "tem itens"})
        with self.assertRaises(ToolError):
            tool("advbox_update_archive")(kind="lawsuit", id=LID, archived=True)


if __name__ == "__main__":
    unittest.main()
