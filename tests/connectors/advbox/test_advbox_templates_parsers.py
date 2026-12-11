"""Offline tests for the pure parsing and building of ADVBOX document templates (fictitious markup)."""

import datetime
import json
import unittest

from jurisync.connectors.advbox import templates_fields as fields
from jurisync.connectors.advbox import templates_parsers as parsers
from tests.connectors.advbox import templates_fake as fake

STORED = (
    '<p>Titulo <strong>forte</strong><br>segunda linha</p><p>Cliente <span class="placeholder">[[Nome completo do '
    "cliente]]</span> &amp; outro</p><ul><li>um</li><li>dois</li></ul><ol><li>a</li><li>b</li></ol>"
    '<h1>Cabeca</h1><h2>Sub</h2><figure class="table"><table><tbody><tr><td>c1</td><td>c2</td></tr></tbody></table>'
    "</figure><div><div>aninhado</div></div>"
)


class LibraryTest(unittest.TestCase):
    def test_a_page_of_the_library_is_read_with_ids_names_and_dates(self):
        page = fake.library_item("11", "Modelo A & B") + fake.library_item("12", "Outro", "Atualizado 31 jul 2025")
        self.assertEqual(
            parsers.parse_library(page),
            [
                {"templateId": "11", "name": "Modelo A & B", "updatedAt": "2023-01-03"},
                {"templateId": "12", "name": "Outro", "updatedAt": "2025-07-31"},
            ],
        )
        self.assertEqual(parsers.parse_library(""), [])

    def test_the_dates_of_a_recent_change_keep_their_time(self):
        today = datetime.date(2026, 12, 9)
        self.assertEqual(parsers.library_date("Atualizado Hoje 17:13", today), "2026-12-09T17:13:00")
        self.assertEqual(parsers.library_date("Atualizado Ontem 08:05", today), "2026-12-08T08:05:00")
        self.assertEqual(parsers.library_date("Atualizado 9 dez 2026"), "2026-12-09")
        self.assertIsNone(parsers.library_date("Atualizado em algum dia"))


class TextTest(unittest.TestCase):
    def test_the_stored_html_reads_as_plain_text_with_fields_as_brackets(self):
        text = parsers.html_to_text(STORED)
        self.assertIn("Titulo **forte**\nsegunda linha", text)
        self.assertIn("Cliente [[Nome completo do cliente]] & outro", text)
        self.assertIn("- um\n- dois", text)
        self.assertIn("1. a\n2. b", text)
        self.assertIn("# Cabeca\n\n## Sub", text)
        self.assertIn("c1 | c2", text)
        self.assertTrue(text.endswith("aninhado"))
        self.assertNotIn("<", text)

    def test_a_text_is_built_as_escaped_editor_html_and_reads_back_the_same(self):
        text = "# Titulo\n\nUm <b>risco</b> & **forte** com [[Nome completo do cliente]].\nOutra linha\n\n- a\n- b\n\n1. x\n2. y"
        built = parsers.text_to_html(text)
        self.assertIn("<h1>Titulo</h1>", built)
        self.assertIn("&lt;b&gt;risco&lt;/b&gt; &amp; <strong>forte</strong>", built)
        self.assertIn('<span class="placeholder">[[Nome completo do cliente]]</span>', built)
        self.assertIn("<br>Outra linha</p>", built)
        self.assertIn("<ul><li>a</li><li>b</li></ul>", built)
        self.assertIn("<ol><li>x</li><li>y</li></ol>", built)
        self.assertNotIn("<b>", built)
        self.assertEqual(parsers.html_to_text(built), text)

    def test_fields_are_listed_once_in_order(self):
        self.assertEqual(parsers.field_names("[[B]] x [[A]] [[B]] [[ C ]] [[]] [[x\ny]]"), ["B", "A", "C"])

    def test_the_document_field_wraps_header_and_footer_like_the_editor(self):
        self.assertEqual(parsers.build_document("", "<p>x</p>", ""), "<p>x</p>")
        self.assertEqual(
            parsers.build_document("<p>h</p>", "<p>x</p>", "<p>f</p>"),
            '<div class="page-header"><p>h</p></div><p>x</p><div class="page-footer"><p>f</p></div>',
        )


