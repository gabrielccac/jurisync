"""Offline tests for renaming, moving and deleting files and folders of a customer's ADVBOX cloud, and the upload
into the root of the cloud.

The fake answers like the recorded routes (invented names and ids): ``POST /file/search`` lists the file manager,
``/file/rename`` regrows a file's ``_nnnn`` suffix, ``/file/move`` moves a file, ``/s3`` with ``_method=DELETE``
removes a file or an empty folder (a folder with files answers 404 and deletes nothing).
"""

import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qsl

from curl_cffi.requests.exceptions import Timeout

from jurisync.connectors.advbox import server
from jurisync.connectors.advbox.client import AdvboxClient, UnconfirmedWriteError
from jurisync.connectors.advbox.documents import AdvboxDocuments, file_name
from jurisync.connectors.advbox.parsers import parse_file_tree
from tests.connectors.advbox.helpers import listed_tools, tool

CUSTOMER = "10000001"
SYSTEM = "Anexado em tarefas"


def folder_item(name, count=0):
    hide = " hide-upload" if name == SYSTEM else ""
    return (
        f'<li class="queue sync completed"> <a href="javascript: void(0);" class="item folder open-folder{hide}" '
        f'data-path="{name}"> <div class="info"> <p class="name">{name}</p> '
        f'<div class="open-rename-file"><input data-type="folder" data-item="{name}" data-customer="{CUSTOMER}" '
        f'name="name" type="text" value="{name}"></div> <p class="datetime">{count} itens &bull; 0 B</p> </div> '
        "</a> </li>"
    )


def file_item(file_id, name, links=0, post=None):
    href = f"posts-file/{post}/{name}?f={file_id}" if post else f"files/20000002/{name}?f={file_id}"
    return (
        f'<li class="queue sync completed"> <a href="{href}" class="item open-new-page" target="_blank"> '
        f'<div class="info"> <p class="name">{name}</p> <div class="open-rename-file"><input maxlength="140" '
        f'data-type="file" data-item="{file_id}" data-customer="" name="name" type="text" value="{name}"></div> '
        '<p class="datetime">9 Dez 26 &bull; 44 bytes</p> </div> </a> <div class="icon-main"> <ul class="options"> '
        f'<li><a class="open-new-page" href="{href}" target="_blank">Abrir</a></li> '
        f'<li><a class="warning delete-file customer-list" href="javascript: void(0);" data-links="{links}" '
        f'data-item="{file_id}" data-file="x">Excluir</a></li> </ul> </div> </li>'
    )


