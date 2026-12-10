"""The author party and the address selected for it.

The author is on the draft only when one active-pole row shows its CPF *and* its name: a homonym with another CPF is
another person. An existing address is reused only when its CEP *and* its number match; a row with the right CEP
and another number is not this address, so the requested one is registered instead.
"""

import logging
import re
from typing import Any, cast

from bs4 import BeautifulSoup

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing import diagnostics
from jurisync.connectors.pje.filing.parsing import party_of, same_name
from jurisync.connectors.pje.filing.parties import ACTIVE, PartiesStep, masked_cpf, party_type_step
from jurisync.connectors.pje.filing.plan import Address, Author
from jurisync.connectors.pje.filing.transport import DraftRef, Inconclusive, PjeTransport
from jurisync.core.jsf import jsf_data

log = logging.getLogger(__name__)

INSERT_FORM = "formInserirParteProcesso"
RADIO = re.compile(r"/radio-button(?:-uncheck)?_16x16\.png$")


def same_number(listed: str, expected: str) -> bool:
    return " ".join(listed.split()).casefold() == " ".join(expected.split()).casefold()


def address_rows(html: str, address: Address) -> list[tuple[Any, bool]]:
    """(selection link, selected) of each registered address with this CEP and this number."""
    table = BeautifulSoup(html, "html.parser").find(
        "table", id=re.compile(r"cadastroPartePessoaEnderecoenderecoGridTabList$")
    )
    if table is None:
        raise RuntimeError("PJe did not render the author's address list")
    rows = []
    for row in table.find_all("tr", class_="rich-table-row"):
        cells = row.find_all("td", recursive=False)
        if len(cells) < 6 or cells[2].get_text(" ", strip=True) != address.cep:
            continue
        if not same_number(cells[5].get_text(" ", strip=True), address.numero):
            continue
        links = [link for link in row.find_all("a", onclick=True) if link.find("img", src=RADIO)]
        if len(links) != 1:
            raise RuntimeError("PJe did not render the address selection action")
        image = links[0].find("img", src=RADIO)
        rows.append((links[0], image is not None and "uncheck" not in str(image.get("src", ""))))
    return rows


def insert_form_fields(html: str) -> dict[str, str]:
    """The party form's inputs in a PJe answer, without the address grid and the buttons."""
    return {
        key: value
        for key, value in jsf_data(html)[1].items()
        if key.startswith(f"{INSERT_FORM}:") and "enderecoGridTabList" not in key and "btn" not in key
    }


def author_form_fields(
    html: str, detail_fields: dict[str, str], *, strict: bool = True, include_selection: bool = True
) -> dict[str, str]:
    """Inputs PJe expects with Incluir: the address block plus four fields from the details form."""
    fields = {
        key: value
        for key, value in insert_form_fields(html).items()
        if "cadastroPartePessoaEndereco" in key or include_selection and key.endswith("_selection")
    }
    if strict and len(fields) != 8:
        raise RuntimeError("PJe returned an unexpected number of address inputs")
    for suffix in ("tpParteAlteracao", "comboParteSigilosa", "comboMoradorRua", "comboRepresentante"):
        matches = [key for key in detail_fields if key.endswith(suffix)]
        if len(matches) != 1:
            raise RuntimeError("PJe did not render one of the author's fields")
        fields[matches[0]] = detail_fields[matches[0]]
    fields.update({INSERT_FORM: INSERT_FORM, "autoScroll": ""})
    return fields


