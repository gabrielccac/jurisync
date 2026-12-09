"""Offline tests for the ADVBOX template tools and the generation of a document from a template, as an agent calls
them (fictitious backend): arguments in, the answer shape, the write guard and what is never returned."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from curl_cffi.requests.exceptions import Timeout
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import TypeAdapter

from jurisync.connectors.advbox import generation, server
from jurisync.connectors.advbox.client import AdvboxClient, UnconfirmedWriteError
from jurisync.core.contracts import AdvboxTemplate, AdvboxTemplateRow, Listing
from jurisync.core.errors import InputError
from tests.connectors.advbox import templates_fake as fake
from tests.connectors.advbox.helpers import WRITE_ENV, listed_tools, tool

LISTING = TypeAdapter(Listing[dict[str, object]])
FIELDS = '<p>Cliente <span class="placeholder">[[Nome completo do cliente]]</span> CPF <span class="placeholder">[[CPF/CNPJ do cliente]]</span> Cidade <span class="placeholder">[[Cidade do cliente]]</span></p>'
PERSONAL = ("Maria Ficticia", "000.000.000-00", "Advogada Ficticia", "Escritorio Ficticio", "0000000-00.2026")


def valid(shape, value):
    return TypeAdapter(shape).validate_python(value, strict=True)


class ToolCase(unittest.TestCase):
    def setUp(self):
        self.backend = fake.FakeAdvbox()
        self.files = fake.FakeFiles()
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.enterContext(mock.patch.dict(os.environ, {**WRITE_ENV, "JURISYNC_DOCUMENTS_DIR": self.folder.name}))
        self.enterContext(mock.patch.object(server, "client", AdvboxClient(session=self.backend)))
        self.enterContext(mock.patch.object(server, "documents", self.files))

    def posts(self, path):
        return [call for call in self.backend.calls if call[0] in ("POST", "DOWNLOAD") and call[1] == path]


class TemplateToolsTest(ToolCase):
    def test_the_list_answers_the_shared_envelope_and_reads_one_template(self):
        answer = tool("advbox_list_templates")()
        LISTING.validate_python({**answer, "items": answer["templates"]}, strict=True)
        for row in answer["templates"]:
            valid(AdvboxTemplateRow, row)
        read = tool("advbox_list_templates")(templateId="100")
        valid(AdvboxTemplate, {key: value for key, value in read.items() if key != "success"})
        self.assertTrue(read["success"])
        fields = tool("advbox_list_templates")(scope="fields")
        self.assertIn("Número CNJ", fields["fields"]["lawsuit"])

    def test_create_and_update_return_what_changed_and_never_publish(self):
        created = tool("advbox_create_template")(name="Novo", body="Texto [[Vara]]", areaId="4")
        self.assertTrue(created["success"])
        self.assertEqual(self.posts("/documents")[0][2]["is_public"], "0")
        updated = tool("advbox_update_template")(
            templateId=created["template"]["templateId"], body="Outro texto", header="-"
        )
        self.assertEqual(updated["changed"], ["text"])
        self.assertEqual(self.posts("/documents/500")[0][2]["is_public"], "0")
        cleared = tool("advbox_update_template")(templateId="100", header="")
        self.assertEqual(cleared["changed"], [])

    def test_the_header_is_cleared_with_a_dash_and_kept_when_empty(self):
        self.backend.templates["100"]["header"] = "<p>cab</p>"
        tool("advbox_update_template")(templateId="100", header="")
        self.assertEqual(self.backend.templates["100"]["header"], "<p>cab</p>")
        tool("advbox_update_template")(templateId="100", header="-")
        self.assertEqual(self.backend.templates["100"]["header"], "")

    def test_a_refused_input_is_a_tool_error_with_the_next_step(self):
        with self.assertRaises(ToolError) as caught:
            tool("advbox_create_template")(name="Novo", body="x")
        self.assertIn("areaId", str(caught.exception))
        with self.assertRaises(ToolError):
            tool("advbox_list_templates")(templateId="999")

    def test_the_tools_are_listed_with_their_hints_and_short_descriptions(self):
        tools = listed_tools()
        for name in (
            "advbox_list_templates",
            "advbox_create_template",
            "advbox_update_template",
            "advbox_create_document",
        ):
            self.assertLessEqual(len(tools[name].description or ""), 800, name)
        self.assertTrue(tools["advbox_list_templates"].annotations.read_only_hint)
        self.assertTrue(tools["advbox_update_template"].annotations.destructive_hint)
        self.assertFalse(tools["advbox_create_document"].annotations.read_only_hint)
        schema = tools["advbox_create_document"].input_schema
        self.assertEqual(sorted(schema["required"]), ["customerId", "outputs", "templateId"])
        self.assertEqual(schema["properties"]["outputs"]["items"]["enum"], ["advbox", "pdf", "pdf_cloud"])


class GenerateTest(ToolCase):
    def setUp(self):
        super().setUp()
        self.backend.templates["100"].update(
            content=FIELDS, header="<p>cab</p>", footer='<p><span class="placeholder">[[Razão Social]]</span></p>'
        )

    def generate(self, **arguments):
        values = {"templateId": "100", "customerId": fake.CUSTOMER_ID, "outputs": ["advbox"], **arguments}
        return tool("advbox_create_document")(**values)

    def test_the_document_is_merged_and_saved_in_the_cloud_as_advbox_without_returning_the_values(self):
        answer = self.generate(lawsuitId=fake.LAWSUIT_ID, name="Procuracao")
        self.assertEqual(
            answer["fields"],
            {"merged": 3, "blank": ["Cidade do cliente"], "unknown": []},
        )
        self.assertEqual(answer["outputs"]["advbox"], {"fileId": "7001", "name": "Procuracao_2026-12-09 120000.advbox"})
        self.assertEqual(
            (answer["templateId"], answer["customerId"], answer["lawsuitId"]),
            ("100", fake.CUSTOMER_ID, fake.LAWSUIT_ID),
        )
        for text in PERSONAL:
            self.assertNotIn(text, json.dumps(answer, ensure_ascii=False))
        sent = self.posts("/document/pdf")[0][2]
        self.assertEqual(
            (sent["customer"], sent["autosave"], sent["type"], sent["documents"], sent["document_name"]),
            (fake.CUSTOMER_ID, "false", "print", "100", "Procuracao"),
        )
        self.assertEqual((sent["margin"], sent["letterhead"], sent["watermark"]), ("2.00,2.00,2.00,2.00", "0", ""))
        document = sent["pdf"]
        self.assertTrue(document.startswith('<div class="page-header"><p>cab</p></div>'))
        self.assertIn("<strong>Maria Ficticia</strong></span>", document)
        self.assertIn('placeholder="Cidade do cliente">____________</span>', document)
        self.assertIn("Escritorio Ficticio", document)
        self.assertTrue(document.endswith("</span></p></div>"))
        self.assertEqual(self.posts("/document/pdf")[0][3], 1)  # under the office lock

    def test_the_pdf_is_rendered_by_a_form_post_and_saved_in_the_shared_documents_folder(self):
        answer = self.generate(outputs=["pdf"], name="Contrato de Teste çã")
        saved = answer["outputs"]["pdf"]
        self.assertRegex(saved["savedAs"], r"^advbox-Contrato-de-Teste-ca-[0-9a-f]{8}\.pdf$")
        self.assertEqual((Path(self.folder.name) / saved["savedAs"]).read_bytes(), fake.PDF)
        self.assertEqual(saved["bytes"], len(fake.PDF))
        sent = self.posts("/document/pdf")[0][2]
        self.assertEqual((sent["type"], sent["customer"], sent["autosave"]), ("download", "", "false"))
        self.assertIn("<header><p>cab</p></header>", sent["pdf"])
        self.assertIn('<div class="container">', sent["pdf"])
        self.assertIn("@page { margin: 2.00cm 2.00cm 2.00cm 2.00cm }", sent["pdf"])
        self.assertNotIn("advbox", [call[2].get("type") for call in self.backend.calls if call[1] == "/document/pdf"])

    def test_the_pdf_goes_to_the_root_of_the_customers_cloud(self):
        answer = self.generate(outputs=["pdf_cloud"], name="Contrato")
        self.assertEqual(
            answer["outputs"]["pdf_cloud"], {"fileId": "8001", "storedName": "stored_1234.pdf", "bytes": len(fake.PDF)}
        )
        customer, files = self.files.uploads[0]
        self.assertEqual(
            (customer, files[0]["filename"], files[0]["contentType"], files[0]["bytes"]),
            (fake.CUSTOMER_ID, "Contrato.pdf", "application/pdf", fake.PDF),
        )

    def test_every_output_is_delivered_and_the_name_defaults_to_the_templates(self):
        answer = self.generate(outputs=["advbox", "pdf", "pdf_cloud", "pdf"])
        self.assertEqual(sorted(answer["outputs"]), ["advbox", "pdf", "pdf_cloud"])
        self.assertEqual(answer["name"], "Modelo teste")
        self.assertEqual(len(self.posts("/document/pdf")), 2)  # one render for both PDFs, one save of the .advbox
        self.assertEqual(answer["warnings"], [])

    def test_only_the_records_the_fields_need_are_asked_for(self):
        self.generate()
        asked = [call[2]["data"] for call in self.posts("/document/placeholders")]
        self.assertEqual(sorted(asked), ["business", "customer"])
        self.backend.templates["100"].update(content="<p>Texto</p>", header="", footer="")
        self.backend.calls.clear()
        answer = self.generate()
        self.assertEqual((self.posts("/document/placeholders"), answer["fields"]["merged"]), ([], 0))

    def test_fields_that_advbox_does_not_know_stay_blank_with_a_hint(self):
        self.backend.templates["100"]["content"] = '<p><span class="placeholder">[[Numero CNJ]]</span></p>'
        answer = self.generate(lawsuitId=fake.LAWSUIT_ID)
        self.assertEqual(answer["fields"]["unknown"], ["Numero CNJ"])
        self.assertIn("Número CNJ", answer["warnings"][0])

    def test_lawsuit_fields_without_a_lawsuit_stay_blank_and_say_so(self):
        self.backend.templates["100"].update(
            content='<p><span class="placeholder">[[Número CNJ]]</span></p>', header="", footer=""
        )
        answer = self.generate()
        self.assertEqual(answer["fields"], {"merged": 0, "blank": ["Número CNJ"], "unknown": []})
        self.assertIn("lawsuitId", answer["warnings"][0])
        self.assertEqual(self.posts("/document/placeholders"), [])

    def test_a_dry_run_reads_and_counts_but_saves_nothing_and_needs_no_write_access(self):
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}):
            answer = self.generate(outputs=["advbox", "pdf", "pdf_cloud"], dryRun=True)
        self.assertEqual(
            (answer["dryRun"], answer["outputs"], answer["fields"]["blank"]),
            (True, ["advbox", "pdf", "pdf_cloud"], ["Cidade do cliente"]),
        )
        self.assertEqual(self.posts("/document/pdf"), [])
        self.assertEqual((self.files.uploads, os.listdir(self.folder.name), self.backend.documents), ([], [], []))
        for text in PERSONAL:
            self.assertNotIn(text, json.dumps(answer, ensure_ascii=False))

    def test_writes_must_be_allowed(self):
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}):
            with self.assertRaises(ToolError):
                self.generate()
        self.assertEqual(self.backend.calls, [])

    def test_the_customer_lawsuit_and_template_are_checked_before_anything_is_saved(self):
        for arguments, code in (
            ({"lawsuitId": "999"}, "not_found"),  # not a lawsuit ADVBOX opens
            ({"customerId": "10000009", "lawsuitId": fake.LAWSUIT_ID}, "invalid_input"),  # not a party of that lawsuit
            ({"customerId": "555"}, "not_found"),
            ({"templateId": "888"}, "not_found"),
        ):
            with self.subTest(arguments), self.assertRaises(ToolError) as caught:
                self.generate(**arguments)
            self.assertIn(f"[{code}]", str(caught.exception))
        self.assertEqual(self.posts("/document/pdf"), [])

    def test_an_empty_or_unknown_output_list_is_refused(self):
        generator = generation.AdvboxGenerator(AdvboxClient(session=self.backend), self.files)
        for outputs in ((), ("docx",)):
            with self.assertRaises(InputError):
                generator.create_document("100", fake.CUSTOMER_ID, outputs=outputs)

    def test_a_bad_name_is_refused(self):
        for name in ("a/b", "a\\b", "a..b", "x" * 51):
            with self.subTest(name), self.assertRaises(ToolError):
                self.generate(name=name)
        self.assertEqual(self.posts("/document/pdf"), [])

    def test_a_reply_that_is_not_a_pdf_stops_before_anything_is_written(self):
        self.backend.pdf = b"<html>error</html>"
        with self.assertRaises(ToolError):
            self.generate(outputs=["advbox", "pdf"])
        self.assertEqual((self.backend.documents, os.listdir(self.folder.name)), ([], []))
        self.assertEqual([call for call in self.posts("/document/pdf") if call[0] == "POST"], [])

    def test_one_output_failing_does_not_hide_the_others(self):
        self.files.error = RuntimeError("ADVBOX POST /s3 failed (500)")
        answer = self.generate(outputs=["advbox", "pdf", "pdf_cloud"])
        self.assertEqual(sorted(answer["outputs"]), ["advbox", "pdf"])
        self.assertTrue(any(warning.startswith("pdf_cloud failed") for warning in answer["warnings"]))

    def test_when_the_only_output_fails_the_error_is_raised_as_it_is(self):
        self.files.error = RuntimeError("ADVBOX POST /s3 failed (500)")
        with self.assertRaises(ToolError):
            self.generate(outputs=["pdf_cloud"])
        self.backend.document_pdf_error = RuntimeError("ADVBOX POST /document/pdf failed (503)")
        self.backend.document_pdf_stores = False
        generator = generation.AdvboxGenerator(AdvboxClient(session=self.backend), self.files)
        with self.assertRaises(UnconfirmedWriteError):
            generator.create_document("100", fake.CUSTOMER_ID, outputs=("advbox",))
        saves = [call for call in self.posts("/document/pdf") if call[0] == "POST"]
        self.assertEqual(len(saves), 1)  # never replayed

    def test_a_save_whose_answer_was_lost_is_settled_by_listing_the_documents(self):
        self.backend.document_pdf_error = Timeout("no answer")
        answer = self.generate(name="Termo")
        self.assertEqual(answer["outputs"]["advbox"]["fileId"], "7001")
        self.assertEqual(len(self.posts("/document/pdf")), 1)

    def test_a_save_that_cannot_be_told_from_an_older_file_is_reported_without_an_id(self):
        self.backend.document_pdf_stores = (
            False  # ADVBOX answered "manual" but listed nothing new (same name, same second)
        )
        answer = self.generate(name="Termo")
        self.assertEqual(answer["outputs"]["advbox"], {"fileId": None})
        self.assertIn("could not be told apart", answer["warnings"][0])

    def test_a_template_with_a_letterhead_uses_the_letterhead_sheet(self):
        self.backend.templates["100"]["letterhead"] = "1"
        self.generate(outputs=["pdf"])
        sheet = self.posts("/document/pdf")[0][2]
        self.assertEqual(sheet["letterhead"], "1")
        self.assertIn("@page { margin: 0 0 -4px 0 }", sheet["pdf"])
        self.assertIn(".container { margin: 2.00cm", sheet["pdf"])

    def test_the_name_defaults_to_the_template_without_the_numbering_prefix(self):
        self.assertEqual(generation.document_name("", "S/N - Meu modelo"), "Meu modelo")
        self.assertEqual(generation.document_name("", "0000000-00.2026.8.00.0000 - Meu modelo"), "Meu modelo")
        self.assertEqual(generation.document_name("", "x" * 80), "x" * 50)
        self.assertEqual(generation.document_name("", ""), "Documento")


if __name__ == "__main__":
    unittest.main()
