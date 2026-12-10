"""Pure pieces of the PJe draft filing: page readers, names, the plan and the payload. No request is made."""

import unittest
from pathlib import Path

from bs4 import BeautifulSoup

from jurisync.connectors.pje import filing
from jurisync.connectors.pje.filing import validate_fill_payload
from jurisync.connectors.pje.filing.names import normalized_stem, same_stored_name, upload_name_of
from jurisync.connectors.pje.filing.parsing import (
    associated_codes,
    document_listing,
    draft_identity,
    ends_with_name,
    has_identifier,
    party_grid,
    party_row,
    pending_page,
    priority_labels,
    remover_action,
    same_name,
    subject_rows,
)
from jurisync.connectors.pje.filing.plan import claim_text
from jurisync.connectors.pje.filing.subjects import has_subject_code

FIXTURES = Path(__file__).parent / "fixtures" / "filing_trf5"


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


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
        self.assertTrue(same_name("FULANA  FICTÍCIA DE TESTE", "Fulana Ficticia de Teste"))
        self.assertFalse(same_name("FULANA FICTÍCIA DE TESTE SANTOS", "Fulana Ficticia de Teste"))
        self.assertFalse(same_name("FULANA FICTÍCIA DE TESTE", "Fulana Teste"))
        self.assertTrue(ends_with_name("CLASSE FICTÍCIA FULANA DE TESTE", "Fulana de Teste"))
        self.assertFalse(ends_with_name("CLASSE FICTÍCIA FULANA DE TESTE", "Teste"[1:]))
        lawyer = party_row("BELTRANO DE TAL - OAB PE012345 - CPF: 111.222.333-44 (ADVOGADO)")
        assert lawyer is not None
        self.assertEqual((lawyer.tax_id, lawyer.role, lawyer.oab), ("11122233344", "ADVOGADO", "PE12345"))
        self.assertFalse(lawyer.is_author("11122233344", "Beltrano de Tal"))
        self.assertIsNone(party_row("linha sem identificação"))

    def test_a_priority_counts_only_from_its_own_grid(self):
        selector_only = (
            '<form id="formAddPrioridadeProcesso"><select><option>Idoso(a)</option></select></form>'
            '<table id="processoPrioridadeProcessoAbaList"></table><p>Idoso(a)</p>'
        )
        self.assertEqual(priority_labels(selector_only), ([], True))
        saved = '<table id="processoPrioridadeProcessoAbaList"><tr><td>Idoso(a)</td><td></td></tr></table>'
        self.assertEqual(priority_labels(saved), (["Idoso(a)"], True))
        unreadable = saved.replace("</table>", "<tr><td></td></tr></table>")
        self.assertEqual(priority_labels(unreadable), (["Idoso(a)"], False))
        self.assertIsNone(priority_labels("<p>nothing rendered</p>"))

    def test_the_unfiled_grid_reads_the_id_from_the_portal_link_and_the_poles_from_their_own_element(self):
        html = fixture("nao-protocolados.html")
        page = pending_page(html, "/pje/Processo/update.seam")
        self.assertEqual([row.draft_id for row in page.rows], ["4100", "4101"])
        self.assertEqual(
            (page.rows[0].active, page.rows[0].passive), ("FULANA FICTÍCIA DE TESTE", "ENTE PÚBLICO IMAGINÁRIO - EPI")
        )
        self.assertEqual(page.unreadable, 0)
        # The other list's hidden datascroller is not this grid's pager: the slider after the grid is.
        assert page.slider is not None
        self.assertEqual(
            (page.slider.form, page.slider.field, page.slider.action, page.slider.page, page.slider.pages),
            ("j_id330", "j_id330:j_id331", "j_id330:j_id332", 1, 3),
        )
        _, _, action = remover_action(page.rows[0].row)
        self.assertEqual((action["firstResult"], action["page"]), ("0", "1"))
        for broken in (
            html.replace("&amp;ca=abc123", ""),  # a link without the portal's token
            html.replace("idProcesso=4100&amp;id=4100", "idProcesso=4100&amp;id=4109"),  # two IDs in one link
            html.replace("FULANA FICTÍCIA DE TESTE X ", "FULANA FICTÍCIA DE TESTE "),  # poles not told apart
        ):
            self.assertEqual(pending_page(broken, "/pje/Processo/update.seam").unreadable, 1)
        incident = html.replace(
            "update.seam?idProcesso=4100", "CadastroProcessoIncidente/listView.seam?idProcesso=4100"
        )
        page = pending_page(incident, "/pje/Processo/update.seam")
        self.assertEqual([row.draft_id for row in page.rows], ["4101"])
        self.assertEqual((page.unreadable, page.incident_rows), (0, 1))

    def test_party_grids_read_each_row_from_its_data_cell(self):
        html = fixture("partes.html")
        active = party_grid(html, "poloAtivoDatalistDiv")
        assert active is not None
        self.assertTrue(active.complete)  # the hidden datascroller means one page
        author, lawyer = active.rows
        self.assertTrue(author.is_author("12345678909", "Fulana Fictícia de Teste"))
        self.assertTrue(lawyer.is_attorney("00000000000", "Beltrano Inventado Advogado", "PE", "12345"))
        passive = party_grid(html, "poloPassivoDatalistDiv")
        assert passive is not None
        self.assertEqual((passive.rows[0].role, passive.rows[0].tax_id), ("RÉU", "00000000000000"))
        other = party_grid(html, "outrosParticipantesDatalistDiv")
        assert other is not None
        self.assertTrue(other.rows[0].is_body("00000000000000", "Fiscal da Lei"))
        visible = html.replace('j_id1790" style=" ; display: none"', 'j_id1790"')
        self.assertFalse(party_grid(visible, "poloAtivoDatalistDiv").complete)  # pyright: ignore[reportOptionalMemberAccess]

    def test_priorities_documents_and_the_draft_page_as_captured(self):
        self.assertEqual(priority_labels(fixture("prioridades.html")), (["Juízo 100% Digital"], True))
        listing = document_listing(fixture("informativo.html"))
        self.assertTrue(listing.complete)
        [row] = listing.rows
        self.assertEqual(
            (row.name, row.doc_type, row.description, row.remote_id, row.digest),
            (
                "Peticao inicial.pdf",
                "Petição inicial",
                "Petição inicial",
                "900001",
                "0123456789abcdef0123456789abcdef01234567",
            ),
        )
        draft = fixture("rascunho.html")
        self.assertEqual(draft_identity(draft, "/pje/Processo/update.seam"), set())  # nothing names the draft
        self.assertEqual(associated_codes(draft), (["11946"], True))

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
        # A JSF portal with no filing profile is refused too (never run with TRF5's values).
        with self.assertRaisesRegex(ValueError, "perfil de protocolo"):
            validate_fill_payload({**PAYLOAD, "portal": "trf3-1g"})
        validate_fill_payload(PAYLOAD)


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

    def test_the_uploaded_name_is_the_reviewed_name_in_ascii(self):
        name = upload_name_of("Laudo Médico")
        self.assertEqual(name, "Laudo Medico.pdf")
        self.assertTrue(same_stored_name("Laudo Médico.pdf".encode().decode("latin-1"), "Laudo Médico.pdf"))
        self.assertFalse(same_stored_name("Laudo Medico 2.pdf", name))
        self.assertEqual(normalized_stem("LAUDO  médico.PDF"), normalized_stem("laudo_medico.pdf"))


if __name__ == "__main__":
    unittest.main()
