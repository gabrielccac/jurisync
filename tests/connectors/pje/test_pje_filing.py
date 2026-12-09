"""Pure pieces of the PJe draft filing: page readers, names, the plan and the payload. No request is made."""

import unittest
from pathlib import Path

from bs4 import BeautifulSoup

from jurisync.connectors.pje import filing
from jurisync.connectors.pje.filing import validate_fill_payload
from jurisync.connectors.pje.filing.names import normalized_stem, same_stored_name, tagged_name
from jurisync.connectors.pje.filing.parsing import (
    has_identifier,
    name_matches,
    pending_rows,
    priority_labels,
    subject_rows,
)
from jurisync.connectors.pje.filing.plan import claim_text
from jurisync.connectors.pje.filing.subjects import has_subject_code

PAYLOAD = {
    "portal": "trf5-1g",
    "classification": {"area": "A", "jurisdiction": "J", "judicialClass": "C"},
    "subject": {"search": "test", "code": "1", "name": "TEST"},
    "authorCpf": "12345678909",
    "author": {"name": "EXAMPLE"},
}


class ReaderTests(unittest.TestCase):
    def test_subject_result_code_is_distinct_from_ancestor_code(self):
        table = BeautifulSoup(
            """<table><tr><td></td><td>6101</td><td>Auxílio por Incapacidade Temporária (6101)</td><td>Não</td></tr>
          <tr><td></td><td>14808</td><td>Auxílio por Incapacidade Temporária (6101) | Rural (14808)</td><td>Não</td></tr></table>""",
            "html.parser",
        ).table
        matches = [row for row, code, _, _ in subject_rows(table) if code == "6101"]
        self.assertEqual(len(matches), 1)
        attached = BeautifulSoup(
            """<table><tr><td></td><td>14808</td><td></td>
          <td>Auxílio por Incapacidade Temporária (6101) | Rural (14808)</td><td>Não</td></tr></table>""",
            "html.parser",
        ).table
        self.assertFalse(has_subject_code(attached, "6101"))
        self.assertTrue(has_subject_code(attached, "14808"))

    def test_an_identifier_matches_only_a_whole_number(self):
        self.assertTrue(has_identifier("FULANA - CPF: 123.456.789-09", "12345678909"))
        self.assertFalse(has_identifier("FULANA - CPF: 123.456.789-091", "12345678909"))
        self.assertFalse(has_identifier("processo 9123456789099", "12345678909"))
        self.assertTrue(name_matches("FULANA FICTÍCIA DE TESTE - CPF", "Fulana Ficticia de Teste"))
        self.assertFalse(name_matches("FULANA FICTÍCIA", "Fulana Ficticia de Teste"))

    def test_a_priority_counts_only_from_its_own_grid(self):
        selector_only = (
            '<form id="formAddPrioridadeProcesso"><select><option>Idoso(a)</option></select></form>'
            '<table id="processoPrioridadeProcessoAbaList"></table><p>Idoso(a)</p>'
        )
        self.assertEqual(priority_labels(selector_only), [])
        saved = '<table id="processoPrioridadeProcessoAbaList"><tr><td>Idoso(a)</td><td></td></tr></table>'
        self.assertEqual(priority_labels(saved), ["Idoso(a)"])
        self.assertIsNone(priority_labels("<p>nothing rendered</p>"))

    def test_pending_rows_read_the_id_and_poles_by_column(self):
        row = (
            '<table id="consultaProcessoNaoProtocoladoGridList"><tr>'
            '<td><a href="/pje/Processo/update.seam?idProcesso=4100&amp;id=4100">4100</a></td>'
            "<td>CLASSE FICTÍCIA FULANA DE TAL X ENTE PÚBLICO</td><td></td></tr></table>"
        )
        [found] = pending_rows(row, "/pje/Processo/update.seam")
        self.assertEqual(
            (found.draft_id, found.active, found.passive), ("4100", "CLASSE FICTÍCIA FULANA DE TAL", "ENTE PÚBLICO")
        )
        other_id = row.replace(">4100</a>", ">41000</a>")
        with self.assertRaisesRegex(RuntimeError, "number column"):
            pending_rows(other_id, "/pje/Processo/update.seam")

    def test_claim_values_use_the_portal_format(self):
        self.assertEqual(claim_text(500_000), "5.000,00")
        self.assertEqual(claim_text(123_456_789), "1.234.567,89")
        self.assertEqual(claim_text(7), "0,07")


class PayloadTests(unittest.TestCase):
    def test_optional_parties_do_not_require_customer_defaults(self):
        validate_fill_payload(PAYLOAD)
        plan = filing.plan_from_payload(PAYLOAD, tenant="office-test")
        self.assertEqual(plan.phases, ("create_draft", "subjects", "parties", "verify"))
        self.assertEqual((plan.attorneys, plan.bodies, plan.documents), ((), (), None))

    def test_document_path_is_checked_before_login_or_creation(self):
        payload = {**PAYLOAD, "documents": {"main": {"path": "/missing/petition.docx"}}}
        with self.assertRaisesRegex(ValueError, "existing PDF"):
            validate_fill_payload(payload)

    def test_the_portal_must_have_a_jsf_draft_flow(self):
        for key in ("nowhere", "trf5-legacy"):
            with self.assertRaises(ValueError):
                validate_fill_payload({**PAYLOAD, "portal": key})
        validate_fill_payload({**PAYLOAD, "portal": "trf1-1g"})


class UploadNameTests(unittest.TestCase):
    def test_uploads_use_ascii_names_and_checks_tolerate_pje_mojibake(self):
        path = Path("/tmp/10-PETIÇÃO INICIAL_6630.pdf")
        self.assertEqual(filing.upload_name(path), "10-PETICAO INICIAL_6630.pdf")
        # PJe stores UTF-8 names as Latin-1 characters: PETIÇÃO is listed as PETIÃ\x87Ã\x83O.
        self.assertTrue(filing.same_name("10-PETIÃ\x87Ã\x83O INICIAL_6630.pdf", path))
        self.assertTrue(filing.same_name("10-PETICAO INICIAL_6630.pdf", path))
        self.assertTrue(filing.same_name("10-PETIÇÃO INICIAL_6630.pdf", path))
        self.assertFalse(filing.same_name("10-PETICAO INICIAL_9999.pdf", path))
        self.assertEqual(filing.upload_name(Path('/tmp/a"b.pdf')), "a_b.pdf")

    def test_the_stored_name_carries_a_tag_of_the_bytes(self):
        name = tagged_name("Laudo Médico.pdf", "ab" * 32)
        self.assertEqual(name, "Laudo Medico-abababababab.pdf")
        self.assertTrue(same_stored_name("Laudo Medico-abababababab.pdf", name))
        self.assertFalse(same_stored_name("Laudo Medico-cdcdcdcdcdcd.pdf", name))
        self.assertEqual(normalized_stem("LAUDO  médico.PDF"), normalized_stem("laudo_medico.pdf"))


if __name__ == "__main__":
    unittest.main()
