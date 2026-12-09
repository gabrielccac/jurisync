"""Offline tests for listing, reading, creating and editing ADVBOX document templates (fictitious backend)."""

import os
import unittest
from unittest import mock

from curl_cffi.requests.exceptions import Timeout

from jurisync.connectors.advbox.client import AdvboxClient, UnconfirmedWriteError
from jurisync.connectors.advbox.templates import AdvboxTemplates
from jurisync.core.errors import InputError, NotFound, WritesDisabled
from tests.connectors.advbox import templates_fake as fake
from tests.connectors.advbox.helpers import WRITE_ENV

BODY = "Contrato de teste.\n\n**Parte:** [[Nome completo do cliente]]\nVara: [[Vara]]\n\n- item um\n- item dois"


class TemplatesCase(unittest.TestCase):
    def setUp(self):
        self.backend = fake.FakeAdvbox()
        self.service = AdvboxTemplates(AdvboxClient(session=self.backend))
        environment = mock.patch.dict(os.environ, WRITE_ENV)
        environment.start()
        self.addCleanup(environment.stop)

    def posts(self, path):
        return [call for call in self.backend.calls if call[0] == "POST" and call[1] == path]


class ListAndReadTest(TemplatesCase):
    def test_a_page_of_the_library_is_listed_with_the_offset_that_continues_it(self):
        for number in range(60):
            self.backend.templates[str(1000 + number)] = self.backend.template(f"Modelo {number}", "<p>x</p>")
        first = self.service.list_templates()
        self.assertEqual(
            (first["returned"], first["next"], first["scope"], first["total"]), (48, {"offset": 48}, "own", None)
        )
        second = self.service.list_templates(offset=first["next"]["offset"])
        self.assertEqual((second["returned"], second["next"]), (14, None))
        self.assertEqual(
            first["templates"][0], {"templateId": "100", "name": "Modelo teste", "updatedAt": "2023-01-03"}
        )

    def test_scopes_and_kind_choose_the_list(self):
        self.backend.archived["300"] = self.backend.template("Velho", "<p>x</p>")
        self.backend.templates["101"]["type"] = "2"
        self.assertEqual([row["templateId"] for row in self.service.list_templates("public")["templates"]], ["900"])
        self.assertEqual([row["templateId"] for row in self.service.list_templates("archived")["templates"]], ["300"])
        self.assertEqual(
            [row["templateId"] for row in self.service.list_templates(kind="contract")["templates"]], ["101"]
        )
        self.assertEqual(
            [row["templateId"] for row in self.service.list_templates(search="outro")["templates"]], ["101"]
        )
        with self.assertRaises(InputError):
            self.service.list_templates("archived", kind="contract")

    def test_a_page_too_big_for_the_answer_is_cut_and_continues_where_it_stopped(self):
        for number in range(48):
            self.backend.templates[str(2000 + number)] = self.backend.template(f"{number:02d}" + "x" * 3000, "<p>x</p>")
        page = self.service.list_templates()
        self.assertLess(page["returned"], 48)
        self.assertEqual(page["next"], {"offset": page["returned"]})

    def test_a_template_is_read_as_text_with_its_fields_and_boxes(self):
        self.backend.templates["100"].update(
            content='<p>Oi <span class="placeholder">[[Vara]]</span></p>', header="<p>cab</p>"
        )
        read = self.service.get_template("100")
        self.assertEqual(
            (read["name"], read["type"], read["area"], read["level"], read["group"], read["public"]),
            ("Modelo teste", "Documento", "Cível", "Simples", None, False),
        )
        self.assertEqual(
            (read["text"], read["header"], read["footer"], read["fields"]), ("Oi [[Vara]]", "cab", "", ["Vara"])
        )
        self.assertEqual(read["margins"], "2.00,2.00,2.00,2.00")

    def test_a_long_text_is_paged_with_the_offset_that_continues_it(self):
        self.backend.templates["100"]["content"] = "<p>" + "abcdefghij" * 30 + "</p>"
        first = self.service.get_template("100", max_chars=100)
        self.assertEqual(first["truncated"], {"shown": 100, "total": 300, "nextOffset": 100})
        rest = self.service.get_template("100", offset=100, max_chars=500)
        self.assertEqual(first["text"] + rest["text"], "abcdefghij" * 30)
        self.assertNotIn("truncated", rest)

    def test_a_library_model_is_read_from_its_copy_form(self):
        read = self.service.get_template("900", "public")
        self.assertEqual((read["name"], read["public"], read["text"]), ("Modelo publico", True, "Texto publico"))
        self.assertEqual(self.backend.calls[-1][1], "/documents/create?copy=900")

    def test_a_template_that_cannot_be_opened_is_not_found(self):
        for template_id in ("999", "900"):  # unknown, and a library model asked as the office's own
            with self.assertRaises(NotFound):
                self.service.get_template(template_id)
        with self.assertRaises(NotFound):
            self.service.get_template("999", "public")

    def test_the_merge_fields_are_listed_by_record(self):
        groups = self.service.merge_fields()["fields"]
        self.assertEqual(sorted(groups), ["business", "customer", "lawsuit", "user"])
        self.assertIn("Número CNJ", groups["lawsuit"])