class FakeCloud:
    """One customer's cloud: flat folders ('' is the root) holding files {id: (name, links, post)}."""

    def __init__(self):
        self.folders = {SYSTEM: {}, "Docs": {}, "Compartilhados": {}}
        self.root = {}
        self.files = {"60000001": ("contrato_1111.txt", 0, None), "60000002": ("laudo_2222.txt", 2, None)}
        self.where = {"60000001": "", "60000002": "Docs"}
        self.files["60000003"] = ("anexo_3333.pdf", 0, "70000001")
        self.where["60000003"] = SYSTEM
        self.calls = []
        self.held = 0
        self.lose_answer = False  # the write is applied and the answer is lost
        self.drop_write = False  # the write is not applied and the answer is lost
        self.ignore_write = False  # ADVBOX answers 200 and changes nothing
        self.failure = None
        self.throttled = 0  # searches answered with 413 before one is served
        self.lag_counts = False  # the folders' item counters show 0

    def using(self, handler):
        return handler(self)

    @contextlib.contextmanager
    def exclusive(self):
        self.held += 1
        try:
            yield self
        finally:
            self.held -= 1

    def with_csrf(self, build):
        return build("csrf-placeholder")

    def in_folder(self, folder):
        return {file_id: entry for file_id, entry in self.files.items() if self.where[file_id] == folder}

    def post_form(self, path, body, retry_429=False):
        assert path == "/file/search"
        if self.throttled:
            self.throttled -= 1
            raise RuntimeError("ADVBOX POST /file/search failed (413): Aguarde alguns segundos")
        current = dict(parse_qsl(body, keep_blank_values=True))["path_filter"]
        self.calls.append(("search", current, self.held))
        items = (
            []
            if current
            else [folder_item(name, 0 if self.lag_counts else len(self.in_folder(name))) for name in self.folders]
        )
        items += [file_item(file_id, *entry) for file_id, entry in self.in_folder(current).items()]
        return "\n".join(items)

    def post(self, path, params):
        self.calls.append((path, dict(params), self.held))
        if self.failure:
            raise self.failure
        if self.drop_write:
            raise Timeout("no answer")
        answer = self.apply(path, params) if not self.ignore_write else ""
        if self.lose_answer:
            raise Timeout("no answer")
        return answer

    def apply(self, path, params):
        if path == "/file/rename" and params["type"] == "file":
            name, _, extension = self.files[params["id"]][0].rpartition(".")
            _, links, post = self.files[params["id"]]
            self.files[params["id"]] = (f"{params['name']}_4444.{extension}", links, post)
            return json.dumps({"target": "file", "name": params["name"], "rename": True})
        if path == "/file/rename":
            if params["name"] in self.folders:
                return json.dumps({"error": True, "target": "folder"})
            self.folders = {params["name"] if key == params["id"] else key: {} for key in self.folders}
            for file_id, folder in self.where.items():
                if folder == params["id"]:
                    self.where[file_id] = params["name"]
            return json.dumps({"error": False, "target": "folder"})
        if path == "/file/move":
            self.where[params["id"]] = params["path"]
            return ""
        assert (path, params["_method"]) == ("/s3", "DELETE")
        if params["type"] == "file":
            self.files.pop(params["id"])
            self.where.pop(params["id"])
            return ""
        if self.in_folder(params["id"]):
            raise RuntimeError("ADVBOX POST /s3 failed (404)")
        self.folders.pop(params["id"])
        return ""

    def post_multipart(self, path, fields):
        self.calls.append(("upload", fields["path_filter"], self.held))
        file_id = str(60000100 + len(self.files))
        stem, _, extension = fields["file[]"]["filename"].rpartition(".")
        self.files[file_id] = (f"{stem}_5555.{extension}", 0, None)
        self.where[file_id] = fields["path_filter"]
        return file_item(file_id, self.files[file_id][0])

    def writes(self):
        return [call for call in self.calls if call[0] not in ("search",)]


class CloudCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "true"}))
        self.cloud = FakeCloud()
        self.documents = AdvboxDocuments(AdvboxClient(session=self.cloud))


class Parser(unittest.TestCase):
    def test_linked_lawsuits_come_from_the_delete_option(self):
        tree = parse_file_tree(file_item("60000001", "a_1.txt", links=3) + file_item("60000002", "b_1.txt", links=0))
        self.assertEqual([file["linkedLawsuits"] for file in tree["files"]], [3, 0])

    def test_a_row_without_the_count_has_no_key(self):
        html = file_item("60000001", "a_1.txt").replace(' data-links="0"', "")
        (file,) = parse_file_tree(html)["files"]
        self.assertNotIn("linkedLawsuits", file)
        self.assertEqual((file["fileId"], file["name"]), ("60000001", "a_1.txt"))


