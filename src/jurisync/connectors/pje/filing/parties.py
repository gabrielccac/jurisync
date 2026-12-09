"""Parties other than the author: public bodies (passive pole and other participants) and the attorney.

A party counts as present only when one row of its own panel, read field by field (``parsing.party_grid``), shows its
CPF/CNPJ, its whole name and its role: a homonym, a body with another number or an attorney never stands in for it.
"""

import re
from typing import cast

from bs4 import BeautifulSoup, Tag

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.parsing import (
    PartyGrid,
    Slider,
    action_in_form,
    data_rows,
    page_slider,
    party_grid,
    same_name,
)
from jurisync.connectors.pje.filing.plan import Attorney, PublicBody
from jurisync.connectors.pje.filing.transport import DraftRef, Inconclusive, PjeTransport

ACTIVE = "poloAtivoDatalistDiv"
PASSIVE = "poloPassivoDatalistDiv"
OTHERS = "outrosParticipantesDatalistDiv"
MAX_RESULT_PAGES = 20


def masked_cpf(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    if len(digits) != 11:
        raise ValueError("CPF must have 11 digits")
    return f"{digits[:3]}.{digits[3:6]}.{digits[6:9]}-{digits[9:]}"


def cnpjs_in(text: str) -> list[str]:
    """Every CNPJ written in ``text`` (formatted or bare), as digits, in order."""
    return [re.sub(r"\D", "", found) for found in re.findall(r"(?<!\d)\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2}(?!\d)", text)]


def attorney_present(grid: PartyGrid, attorney: Attorney) -> bool:
    return any(
        row.is_attorney(attorney.cpf, attorney.name, attorney.oab_state, attorney.oab_number) for row in grid.rows
    )


class PartiesStep:
    def __init__(self, transport: PjeTransport) -> None:
        self.t = transport

    def panel(self, draft: DraftRef) -> str:
        return self.t.open_tab(draft, "tabPartes")

    @staticmethod
    def grid(html: str, panel_id: str) -> PartyGrid:
        """The pole's grid. A pole whose panel is not rendered at all is not known to be empty: incomplete."""
        found = party_grid(html, panel_id)
        return found if found is not None else PartyGrid((), False)

    def body_present(self, html: str, body: PublicBody) -> tuple[bool, bool]:
        """(present, conclusive) for a public body in its panel; a role, when given, must be the row's role."""
        grid = self.grid(html, PASSIVE if body.role is None else OTHERS)
        present = any(row.is_body(body.cnpj, body.shown_role) for row in grid.rows)
        return present, present or grid.complete

    def ensure_body(self, draft: DraftRef, body: PublicBody, html: str | None = None) -> bool:
        """Associate the body unless present. True if it was added."""
        t = self.t
        html = html if html is not None else self.panel(draft)
        present, conclusive = self.body_present(html, body)
        if present:
            return False
        if not conclusive:
            raise Inconclusive("PJe showed only part of a party panel")
        toolbar = "formVincularPoloPassivo" if body.role is None else "formVincularOutrosParticipantes"
        reset = "supResetarVincPartePP" if body.role is None else "supResetarVincParteOP"
        html = t.submit(t.update_url, jsf.form_fields(html, toolbar), action_in_form(html, toolbar, reset), read=True)
        if body.role is not None:
            soup = BeautifulSoup(html, "html.parser")
            selector, role_value, _ = jsf.select_option(soup, "comboParticipacao", body.role)
            fields = jsf.form_fields(html, "formPasso1AssociarParticipante")
            fields[str(selector["name"])] = role_value
            html = t.submit(t.update_url, fields, selector, read=True)
        lookup = "preCadastroPessoaFisicaForm" if body.role is None else "preCadastroParticipantePessoaFisicaForm"
        soup = BeautifulSoup(html, "html.parser")
        fields = jsf.form_fields(html, lookup)
        form = soup.find("form", id=lookup)
        assert form is not None  # form_fields already checked that the form was rendered
        inputs = form.find_all("input")
        person = [e for e in inputs if cast(str, e.get("name") or "").endswith(":tipoPessoa") and e.get("value") == "J"]
        public = [
            e
            for e in inputs
            if cast(str, e.get("name") or "").endswith("isOrgaoPublico1SelectOneRadio") and e.get("value") == "true"
        ]
        if len(person) != 1 or len(public) != 1:
            raise RuntimeError("PJe did not render the public-body person options")
        fields[str(person[0]["name"])] = "J"
        fields[str(public[0]["name"])] = "true"
        fields[str(jsf.field(soup, "_nomePJ")["name"])] = body.search
        html = t.submit(t.update_url, fields, jsf.field(soup, "btnPesquisarOrgaoPublico"), read=True)
        html, row = self._body_row(html, lookup, body)
        links = row.find_all("a", onclick=True)
        if len(links) != 1:
            raise RuntimeError("PJe public-body result has no unique selection action")
        html = t.submit(t.update_url, jsf.form_fields(html, lookup), links[0], read=True)
        # The selection must show this body's CNPJ, and no other, before anything is written.
        chosen = BeautifulSoup(html, "html.parser").find("form", id=lookup)
        if chosen is None or cnpjs_in(chosen.get_text(" ", strip=True)) != [body.cnpj]:
            raise RuntimeError("PJe did not show the selected public body's CNPJ before Inserir")
        insert = jsf.field(BeautifulSoup(html, "html.parser"), "btnInserirOrgPub")
        t.submit(t.update_url, jsf.form_fields(html, lookup), insert, read=False)
        if not self.body_present(self.panel(draft), body)[0]:
            raise RuntimeError("PJe did not associate the public body with the draft")
        return True

    def _results(self, html: str, lookup: str) -> tuple[list[tuple[str, Tag]], int, Slider | None]:
        """(rows as (CNPJ, row), unreadable rows, the page slider) of one answer of the lookup, read inside its own
        form: the result grid (a ``rich-table``) and the slider after it. A row's CNPJ comes from its cells' text,
        never from its action; a row with no CNPJ, or more than one, is unreadable."""
        form = BeautifulSoup(html, "html.parser").find("form", id=lookup)
        if form is None:
            raise Inconclusive("PJe did not show the public-body lookup")
        grids = form.find_all("table", class_="rich-table")
        if len(grids) != 1 or not grids[0].get("id"):
            raise Inconclusive("PJe did not show one public-body result grid")
        rows, unreadable = [], 0
        for row in data_rows(grids[0]):
            found = cnpjs_in(row.get_text(" ", strip=True))
            if len(found) == 1:
                rows.append((found[0], row))
            else:
                unreadable += 1
        return rows, unreadable, page_slider(str(form), str(grids[0]["id"]))

    def _body_row(self, html: str, lookup: str, body: PublicBody) -> tuple[str, Tag]:
        """(the answer showing it, the one result row with the body's CNPJ), read through every page of the lookup.

        Complete only when every page the slider announces was read, each answer being the page asked for with the
        same number of pages, and no row was unreadable; a partial lookup is ``Inconclusive`` (retryable). The CNPJ
        must appear exactly once in the whole result; the selection is then made on that row's own page."""
        rows, unreadable, slider = self._results(html, lookup)
        pages = slider.pages if slider is not None else 1
        if (slider is not None and slider.page != 1) or pages > MAX_RESULT_PAGES:
            raise Inconclusive("PJe did not show the public-body lookup from its first page")
        matches = [(1, row) for cnpj, row in rows if cnpj == body.cnpj]
        current = html
        for page in range(2, pages + 1):
            current = self._goto(current, lookup, slider, page)
            rows, more, shown = self._results(current, lookup)
            unreadable += more
            if shown is None or (shown.page, shown.pages) != (page, pages):
                raise Inconclusive("PJe did not show the public-body result page asked for")
            slider = shown
            matches += [(page, row) for cnpj, row in rows if cnpj == body.cnpj]
        if unreadable:
            raise Inconclusive("PJe showed public-body results that could not be read")
        if len(matches) > 1:
            raise RuntimeError("PJe public-body lookup returned the CNPJ more than once")
        if not matches:
            raise RuntimeError("PJe public-body lookup did not return the requested CNPJ")
        page = matches[0][0]
        if pages == 1:
            return html, matches[0][1]
        current = self._goto(current, lookup, slider, page)
        rows, more, shown = self._results(current, lookup)
        found = [row for cnpj, row in rows if cnpj == body.cnpj]
        if more or shown is None or shown.page != page or len(found) != 1:
            raise Inconclusive("PJe changed the public-body result page before the selection")
        return current, found[0]

    def _goto(self, html: str, lookup: str, slider: Slider | None, page: int) -> str:
        """Move the lookup's own page slider to ``page`` (the fields of the lookup form and the slider's action)."""
        if slider is None:
            raise Inconclusive("PJe no longer shows the public-body result pages")
        t = self.t
        fields = jsf.form_fields(html, lookup)
        fields[slider.field] = str(page)
        return t.ajax(t.update_url, fields, "_viewRoot", {slider.action: slider.action}, read=True)

    def ensure_attorney(self, draft: DraftRef, attorney: Attorney, html: str | None = None) -> bool:
        """Associate the attorney (CPF, name and OAB on one row) unless present. True if it was added."""
        t = self.t
        if not all((attorney.cpf, attorney.name, attorney.oab_number, attorney.oab_state)):
            raise ValueError("Attorney CPF, name, OAB number and state are required")
        html = html if html is not None else self.panel(draft)
        grid = self.grid(html, ACTIVE)
        if attorney_present(grid, attorney):
            return False
        if not grid.complete:
            raise Inconclusive("PJe showed only part of a party panel")
        if any(row.tax_id == attorney.cpf for row in grid.rows):
            raise RuntimeError("Draft attorney CPF is present with a different name or OAB")
        toolbar = "formVincularPoloAtivo"
        html = t.submit(
            t.update_url,
            jsf.form_fields(html, toolbar),
            action_in_form(html, toolbar, "supResetarVincRepPA"),
            read=True,
        )
        soup = BeautifulSoup(html, "html.parser")
        role, value, _ = jsf.select_option(soup, "comboRepresentacao", "ADVOGADO")
        fields = jsf.form_fields(html, "formTipoRepresentacao")
        fields[str(role["name"])] = value
        html = t.submit(t.update_url, fields, role, read=True)
        soup = BeautifulSoup(html, "html.parser")
        fields = jsf.form_fields(html, "preCadastroAdvogadoForm")
        fields[str(jsf.field(soup, "preCadastroAdvogado_nrCPF")["name"])] = masked_cpf(attorney.cpf)
        html = t.submit(t.update_url, fields, jsf.field(soup, "btnPesquisarAdvogado"), read=True)
        soup = BeautifulSoup(html, "html.parser")
        name = jsf.field(soup, "dsNomeAdvogadoCivil")
        if not same_name(str(name.get("value", "")), attorney.name):
            raise RuntimeError("PJe attorney lookup did not match the expected name")
        fields[str(name["name"])] = str(name["value"])
        html = t.submit(t.update_url, fields, jsf.field(soup, "btnConfirmarCadastro"), read=False)
        soup = BeautifulSoup(html, "html.parser")
        fields = jsf.form_fields(html, "formInserirRepresentanteProcesso")
        t.submit(t.update_url, fields, jsf.field(soup, "btnInserirRepresentante"), read=False)
        if not attorney_present(self.grid(self.panel(draft), ACTIVE), attorney):
            raise RuntimeError("PJe did not associate the attorney with the author")
        return True

    @staticmethod
    def author_present(html: str, cpf: str, name: str, role: str) -> tuple[bool, bool]:
        """(present, conclusive): one active-pole row with the author's CPF, whole name and the reviewed role."""
        grid = PartiesStep.grid(html, ACTIVE)
        present = any(row.is_author(cpf, name, frozenset({role})) for row in grid.rows)
        return present, present or grid.complete