class CreateTest(TemplatesCase):
    def create(self, **changes):
        return self.service.create_template("Meu modelo", BODY, area_id="4", **changes)

    def test_a_template_is_created_private_from_plain_text_and_read_back(self):
        result = self.create(header="Cabeca", footer="Rodape", kind="contract", level="high")
        sent = self.posts("/documents")[0][2]
        self.assertEqual(
            (sent["is_public"], sent["name"], sent["documents_type_id"], sent["level"]), ("0", "Meu modelo", "2", "3")
        )
        self.assertEqual(sent["areas_expertise_id"], "4")
        self.assertEqual(sent["groups_id"], "")
        self.assertTrue(
            sent["document"].startswith('<div class="page-header"><p>Cabeca</p></div><p>Contrato de teste.</p>')
        )
        self.assertIn("<p><strong>Parte:</strong>", sent["document"])
        self.assertIn('<span class="placeholder">[[Nome completo do cliente]]</span>', sent["document"])
        self.assertTrue(sent["document"].endswith('<div class="page-footer"><p>Rodape</p></div>'))
        self.assertEqual(self.posts("/documents")[0][3], 1)  # under the office lock
        self.assertTrue(result["created"])
        self.assertEqual(result["template"]["templateId"], "500")
        self.assertEqual(
            (result["template"]["type"], result["template"]["level"], result["template"]["public"]),
            ("Contrato", "Alta", False),
        )
        self.assertEqual(result["template"]["fields"], ["Nome completo do cliente", "Vara"])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(self.service.get_template("500")["text"], BODY)

    def test_the_level_is_simple_by_default_and_the_text_is_escaped(self):
        self.service.create_template("Meu modelo", "<script>x</script> & mais", area_id="4")
        sent = self.posts("/documents")[0][2]
        self.assertEqual(sent["level"], "1")
        self.assertEqual(sent["document"], "<p>&lt;script&gt;x&lt;/script&gt; &amp; mais</p>")

    def test_a_dry_run_sends_nothing_and_warns_of_unknown_fields(self):
        result = self.service.create_template("Meu modelo", "[[Numero CNJ]] e [[Vara]]", area_id="4", dry_run=True)
        self.assertEqual(self.posts("/documents"), [])
        self.assertEqual(result["fields"], ["Numero CNJ", "Vara"])
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn("Número CNJ", result["warnings"][0])
        self.assertEqual(result["request"]["path"], "/documents")

    def test_the_inputs_are_checked_before_anything_is_sent(self):
        for arguments, error in (
            ({"area_id": ""}, InputError),  # the area of law is required: the answer lists the choices
            ({"area_id": "99"}, InputError),
            ({"name": "x" * 51}, InputError),
            ({"name": "  "}, InputError),
            ({"body": "  "}, InputError),
            ({"margins": "2,2,2"}, InputError),
            ({"margins": "2,2,2,50"}, InputError),
        ):
            with self.subTest(arguments):
                values = {"name": "Meu modelo", "body": BODY, "area_id": "4", **arguments}
                with self.assertRaises(error):
                    self.service.create_template(**values)
        self.assertEqual(self.posts("/documents"), [])

    def test_the_missing_area_is_asked_with_the_areas_the_form_offers(self):
        with self.assertRaises(InputError) as caught:
            self.service.create_template("Meu modelo", BODY)
        self.assertIn("4 Cível", str(caught.exception.next_step))

    def test_an_active_template_of_the_same_name_is_refused(self):
        with self.assertRaises(InputError) as caught:
            self.service.create_template("modelo TESTE", BODY, area_id="4")
        self.assertEqual(caught.exception.code, "duplicate")
        self.assertEqual(self.posts("/documents"), [])

    def test_margins_and_letterhead_go_with_the_template(self):
        self.create(letterhead=True, margins="3,2.5,3,2")
        sent = self.posts("/documents")[0][2]
        self.assertEqual(
            (sent["top"], sent["right"], sent["bottom"], sent["left"], sent["letterhead"]),
            ("3.00", "2.50", "3.00", "2.00", "1"),
        )

    def test_writes_must_be_allowed_but_a_dry_run_only_reads(self):
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}):
            with self.assertRaises(WritesDisabled):
                self.create()
            self.service.create_template("Meu modelo", BODY, area_id="4", dry_run=True)
        self.assertEqual(self.posts("/documents"), [])

    def test_an_answer_that_did_not_come_is_settled_by_looking_for_the_template(self):
        self.backend.create_error = Timeout("no answer")
        result = self.create()
        self.assertEqual(result["template"]["templateId"], "500")
        self.assertEqual(len(self.posts("/documents")), 1)  # never replayed

    def test_a_create_that_left_no_template_is_reported_as_unconfirmed(self):
        self.backend.create_error = RuntimeError("ADVBOX POST /documents failed (503)")
        self.backend.create_stores = False
        with self.assertRaises(UnconfirmedWriteError) as caught:
            self.create()
        self.assertIn("before retrying", str(caught.exception))
        self.assertEqual(len(self.posts("/documents")), 1)

    def test_a_clear_refusal_is_not_an_unconfirmed_write(self):
        self.backend.create_error = RuntimeError("ADVBOX POST /documents failed (402): {}")
        with self.assertRaises(RuntimeError) as caught:
            self.create()
        self.assertNotIsInstance(caught.exception, UnconfirmedWriteError)

    def test_a_template_that_reads_back_with_other_fields_is_not_confirmed(self):
        original = self.backend._store

        def altered(params, template):
            original({**params, "document": "<p>outro</p>"}, template)

        self.backend._store = altered
        with self.assertRaises(UnconfirmedWriteError):
            self.create()