class TemplateFormTest(unittest.TestCase):
    def test_the_template_form_is_read_with_its_boxes_and_selections(self):
        template = fake.FakeAdvbox.template(
            "Modelo", STORED, header="<p>cab</p>", footer="<p>rod</p>", kind="2", area="20", level="3"
        )
        parsed = parsers.parse_template_form(fake.template_page("77", template))
        self.assertEqual(parsed["values"]["name"], "Modelo")
        self.assertEqual(parsed["type"], ("2", "Contrato"))
        self.assertEqual(parsed["area"], ("20", "Previdenciário"))
        self.assertEqual(parsed["level"], ("3", "Alta"))
        self.assertEqual(parsed["group"], ("", ""))
        self.assertEqual(parsed["regions"]["header"], "<p>cab</p>")
        self.assertEqual(parsed["regions"]["footer"], "<p>rod</p>")
        self.assertTrue(parsed["regions"]["content"].endswith("<div><div>aninhado</div></div>"))
        self.assertEqual(parsed["form"]["action"], "https://app.advbox.com.br/documents/77")

    def test_a_page_without_the_form_or_the_text_box_is_refused(self):
        with self.assertRaises(ValueError):
            parsers.parse_template_form("")
        with self.assertRaises(ValueError):
            parsers.parse_template_form('<form class="document"><input name="name" value="x"></form>')


class EditorPageTest(unittest.TestCase):
    TEMPLATE = fake.FakeAdvbox.template(
        "Modelo",
        '<p><span class="placeholder">[[Nome completo do cliente]]</span> e <span class="placeholder">[[Vara]]</span></p>',
        footer='<p><span class="placeholder">[[Razão Social]]</span></p>',
    )

    def page(self):
        return parsers.parse_generate_page(
            fake.editor_page(
                self.TEMPLATE, lawsuit=fake.LAWSUIT_ID, customer=fake.CUSTOMER_ID, parts=[fake.CUSTOMER_ID]
            )
        )

    def test_the_editor_page_gives_the_boxes_the_records_and_the_user(self):
        page = self.page()
        self.assertEqual(
            (page["lawsuitIds"], page["partIds"], page["customerIds"]), ([fake.LAWSUIT_ID], [fake.CUSTOMER_ID], [])
        )
        self.assertEqual(page["userId"], fake.USER_ID)
        self.assertEqual(page["margins"], ["2.00"] * 4)
        self.assertFalse(page["letterhead"])
        self.assertEqual(page["proposedName"], "S/N - Modelo")
        self.assertEqual(
            parsers.input_fields("".join(page["regions"].values())),
            ["Nome completo do cliente", "Vara", "Razão Social"],
        )

    def test_fields_are_filled_with_their_value_and_the_blank_otherwise(self):
        page = self.page()
        values = {"Nome completo do cliente": "<strong>Maria</strong>", "Vara": "  "}
        merged = parsers.merge_fields(page["regions"]["content"], values)
        self.assertIn('placeholder="Nome completo do cliente"><strong>Maria</strong></span>', merged)
        self.assertIn('placeholder="Vara">____________</span>', merged)
        self.assertEqual(parsers.merge_fields(page["regions"]["footer"], {}).count("____________"), 1)

    def test_the_merge_data_is_read_by_field_name(self):
        data = parsers.parse_placeholder_data(fake.placeholder_data({"A & B": "x <strong>y</strong>", "Vazio": ""}))
        self.assertEqual(data, {"A & B": "x <strong>y</strong>", "Vazio": ""})
        self.assertTrue(parsers.has_value("x <strong>y</strong>"))
        self.assertFalse(parsers.has_value(" <strong> </strong>&nbsp;"))

    def test_the_documents_list_is_read_as_ids_and_names(self):
        payload = json.dumps([{"id": 5, "name": "Doc_2026-12-09 120000", "customer_name": "x"}, {"name": "sem id"}])
        self.assertEqual(parsers.parse_document_files(payload), [{"fileId": "5", "name": "Doc_2026-12-09 120000"}])
        self.assertEqual(parsers.parse_document_files("[]"), [])
        with self.assertRaises(ValueError):
            parsers.parse_document_files('{"a": 1}')


class FieldsTest(unittest.TestCase):
    def test_the_catalog_names_the_record_of_each_field_and_suggests_near_ones(self):
        self.assertEqual(len(fields.KNOWN), 35 + 28 + 7 + 15)
        self.assertEqual(fields.source_of("Nome do usuário"), "user")
        self.assertEqual(fields.source_of("Dia atual"), "business")
        self.assertEqual(fields.source_of("Número CNJ"), "lawsuit")
        self.assertIsNone(fields.source_of("Inventado"))
        self.assertEqual(fields.closest("Numero protocolo")[0], "Número protocolo")


if __name__ == "__main__":
    unittest.main()