class AuthorStep:
    def __init__(self, transport: PjeTransport, parties: PartiesStep) -> None:
        self.t = transport
        self.parties = parties

    def ensure(self, draft: DraftRef, author: Author, html: str | None = None, *, inline: bool = True) -> dict:
        """Add the author unless present, then make its address the selected one. Says what changed."""
        t = self.t
        html = html if html is not None else self.parties.panel(draft)
        present, conclusive = PartiesStep.author_present(html, author.cpf, author.name, author.role)
        if present:
            changed = author.address is not None and self.ensure_address(draft, author, html)
            return {"added": False, "addressChanged": changed}
        if not conclusive:
            raise Inconclusive("PJe showed only part of a party panel")
        soup = BeautifulSoup(html, "html.parser")
        toolbar = soup.find("form", id="formVincularPoloAtivo")
        button = toolbar.find(id="addParteA") if toolbar is not None else None
        opener = button.find_parent(attrs={"onclick": True}) if button is not None else None
        if opener is None:
            raise RuntimeError("PJe active-party action was not rendered")
        html = t.submit(t.update_url, jsf.form_fields(html, "formVincularPoloAtivo"), opener, read=True)
        html = party_type_step(t, html, author.role)
        soup = BeautifulSoup(html, "html.parser")
        person = jsf.field(soup, "tipoPessoa:0")
        fields = jsf.form_fields(html, "preCadastroPessoaFisicaForm")
        fields[str(person["name"])] = "F"
        html = t.submit(t.update_url, fields, person, read=True)
        soup = BeautifulSoup(html, "html.parser")
        fields = {key: value for key, value in fields.items() if "isOrgaoPublico1" not in key}
        fields.update(
            {key: value for key, value in jsf_data(html)[1].items() if key.startswith("preCadastroPessoaFisicaForm:")}
        )
        fields[str(jsf.field(soup, "isBrasileiroSelectOneRadio:0")["name"])] = "true"
        fields[str(jsf.field(soup, "preCadastroPessoaFisica_nrCPF")["name"])] = masked_cpf(author.cpf)
        html = t.submit(t.update_url, fields, jsf.field(soup, "pesquisarDocumentoPrincipal"), read=True)
        soup = BeautifulSoup(html, "html.parser")
        if not same_name(str(jsf.field(soup, "dsNomeCivil").get("value", "")), author.name):
            raise RuntimeError("Author CPF lookup did not match the expected name")
        fields = jsf.form_fields(html, "preCadastroPessoaFisicaForm")
        html = t.submit(t.update_url, fields, jsf.field(soup, "btnConfirmarCadastro"), read=False)
        soup = BeautifulSoup(html, "html.parser")
        details = soup.find("form", id=INSERT_FORM)
        if details is None:
            raise RuntimeError("PJe did not render author details")
        if not same_name(str(jsf.field(details, "nomeDecoration:nome").get("value", "")), author.name):
            raise RuntimeError("Author details did not match the CPF lookup")
        # TRF5 shows and requires the mother's name and the birth date; TRF1 1G (live run, 12/2026) renders no
        # mother's name field. A detail the portal renders must be filled; one it does not render is not asked.
        for suffix in ("nomeGenitoraDecoration:nomeGenitora", "dataNascimentoDecoration:dataNascimentoInputDate"):
            shown = details.select(f'[name$="{suffix}"]')
            if len(shown) > 1 or (shown and not shown[0].get("value")):
                raise RuntimeError("PJe returned the author without a required detail")
        insert = jsf.field(details, "btnInserirParteProcesso")
        detail_fields = jsf.form_fields(html, INSERT_FORM)
        html = t.submit(t.update_url, detail_fields, jsf.field(soup, "enderecoUsuario_shifted", tag="table"), read=True)
        chosen = None
        if author.address is not None and inline:
            try:
                html, chosen = self._address_before_insert(html, detail_fields, author.address)
            except RuntimeError as error:
                # Nothing of the party is saved until Incluir: reload and take the separate address step.
                diagnostics.stopped(
                    log, "Inline author address failed; using the separate address step", error, logging.WARNING
                )
                return self.ensure(draft, author, self.parties.panel(draft, fresh_view=True), inline=False)
        fields = chosen if chosen is not None else author_form_fields(html, detail_fields)
        t.submit(t.update_url, fields, insert, read=False)
        panel = self.parties.panel(draft)
        if not PartiesStep.author_present(panel, author.cpf, author.name, author.role)[0]:
            raise RuntimeError("PJe did not render the author in the active-party list")
        changed = author.address is not None and self.ensure_address(draft, author, panel)
        return {"added": True, "addressChanged": changed}

    def _address_before_insert(
        self, html: str, detail_fields: dict[str, str], address: Address
    ) -> tuple[str, dict[str, str]]:
        """Enter and select the address in the insert form, so the separate editor session is not needed."""
        fields = dict(detail_fields)
        fields.update(insert_form_fields(html))
        try:
            rows = address_rows(html, address)
        except RuntimeError:
            rows = []
        if not rows:
            html, rows = self._register_address(html, fields, address)
        html = self._select(html, rows, address)
        return html, author_form_fields(html, detail_fields, strict=False)

    def _select(self, html: str, rows: list[tuple[Any, bool]], address: Address) -> str:
        if len(rows) != 1:
            raise RuntimeError("Expected one registered address with this CEP and number")
        link, selected = rows[0]
        if selected:
            return html
        container, action = jsf.ajax_event(link)  # before the form: a link without an action is a RuntimeError
        form = link.find_parent("form")
        if form is None or not form.get("id"):
            raise RuntimeError("PJe did not render the address selection action")
        t = self.t
        html = t.ajax(t.update_url, jsf.form_fields(html, str(form["id"])), container, action, read=False)
        rows = address_rows(html, address)
        if len(rows) != 1 or not rows[0][1]:
            raise RuntimeError("PJe did not select the requested author address")
        return html

    def _editor(self, draft: DraftRef, author: Author, html: str | None = None):
        """Open the author's party editor and its address tab. Reads: nothing is saved until Atualizar."""
        t = self.t
        html = html if html is not None else self.parties.panel(draft)
        active = BeautifulSoup(html, "html.parser").find(id=ACTIVE)
        if active is None:
            raise RuntimeError("PJe did not render the active-party list")
        matches = []
        for link in active.find_all("a", id=re.compile(r"gridPartesPoloAtivoEdit$")):
            row = link.find_parent("tr", class_="rich-table-row")
            parsed = party_of(row) if row is not None else None
            if parsed is not None and parsed.is_author(author.cpf, author.name, frozenset({author.role})):
                matches.append(link)
        if len(matches) != 1:
            raise RuntimeError("Expected one editable author matching name and CPF")
        container, action = jsf.ajax_event(matches[0])
        form = matches[0].find_parent("form")
        if form is None or not form.get("id"):
            raise RuntimeError("PJe did not render the author's edit action")
        html = t.ajax(t.update_url, jsf.form_fields(html, str(form["id"])), container, action, read=True)
        soup = BeautifulSoup(html, "html.parser")
        details = soup.find("form", id=INSERT_FORM)
        if details is None or not same_name(
            str(jsf.field(details, "nomeDecoration:nome").get("value", "")), author.name
        ):
            raise RuntimeError("PJe author editor did not match the expected name")
        fields = jsf.form_fields(html, INSERT_FORM)
        update_action = jsf.ajax_event(jsf.field(soup, "btnAtualizarParte"))
        html = t.submit(t.update_url, fields, jsf.field(soup, "enderecoUsuario_shifted", tag="table"), read=True)
        return html, author_form_fields(html, fields, strict=False, include_selection=False), update_action

    def address_selected(self, draft: DraftRef, author: Author, panel: str | None = None) -> bool:
        """Whether the requested address is the author's selected one. A read: it never saves."""
        if author.address is None:
            return True
        html, _, _ = self._editor(draft, author, panel)
        rows = address_rows(html, author.address)
        return len(rows) == 1 and rows[0][1]

    def ensure_address(self, draft: DraftRef, author: Author, panel: str | None = None) -> bool:
        """Make the requested address the selected one; True if anything was saved."""
        address = cast(Address, author.address)
        try:
            html, fields, update_action = self._editor(draft, author, panel)
        except RuntimeError:
            if panel is None:
                raise
            html, fields, update_action = self._editor(draft, author, self.parties.panel(draft, fresh_view=True))
        rows = address_rows(html, address)
        if len(rows) == 1 and rows[0][1]:
            return False
        if not rows:
            html, rows = self._register_address(html, fields, address)
        html = self._select(html, rows, address)
        t = self.t
        container, action = update_action
        t.ajax(t.update_url, fields, container, action, read=False)
        if not self.address_selected(draft, author):
            raise RuntimeError("PJe did not retain the selected author address after reopening the party")
        return True

    def _register_address(self, html: str, fields: dict[str, str], address: Address):
        """Enter a new address in the open party form (CEP suggestion, number, Incluir); returns (html, rows)."""
        t = self.t
        if not address.numero.strip():
            raise ValueError("The address number is required to add a new address")
        soup = BeautifulSoup(html, "html.parser")
        cep_input = jsf.field(soup, "cadastroPartePessoaEnderecoCEP")
        cep_id = str(cep_input["id"])
        script = next(
            (
                s.get_text()
                for s in soup.find_all("script")
                if "new RichFaces.Suggestion" in s.get_text() and cep_id in s.get_text()
            ),
            "",
        )
        suggestion = re.search(
            r"new RichFaces\.Suggestion\('" + INSERT_FORM + "','" + re.escape(cep_id) + r"','([^']+)'", script
        )
        if suggestion:
            script = script[suggestion.start() :]
        container = re.search(r"'containerId':'([^']+)'", script)
        selection = re.search(r"'onselect':function.*?'similarityGroupingId':'([^']+)'", script, re.S)
        if not (suggestion and container and selection):
            raise RuntimeError("PJe did not render the CEP suggestion action")
        suggestion_id = suggestion.group(1)
        fields[str(cep_input["name"])] = address.cep
        html = t.ajax(
            t.update_url,
            fields,
            container.group(1),
            {suggestion_id: suggestion_id, "ajaxSingle": suggestion_id, "inputvalue": address.cep},
            read=True,
        )
        entries = BeautifulSoup(html, "html.parser").find_all("tr", class_="richfaces_suggestionEntry")
        if len(entries) != 1:
            raise RuntimeError("PJe CEP lookup did not return one selectable address; manual review required")
        fields[f"{suggestion_id}_selection"] = "0"
        html = t.ajax(
            t.update_url,
            fields,
            container.group(1),
            {selection.group(1): selection.group(1), "ajaxSingle": suggestion_id},
            read=True,
        )
        soup = BeautifulSoup(html, "html.parser")
        shown = re.sub(r"\D", "", str(jsf.field(soup, "cadastroPartePessoaEnderecoCEP").get("value", "")))
        if shown != re.sub(r"\D", "", address.cep):
            raise RuntimeError("PJe selected a different CEP")
        fields.update(insert_form_fields(html))
        for suffix, value in (
            ("cadastroPartePessoaEndereconumeroEndereco", address.numero.strip()),
            ("cadastroPartePessoaEnderecocomplemento", address.complemento),
        ):
            fields[str(jsf.field(soup, suffix)["name"])] = value
        save = jsf.field(soup, "cadastroPartePessoaEnderecobtnGravarEndereco")
        html = t.submit(t.update_url, fields, save, read=False)
        rows = address_rows(html, address)
        fields.update({key: value for key, value in jsf_data(html)[1].items() if key in fields})
        return html, rows