class UpdateTest(TemplatesCase):
    def setUp(self):
        super().setUp()
        self.backend.templates["100"].update(
            content='<p style="text-align:center">Antigo <span class="placeholder">[[Vara]]</span></p>',
            header="<p>cab</p>",
            level="2",
        )

    def update(self, **changes):
        return self.service.update_template("100", **changes)

    def test_only_what_is_passed_changes_and_the_whole_form_is_sent_back(self):
        result = self.update(name="Novo nome", body="Novo texto [[Nome completo do cliente]]", kind="contract")
        sent = self.posts("/documents/100")[0][2]
        self.assertEqual(
            (sent["_method"], sent["name"], sent["documents_type_id"], sent["level"]), ("PUT", "Novo nome", "2", "2")
        )
        self.assertEqual((sent["areas_expertise_id"], sent["groups_id"], sent["is_public"]), ("4", "", "0"))
        self.assertEqual(
            sent["document"],
            '<div class="page-header"><p>cab</p></div><p>Novo texto <span class="placeholder">[[Nome completo do cliente]]</span></p>',
        )
        self.assertEqual(sorted(result["changed"]), ["kind", "name", "text"])
        self.assertEqual((result["template"]["name"], result["template"]["type"]), ("Novo nome", "Contrato"))
        self.assertEqual(self.posts("/documents/100")[0][3], 1)
        self.assertTrue(any("alignment" in warning for warning in result["warnings"]))

    def test_a_change_of_data_alone_sends_the_stored_text_untouched(self):
        self.update(level="high", letterhead=True, margins="3,2,3,2")
        sent = self.posts("/documents/100")[0][2]
        self.assertEqual(
            sent["document"],
            '<div class="page-header"><p>cab</p></div><p style="text-align:center">Antigo <span class="placeholder">[[Vara]]</span></p>',
        )
        self.assertEqual((sent["level"], sent["letterhead"], sent["top"], sent["left"]), ("3", "1", "3.00", "2.00"))

    def test_the_header_is_cleared_with_an_empty_text(self):
        result = self.update(header="")
        self.assertEqual(result["changed"], ["header"])
        self.assertEqual(self.backend.templates["100"]["header"], "")

    def test_a_text_that_is_already_there_is_not_sent_again(self):
        same = self.service.get_template("100")["text"]
        result = self.update(name="Modelo teste", body=same)
        self.assertEqual(result["changed"], [])
        self.assertEqual(self.posts("/documents/100"), [])

    def test_a_dry_run_shows_the_change_and_sends_nothing(self):
        result = self.update(body="[[Numero CNJ]]", dry_run=True)
        self.assertEqual((result["changed"], result["request"]["_method"]), (["text"], "PUT"))
        self.assertIn("Número CNJ", result["warnings"][0])
        self.assertEqual(self.posts("/documents/100"), [])
        self.assertEqual(self.backend.templates["100"]["header"], "<p>cab</p>")

    def test_an_edit_that_does_not_read_back_is_not_confirmed(self):
        self.backend.update_stores = False
        with self.assertRaises(UnconfirmedWriteError) as caught:
            self.update(name="Outro nome")
        self.assertIn("name", str(caught.exception))

    def test_an_answer_that_did_not_come_but_was_saved_is_confirmed_by_reading(self):
        self.backend.update_error = Timeout("no answer")
        self.assertEqual(self.update(name="Outro nome")["template"]["name"], "Outro nome")
        self.assertEqual(len(self.posts("/documents/100")), 1)

    def test_the_inputs_are_checked_before_anything_is_sent(self):
        for changes in ({"area_id": "99"}, {"name": "x" * 51}, {"body": "  "}, {"margins": "a,b,c,d"}):
            with self.subTest(changes):
                with self.assertRaises(InputError):
                    self.update(**changes)
        with self.assertRaises(NotFound):
            self.service.update_template("999", name="x")
        self.assertEqual(self.posts("/documents/100"), [])

    def test_writes_must_be_allowed(self):
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}):
            with self.assertRaises(WritesDisabled):
                self.update(name="Outro")
        self.assertEqual(self.posts("/documents/100"), [])