class RenameFile(CloudCase):
    def test_a_file_is_renamed_and_the_new_name_is_read_from_the_listing(self):
        result = self.documents.rename_file(CUSTOMER, "60000001", "Contrato assinado")
        self.assertEqual(result["previousName"], "contrato_1111.txt")
        self.assertEqual(
            result["file"],
            {"fileId": "60000001", "name": "Contrato assinado_4444.txt", "folder": "", "linkedLawsuits": 0},
        )
        (write,) = self.cloud.writes()
        self.assertEqual(
            write, ("/file/rename", {"name": "Contrato assinado", "id": "60000001", "type": "file", "customer": ""}, 1)
        )
        self.assertEqual(self.cloud.held, 0)

    def test_a_typed_extension_is_dropped_because_advbox_keeps_the_current_one(self):
        self.documents.rename_file(CUSTOMER, "60000001", "Novo nome.TXT")
        self.assertEqual(self.cloud.writes()[0][1]["name"], "Novo nome")

    def test_names_are_checked_before_any_request(self):
        for bad in ("", "a/b", "a\\b", "a..b", "a\x00b", "x" * 141, ".txt"):
            with self.subTest(name=bad), self.assertRaises(ValueError):
                file_name(bad, "contrato_1111.txt")
        with self.assertRaises(ValueError):
            self.documents.rename_file(CUSTOMER, "60000001", "../fora")
        self.assertEqual(self.cloud.writes(), [])

    def test_dry_run_reads_and_sends_nothing_even_without_the_write_gate(self):
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}):
            result = self.documents.rename_file(CUSTOMER, "60000001", "Novo", dry_run=True)
            with self.assertRaises(PermissionError):
                self.documents.rename_file(CUSTOMER, "60000001", "Novo")
        self.assertEqual(result["request"]["form"]["name"], "Novo")
        self.assertEqual(self.cloud.writes(), [])

    def test_a_missing_file_and_a_task_attachment_are_refused_without_a_write(self):
        with self.assertRaisesRegex(LookupError, "não está na nuvem"):
            self.documents.rename_file(CUSTOMER, "99999999", "Novo")
        with self.assertRaisesRegex(ValueError, "anexo de tarefa"):
            self.documents.rename_file(CUSTOMER, "60000003", "Novo")
        with self.assertRaises(ValueError):
            self.documents.rename_file(CUSTOMER, "contrato", "Novo")
        self.assertEqual(self.cloud.writes(), [])

    def test_a_lost_answer_is_settled_by_the_listing_and_never_replayed(self):
        self.cloud.lose_answer = True
        result = self.documents.rename_file(CUSTOMER, "60000001", "Novo")
        self.assertEqual(result["file"]["name"], "Novo_4444.txt")
        self.assertEqual(len(self.cloud.writes()), 1)

    def test_a_lost_answer_of_a_write_that_did_not_happen_is_unconfirmed(self):
        self.cloud.drop_write = True
        with self.assertRaisesRegex(UnconfirmedWriteError, "did not answer.*NOT confirmed"):
            self.documents.rename_file(CUSTOMER, "60000001", "Novo")
        self.assertEqual(len(self.cloud.writes()), 1)

    def test_an_answer_that_changed_nothing_is_not_reported_as_done(self):
        self.cloud.ignore_write = True
        with self.assertRaisesRegex(UnconfirmedWriteError, "answered.*NOT confirmed"):
            self.documents.rename_file(CUSTOMER, "60000001", "Novo")

    def test_a_refusal_is_not_replayed(self):
        self.cloud.failure = RuntimeError("ADVBOX POST /file/rename failed (422): invalid")
        with self.assertRaisesRegex(ValueError, "Nothing was saved"):
            self.documents.rename_file(CUSTOMER, "60000001", "Novo")
        self.assertEqual(len(self.cloud.writes()), 1)


class RenameFolder(CloudCase):
    def test_a_folder_is_renamed_and_its_files_go_along(self):
        result = self.documents.rename_folder(CUSTOMER, "docs", "Provas")
        self.assertEqual((result["previousName"], result["folder"]["path"]), ("Docs", "Provas"))
        self.assertEqual(
            self.cloud.writes()[0][:2],
            ("/file/rename", {"name": "Provas", "id": "Docs", "type": "folder", "customer": CUSTOMER}),
        )
        self.assertEqual(self.cloud.where["60000002"], "Provas")

    def test_a_name_in_use_is_refused_before_sending(self):
        with self.assertRaisesRegex(ValueError, "Já existe uma pasta"):
            self.documents.rename_folder(CUSTOMER, "Docs", "compartilhados")
        with self.assertRaisesRegex(ValueError, "Já existe uma pasta"):
            self.documents.rename_folder(CUSTOMER, "Docs", f"{SYSTEM}")
        self.assertEqual(self.cloud.writes(), [])

    def test_the_answer_error_flag_is_reported(self):
        self.cloud.folders["Outra"] = {}  # ADVBOX knows the name, although the listing check did not see it
        find = self.documents.find_folder
        listed = lambda customer, path: None if path == "Outra" else find(customer, path)  # noqa: E731
        with mock.patch.object(self.documents, "find_folder", side_effect=listed):
            with self.assertRaisesRegex(RuntimeError, "refused the rename of folder Docs"):
                self.documents.rename_folder(CUSTOMER, "Docs", "Outra")

    def test_system_and_shared_folders_and_bad_names_are_refused(self):
        for name in (SYSTEM, "Compartilhados", "", "Inexistente"):
            with self.subTest(folder=name), self.assertRaises((ValueError, LookupError)):
                self.documents.rename_folder(CUSTOMER, name, "Novo")
        for bad in ("", "a/b", "x" * 41, ".."):
            with self.subTest(name=bad), self.assertRaises(ValueError):
                self.documents.rename_folder(CUSTOMER, "Docs", bad)
        self.assertEqual(self.cloud.writes(), [])

    def test_dry_run_sends_nothing(self):
        result = self.documents.rename_folder(CUSTOMER, "Docs", "Provas", dry_run=True)
        self.assertEqual(result["request"]["form"]["id"], "Docs")
        self.assertEqual(self.cloud.writes(), [])


