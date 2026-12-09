"""Parties other than the author: public bodies (passive pole and other participants) and the attorney.

A party counts as present only when one row of its own panel shows its exact CPF/CNPJ and its name, so a homonym or
a body with another number never stands in for it.
"""

import re
from typing import cast

from bs4 import BeautifulSoup

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.parsing import action_in_form, has_identifier, has_party, name_matches, pole_rows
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


def attorney_present(rows: list[str], attorney: Attorney) -> bool:
    oab = re.compile(rf"\bOAB\s*{re.escape(attorney.oab_state)}\s*0*{re.escape(attorney.oab_number)}\b", re.I)
    return any(
        has_identifier(row, attorney.cpf) and name_matches(row, attorney.name) and oab.search(row) for row in rows
    )


class PartiesStep:
    def __init__(self, transport: PjeTransport) -> None:
        self.t = transport

    def panel(self, draft: DraftRef) -> str:
        return self.t.open_tab(draft, "tabPartes")

    @staticmethod
    def rows(html: str, panel_id: str) -> tuple[list[str], bool]:
        found = pole_rows(html, panel_id)
        if found is None:
            return [], True  # PJe omits an empty pole's panel
        return found

    def body_present(self, html: str, body: PublicBody) -> tuple[bool, bool]:
        """(present, conclusive) for a public body in its panel; a role, when given, must be on the same row."""
        rows, complete = self.rows(html, PASSIVE if body.role is None else OTHERS)
        present = any(
            has_identifier(row, body.cnpj) and (body.role is None or body.role.casefold() in row.casefold())
            for row in rows
        )
        return present, present or complete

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
        row = self._body_row(html, fields, body)
        links = row.find_all("a", onclick=True)
        if len(links) != 1:
            raise RuntimeError("PJe public-body result has no unique selection action")
        html = t.submit(t.update_url, fields, links[0], read=True)
        insert = jsf.field(BeautifulSoup(html, "html.parser"), "btnInserirOrgPub")
        t.submit(t.update_url, fields, insert, read=False)
        if not self.body_present(self.panel(draft), body)[0]:
            raise RuntimeError("PJe did not associate the public body with the draft")
        return True

    def _body_row(self, html: str, fields: dict[str, str], body: PublicBody):
        """The one result row with the body's CNPJ, through every page of the lookup."""
        t = self.t
        soup = BeautifulSoup(html, "html.parser")
        slider = next((s.get_text() for s in soup.find_all("script") if "new Richfaces.Slider" in s.get_text()), "")
        pages, slider_id = 1, None
        if slider:
            slider = slider.replace("\\'", "'")
            slider_id = re.search(r'new Richfaces\.Slider\("([^"]+)"', slider)
            maximum = re.search(r"'maxValue':'(\d+)'", slider)
            if not slider_id or not maximum:
                raise RuntimeError("PJe public-body result pager could not be read")
            pages = int(maximum.group(1))
            if pages > MAX_RESULT_PAGES:
                raise RuntimeError("PJe public-body lookup has too many result pages")
        for page in range(1, pages + 1):
            rows = [row for row in soup.find_all("tr") if has_identifier(row.get_text(" ", strip=True), body.cnpj)]
            if len(rows) == 1:
                return rows[0]
            if len(rows) > 1:
                raise RuntimeError("PJe public-body lookup returned the CNPJ more than once")
            if page == pages or slider_id is None:
                break
            fields[slider_id.group(1)] = str(page + 1)
            html = t.submit(t.update_url, fields, {"onchange": slider}, read=True)
            soup = BeautifulSoup(html, "html.parser")
        raise RuntimeError("PJe public-body lookup did not return the requested CNPJ")

    def ensure_attorney(self, draft: DraftRef, attorney: Attorney, html: str | None = None) -> bool:
        """Associate the attorney (CPF, name and OAB on one row) unless present. True if it was added."""
        t = self.t
        if not all((attorney.cpf, attorney.name, attorney.oab_number, attorney.oab_state)):
            raise ValueError("Attorney CPF, name, OAB number and state are required")
        html = html if html is not None else self.panel(draft)
        rows, complete = self.rows(html, ACTIVE)
        if attorney_present(rows, attorney):
            return False
        if not complete:
            raise Inconclusive("PJe showed only part of a party panel")
        if any(has_identifier(row, attorney.cpf) for row in rows):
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
        if not name_matches(str(name.get("value", "")), attorney.name):
            raise RuntimeError("PJe attorney lookup did not match the expected name")
        fields[str(name["name"])] = str(name["value"])
        html = t.submit(t.update_url, fields, jsf.field(soup, "btnConfirmarCadastro"), read=False)
        soup = BeautifulSoup(html, "html.parser")
        fields = jsf.form_fields(html, "formInserirRepresentanteProcesso")
        t.submit(t.update_url, fields, jsf.field(soup, "btnInserirRepresentante"), read=False)
        if not attorney_present(self.rows(self.panel(draft), ACTIVE)[0], attorney):
            raise RuntimeError("PJe did not associate the attorney with the author")
        return True

    @staticmethod
    def author_present(html: str, cpf: str, name: str) -> tuple[bool, bool]:
        """(present, conclusive): one active-pole row with the author's CPF and name."""
        rows, complete = PartiesStep.rows(html, ACTIVE)
        present = has_party(rows, cpf, name)
        return present, present or complete