if __name__ == "__main__":
    unittest.main()


class PostDownloadTest(unittest.TestCase):
    """The form post the PDF renderer answers: a browser form (no XHR header), the token in the body, bytes back."""

    def session(self, status, content=b"%PDF-1.7", kind="application/pdf"):
        from jurisync.connectors.advbox.session import AdvboxSession

        session = AdvboxSession()
        session.jar, session.csrf = {}, "TOKEN"
        response = mock.Mock(status_code=status, content=content, headers={"content-type": kind}, text="boom")
        self.enterContext(mock.patch.object(session, "_send", return_value=response))
        return session

    def test_the_answer_is_returned_as_bytes_without_the_xhr_header(self):
        session = self.session(200)
        content, kind = session.post_download("/document/pdf", {"pdf": "<p>é</p>", "type": "download"})
        self.assertEqual((content, kind), (b"%PDF-1.7", "application/pdf"))
        (method, url), options = session._send.call_args
        self.assertEqual((method, url.endswith("/document/pdf")), ("POST", True))
        self.assertNotIn("X-Requested-With", options["headers"])
        self.assertEqual(options["data"], "_token=TOKEN&pdf=%3Cp%3E%C3%A9%3C%2Fp%3E&type=download")

    def test_a_refusal_and_an_expired_session_are_errors(self):
        from jurisync.connectors.advbox.session import SessionExpiredError

        with self.assertRaisesRegex(RuntimeError, r"failed \(500\)"):
            self.session(500).post_download("/document/pdf", {})
        session = self.session(302)
        with self.assertRaises(SessionExpiredError), mock.patch.object(session, "_obtain"):
            session.post_download("/document/pdf", {})