class MoveFile(CloudCase):
    def test_a_file_goes_from_a_folder_to_the_root_and_back(self):
        to_root = self.documents.move_file(CUSTOMER, "60000002", "")
        self.assertEqual((to_root["from"], to_root["file"]["folder"]), ("Docs", ""))
        back = self.documents.move_file(CUSTOMER, "60000002", "docs")
        self.assertEqual((back["from"], back["file"]["folder"]), ("", "Docs"))
        self.assertEqual(
            [call[1] for call in self.cloud.writes()],
            [{"id": "60000002", "path": ""}, {"id": "60000002", "path": "Docs"}],
        )

    def test_the_partner_folder_is_refused_without_any_request(self):
        for destination in ("Compartilhados", "compartilhados", "/Compartilhados/"):
            with self.subTest(destination=destination), self.assertRaisesRegex(ValueError, "Compartilhados"):
                self.documents.move_file(CUSTOMER, "60000001", destination)
        self.assertEqual(self.cloud.calls, [])

    def test_other_bad_destinations_are_refused_before_sending(self):
        with self.assertRaisesRegex(LookupError, "não existe"):
            self.documents.move_file(CUSTOMER, "60000001", "Inexistente")
        with self.assertRaisesRegex(ValueError, "do sistema"):
            self.documents.move_file(CUSTOMER, "60000001", SYSTEM)
        with self.assertRaisesRegex(ValueError, "já está em"):
            self.documents.move_file(CUSTOMER, "60000001", "")
        with self.assertRaises(ValueError):
            self.documents.move_file(CUSTOMER, "60000001", "Docs/../Outra")
        with self.assertRaisesRegex(ValueError, "anexo de tarefa"):
            self.documents.move_file(CUSTOMER, "60000003", "Docs")
        self.assertEqual(self.cloud.writes(), [])

    def test_an_unconfirmed_move_says_so(self):
        self.cloud.ignore_write = True
        with self.assertRaisesRegex(UnconfirmedWriteError, "move of file 60000001 is NOT confirmed"):
            self.documents.move_file(CUSTOMER, "60000001", "Docs")

    def test_dry_run_sends_nothing(self):
        result = self.documents.move_file(CUSTOMER, "60000001", "Docs", dry_run=True)
        self.assertEqual(result["request"]["form"], {"id": "60000001", "path": "Docs"})
        self.assertEqual(self.cloud.writes(), [])


class DeleteFile(CloudCase):
    def test_a_file_is_deleted_and_confirmed_by_the_listing(self):
        result = self.documents.delete_file(CUSTOMER, "60000001")
        self.assertEqual(result["file"]["name"], "contrato_1111.txt")
        self.assertNotIn("60000001", self.cloud.files)
        self.assertEqual(
            self.cloud.writes(),
            [("/s3", {"id": "60000001", "type": "file", "customer": "", "_method": "DELETE"}, 1)],
        )

    def test_a_file_linked_to_lawsuits_is_not_deleted_not_even_by_a_dry_run(self):
        for dry_run in (True, False):
            with self.assertRaisesRegex(ValueError, "2 processo"):
                self.documents.delete_file(CUSTOMER, "60000002", dry_run=dry_run)
        self.assertIn("60000002", self.cloud.files)
        self.assertEqual(self.cloud.writes(), [])
        self.assertEqual(self.documents.delete_file(CUSTOMER, "60000001", dry_run=True)["file"]["linkedLawsuits"], 0)

    def test_a_task_attachment_or_unknown_file_is_not_deleted(self):
        with self.assertRaisesRegex(ValueError, "anexo de tarefa"):
            self.documents.delete_file(CUSTOMER, "60000003")
        with self.assertRaises(LookupError):
            self.documents.delete_file(CUSTOMER, "99999999")
        self.assertEqual(self.cloud.writes(), [])

    def test_an_answer_with_the_file_still_listed_is_not_confirmed(self):
        self.cloud.ignore_write = True
        with self.assertRaisesRegex(UnconfirmedWriteError, "NOT confirmed"):
            self.documents.delete_file(CUSTOMER, "60000001")


