"""Guards added after the independent review: what a name, a method or an entity can no longer do."""

import os
import unittest
from unittest import mock

from jurisync.connectors.advbox.generation import document_name
from jurisync.connectors.advbox.parsers import decode_cell
from jurisync.connectors.advbox.session import AdvboxSession
from jurisync.connectors.advbox.templates_parsers import parse_placeholder_data
from jurisync.core.errors import InputError


class DocumentNameTest(unittest.TestCase):
    def test_a_name_proposed_by_the_template_loses_slashes_dots_and_control_characters(self):
        name = document_name("", "S/N - ../../etc/x\x00 fim")
        self.assertNotIn("/", name)
        self.assertNotIn("..", name)
        self.assertNotIn("\x00", name)

    def test_the_callers_name_is_still_refused_not_cleaned(self):
        with self.assertRaises(InputError):
            document_name("a/b", "Contrato")


class SessionPostMethodTest(unittest.TestCase):
    def test_only_put_or_a_file_delete_on_s3_leaves_the_connector(self):
        session = AdvboxSession()
        self.addCleanup(session.close)
        with (
            mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "true"}),
            mock.patch.object(AdvboxSession, "using", lambda self, handler: handler(self)),
            mock.patch.object(AdvboxSession, "with_csrf", lambda self, build: build("tok")),
            mock.patch.object(AdvboxSession, "post_form", lambda self, path, body, retry_429=False: "ok"),
        ):
            for path, method in (("/customers/5", "DELETE"), ("/lawsuits/5", "delete"), ("/s3", "PATCH")):
                with self.subTest(path=path, method=method), self.assertRaises(ValueError):
                    session.post(path, {"_method": method, "action": "x"})
            self.assertEqual(session.post("/s3", {"_method": "DELETE", "id": "1"}), "ok")
            self.assertEqual(session.post("/customers/5", {"_method": "PUT"}), "ok")

    def test_the_pdf_download_is_only_for_the_document_renderer(self):
        session = AdvboxSession()
        self.addCleanup(session.close)
        with self.assertRaises(ValueError):
            session.post_download("/customers/5", {})


class ParserTest(unittest.TestCase):
    def test_an_entity_is_decoded_once(self):
        self.assertEqual(decode_cell("D&#039;AVILA &amp;lt; B"), "D'AVILA &lt; B")

    def test_a_merge_value_with_spans_of_its_own_stays_whole(self):
        html = (
            '<span class="placeholder__data" data-tag="Nome">'
            '<span style="x">Maria</span> Ficticia</span>'
            '<span class="placeholder__data" data-tag="Cidade">Recife</span>'
        )
        self.assertEqual(
            parse_placeholder_data(html), {"Nome": '<span style="x">Maria</span> Ficticia', "Cidade": "Recife"}
        )