class DeleteFolder(CloudCase):
    def test_a_folder_with_files_is_refused_without_a_request(self):
        with self.assertRaisesRegex(ValueError, "esvazie a pasta"):
            self.documents.delete_folder(CUSTOMER, "Docs")
        self.assertEqual(self.cloud.writes(), [])

    def test_an_empty_folder_is_deleted(self):
        self.cloud.files["60000002"] = ("laudo_2222.txt", 0, None)  # the same file, not linked to a lawsuit
        self.documents.delete_file(CUSTOMER, "60000002")
        result = self.documents.delete_folder(CUSTOMER, "docs")
        self.assertTrue(result["deleted"])
        self.assertNotIn("Docs", self.cloud.folders)
        self.assertEqual(
            self.cloud.writes()[-1][:2],
            ("/s3", {"id": "Docs", "type": "folder", "customer": CUSTOMER, "_method": "DELETE"}),
        )

    def test_a_folder_counter_that_lags_does_not_hide_the_files(self):
        self.cloud.lag_counts = True
        with self.assertRaisesRegex(ValueError, "tem 1 item"):
            self.documents.delete_folder(CUSTOMER, "Docs")
        self.assertEqual(self.cloud.writes(), [])

    def test_a_throttled_search_is_read_again_after_a_pause(self):
        self.cloud.throttled = 2
        with mock.patch("jurisync.connectors.advbox.documents.time.sleep") as sleep:
            listed = self.documents.list_customer_files(CUSTOMER)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [3, 6])
        self.assertIn("Docs", [folder["path"] for folder in listed["folders"]])
        self.cloud.throttled = 3
        with mock.patch("jurisync.connectors.advbox.documents.time.sleep"), self.assertRaisesRegex(RuntimeError, "413"):
            self.documents.list_customer_files(CUSTOMER)

    def test_system_and_shared_folders_are_refused(self):
        for name in (SYSTEM, "Compartilhados"):
            with self.subTest(folder=name), self.assertRaises(ValueError):
                self.documents.delete_folder(CUSTOMER, name)
        self.assertEqual(self.cloud.writes(), [])

    def test_dry_run_shows_the_request(self):
        self.cloud.folders["Vazia"] = {}
        result = self.documents.delete_folder(CUSTOMER, "Vazia", dry_run=True)
        self.assertEqual(result["request"]["form"]["type"], "folder")
        self.assertIn("Vazia", self.cloud.folders)


class UploadIntoTheRoot(CloudCase):
    def test_an_empty_folder_uploads_into_the_root(self):
        file = {"filename": "Petição.txt", "bytes": b"texto ficticio", "contentType": "text/plain"}
        result = self.documents.upload_files(CUSTOMER, "", [file])
        (entry,) = result["files"]
        self.assertEqual((result["folder"], entry["storedName"], entry["listed"]), ("", "Petição_5555.txt", True))
        self.assertEqual(self.cloud.writes(), [("upload", "", 1)])

    def test_dry_run_targets_the_root(self):
        file = {"filename": "a.csv", "bytes": b"x", "contentType": "text/csv"}
        result = self.documents.upload_files(CUSTOMER, "", [file], dry_run=True)
        self.assertEqual(result["request"]["multipart"]["path_filter"], "")
        self.assertEqual(self.cloud.writes(), [])

    def test_a_type_advbox_refuses_never_reaches_it(self):
        for name in ("virus.exe", "cert.pfx", "x.pjc", "semextensao", "ARQUIVO.EXE"):
            file = {"filename": name, "bytes": b"x", "contentType": "application/octet-stream"}
            for dry_run in (True, False):
                with self.subTest(name=name, dry=dry_run), self.assertRaisesRegex(ValueError, "não aceita"):
                    self.documents.upload_files(CUSTOMER, "", [file], dry_run=dry_run)
        self.assertEqual(self.cloud.calls, [])

    def test_the_types_of_the_advbox_list_are_taken(self):
        for name in ("a.GIF", "a.bmp", "a.ods", "a.odp", "a.csv", "a.zip", "a.msg", "a.mp4", "a.wma", "a.avi"):
            file = {"filename": name, "bytes": b"x", "contentType": "application/octet-stream"}
            self.assertTrue(self.documents.upload_files(CUSTOMER, "", [file], dry_run=True)["dryRun"])


class Tools(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder)
        self.enterContext(
            mock.patch.dict(os.environ, {"JURISYNC_DOCUMENTS_DIR": folder, "ADVBOX_ALLOW_WRITES": "true"})
        )
        self.cloud = FakeCloud()
        self.enterContext(mock.patch.object(server, "documents", AdvboxDocuments(AdvboxClient(session=self.cloud))))

    def test_rename_and_move_take_exactly_one_change(self):
        update = tool("advbox_update_file")
        renamed = update(CUSTOMER, "file", "60000001", newName="Novo")
        self.assertEqual((renamed["success"], renamed["renamed"]), (True, True))
        moved = update(CUSTOMER, "file", "60000001", moveTo="Docs")
        self.assertEqual(moved["file"]["folder"], "Docs")
        for arguments in ({}, {"newName": "A", "moveTo": ""}):
            with self.subTest(arguments=arguments), self.assertRaisesRegex(Exception, "Informe só um"):
                update(CUSTOMER, "file", "60000001", **arguments)
        with self.assertRaisesRegex(Exception, "Pastas não são movidas"):
            update(CUSTOMER, "folder", "Docs", moveTo="")

    def test_a_folder_is_renamed_and_the_root_is_a_valid_destination(self):
        update = tool("advbox_update_file")
        self.assertTrue(update(CUSTOMER, "folder", "Docs", newName="Provas")["renamed"])
        self.assertTrue(update(CUSTOMER, "file", "60000002", moveTo="")["moved"])

    def test_delete_tool_and_the_write_gate(self):
        delete, update = tool("advbox_delete_file"), tool("advbox_update_file")
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}):
            self.assertTrue(delete(CUSTOMER, "file", "60000001", dryRun=True)["dryRun"])
            self.assertTrue(update(CUSTOMER, "file", "60000001", newName="N", dryRun=True)["dryRun"])
            for write in (
                lambda: delete(CUSTOMER, "file", "60000001"),
                lambda: update(CUSTOMER, "file", "60000001", newName="N"),
            ):
                with self.assertRaises(Exception) as caught:
                    write()
                self.assertIn("ADVBOX_ALLOW_WRITES", str(caught.exception))
        self.assertEqual(self.cloud.writes(), [])
        self.assertTrue(delete(CUSTOMER, "file", "60000001")["deleted"])

    def test_upload_tool_takes_the_root_and_refuses_an_exe_in_portuguese(self):
        (self.root / "ata.txt").write_bytes(b"texto ficticio")
        (self.root / "programa.exe").write_bytes(b"MZ")
        upload = tool("advbox_upload_files")
        self.assertEqual(upload(CUSTOMER, "", ["ata.txt"])["folder"], "")
        with self.assertRaisesRegex(Exception, "não aceita arquivos .exe"):
            upload(CUSTOMER, "", ["programa.exe"])
        self.assertEqual(self.cloud.writes(), [("upload", "", 1)])

    def test_annotations_and_schemas(self):
        listed = listed_tools()
        for name in ("advbox_update_file", "advbox_delete_file"):
            hints = listed[name].annotations
            self.assertEqual(
                (hints.read_only_hint, hints.destructive_hint, hints.idempotent_hint), (False, True, False)
            )
            self.assertLessEqual(len(listed[name].description), 800)
        self.assertEqual(listed["advbox_update_file"].input_schema["required"], ["customerId", "kind", "target"])
        self.assertEqual(listed["advbox_delete_file"].input_schema["required"], ["customerId", "kind", "target"])
        self.assertEqual(listed["advbox_upload_files"].input_schema["required"], ["customerId", "folder", "files"])


if __name__ == "__main__":
    unittest.main()


class PartnerFolderGuards(CloudCase):
    """The Compartilhados folder is visible to the partner office: nothing goes in, out or away from it by here."""

    def setUp(self):
        super().setUp()
        self.cloud.files["60000004"] = ("parceiro_3333.txt", 0, None)
        self.cloud.where["60000004"] = "Compartilhados"

    def test_a_file_in_it_is_not_renamed_moved_or_deleted(self):
        for action in (
            lambda: self.documents.rename_file(CUSTOMER, "60000004", "novo"),
            lambda: self.documents.move_file(CUSTOMER, "60000004", ""),
            lambda: self.documents.delete_file(CUSTOMER, "60000004"),
            lambda: self.documents.delete_file(CUSTOMER, "60000004", dry_run=True),
        ):
            with self.assertRaisesRegex(ValueError, "Compartilhados"):
                action()
        self.assertEqual(self.cloud.writes(), [])

    def test_nothing_is_uploaded_into_it(self):
        with self.assertRaisesRegex(ValueError, "Compartilhados"):
            self.documents.upload_files(
                CUSTOMER,
                "compartilhados",
                [{"filename": "a.txt", "bytes": b"x", "contentType": "text/plain"}],
                dry_run=True,
            )
