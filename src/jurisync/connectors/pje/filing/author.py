"""The author party and the address selected for it.

The author is on the draft only when one active-pole row shows its CPF *and* its name: a homonym with another CPF is
another person. An existing address is reused only when its CEP *and* its number match; a row with the right CEP
and another number is not this address, so the requested one is registered instead.
"""

import logging
import re
from collections.abc import Callable
from typing import Any, cast

from bs4 import BeautifulSoup, Tag

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing import diagnostics
from jurisync.connectors.pje.filing.catalog import AUTHORITY_OCCURRENCE, PARTY_FORM, PARTY_SCALARS, PERSON_ENTRY
from jurisync.connectors.pje.filing.flat import bound_input, bound_matches, bound_value, suggested
from jurisync.connectors.pje.filing.parsing import PartyRow, normalized, party_of, same_name
from jurisync.connectors.pje.filing.parties import POLES, PartiesStep, masked_cpf, merged
from jurisync.connectors.pje.filing.plan import Address, Author
from jurisync.connectors.pje.filing.transport import DraftRef, Inconclusive, PjeTransport
from jurisync.core.errors import InputError
from jurisync.core.jsf import jsf_data

log = logging.getLogger(__name__)

INSERT_FORM = "formInserirParteProcesso"
RADIO = re.compile(r"/radio-button(?:-uncheck)?_16x16\.png$")


def same_number(listed: str, expected: str) -> bool:
    return " ".join(listed.split()).casefold() == " ".join(expected.split()).casefold()


def address_rows(html: str, address: Address) -> list[tuple[Any, bool]]:
    """(selection link, selected) of each registered address with this CEP and this number."""
    table = BeautifulSoup(html, "html.parser").find(
        "table", id=re.compile(r"(?:cadastroPartePessoaEndereco|idCadastroPPJ)enderecoGridTabList$")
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
        expected = ((3, address.logradouro), (4, address.bairro), (6, address.complemento))
        if any(
            value is not None
            and (len(cells) <= column or not same_number(cells[column].get_text(" ", strip=True), value))
            for column, value in expected
        ):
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
    def __init__(
        self, transport: PjeTransport, parties: PartiesStep, on_change: Callable[[str], None] | None = None
    ) -> None:
        self.t = transport
        self.parties = parties
        self.on_change = on_change

    def ensure(self, draft: DraftRef, author: Author, html: str | None = None, *, inline: bool = True) -> dict:
        """Add the author unless present, then make its address the selected one. Says what changed."""
        t = self.t
        html = html if html is not None else self.parties.panel(draft)
        panel_id = POLES[author.pole][0]
        grid = self.parties.grid(html, panel_id)
        if any(self.matches(row, author) for row in grid.rows):
            changed = author.address is not None and self.ensure_address(draft, author, html)
            return {"added": False, "addressChanged": changed}
        if not grid.complete:
            raise Inconclusive("PJe showed only part of a party panel")
        html = self.parties.open_person(html, author.pole, author.role)
        form = "preCadastroParticipantePessoaFisicaForm" if author.pole == "outros" else "preCadastroPessoaFisicaForm"
        soup = BeautifulSoup(html, "html.parser")
        person = self._radio(soup, "tipoPessoa", author.kind)
        fields = jsf.form_fields(html, form)
        fields[str(person["name"])] = str(person["value"])
        html = t.submit(t.update_url, fields, person, read=True)
        soup = BeautifulSoup(html, "html.parser")
        fields = {key: value for key, value in fields.items() if "isOrgaoPublico1" not in key}
        fields = merged(fields, html, form)
        entry = dict(author.entry)
        if (
            author.kind == "A"
            or entry.get("parte.brasileiro") is False
            or entry.get("parte.nao_individualizada") is True
        ):
            return self._ensure_entry(draft, author, html, fields, form)
        if entry.get("parte.nao_individualizada") is False:
            control = PERSON_ENTRY["parte.nao_individualizada"][0]
            if checkbox := soup.select_one(f'[name$=":{control}"][checked]'):
                fields.pop(str(checkbox["name"]), None)
                html = t.submit(t.update_url, fields, checkbox, read=True)
                fields = merged(fields, html, form)
                soup = BeautifulSoup(html, "html.parser")
        if author.cpf:
            brazilian = self._radio(soup, "isBrasileiroSelectOneRadio", "true")
            fields[str(brazilian["name"])] = "true"
            document = jsf.field(soup, "_nrCPF")
            number = masked_cpf(author.cpf)
        else:
            private = self._radio(soup, "isOrgaoPublico1SelectOneRadio", "false")
            fields[str(private["name"])] = "false"
            html = t.submit(t.update_url, fields, private, read=True)
            fields = merged(fields, html, form)
            soup = BeautifulSoup(html, "html.parser")
            document = jsf.field(soup, "_nrCPJ")
            cnpj = author.tax_id
            number = f"{cnpj[:2]}.{cnpj[2:5]}.{cnpj[5:8]}/{cnpj[8:12]}-{cnpj[12:]}"
        fields[str(document["name"])] = number
        html = t.submit(t.update_url, fields, jsf.field(soup, "pesquisarDocumentoPrincipal"), read=True)
        soup = BeautifulSoup(html, "html.parser")
        name_control = "dsNomeCivil" if author.cpf else "dsNomePJ"
        if not same_name(str(jsf.field(soup, name_control).get("value", "")), author.name):
            raise RuntimeError("Person lookup did not match the expected name")
        fields = jsf.form_fields(html, form, previous=fields)
        html = t.submit(t.update_url, fields, jsf.field(soup, "btnConfirmarCadastro"), read=False)
        soup = BeautifulSoup(html, "html.parser")
        details = soup.find("form", id=INSERT_FORM)
        if details is None:
            panel = self.parties.panel(draft)
            if self.present(panel, author):
                changed = author.address is not None and self.ensure_address(draft, author, panel)
                return {"added": True, "addressChanged": changed}
            raise RuntimeError("PJe did not render party details")
        insert = jsf.field(details, "btnInserirParteProcesso")
        detail_fields = jsf.form_fields(html, INSERT_FORM)
        if author.kind == "J":
            self._pj_representation(html, author, detail_fields)
        if not author.cpf or author.pole != "ativo":
            self._insert_with_address_flag(html, detail_fields, insert, author)
            panel = self.parties.panel(draft)
            if not self.present(panel, author):
                raise RuntimeError("PJe did not render the requested person in the party list")
            changed = author.address is not None and self.ensure_address(draft, author, panel)
            return {"added": True, "addressChanged": changed}
        if not same_name(str(jsf.field(details, "nomeDecoration:nome").get("value", "")), author.name):
            raise RuntimeError("Author details did not match the CPF lookup")
        # TRF5 shows and requires the mother's name and the birth date; TRF1 1G (live run, 12/2026) renders no
        # mother's name field. A detail the portal renders must be filled; one it does not render is not asked.
        for suffix in ("nomeGenitoraDecoration:nomeGenitora", "dataNascimentoDecoration:dataNascimentoInputDate"):
            shown = details.select(f'[name$="{suffix}"]')
            if len(shown) > 1 or (shown and not shown[0].get("value")):
                raise RuntimeError("PJe returned the author without a required detail")
        html = t.submit(t.update_url, detail_fields, jsf.field(soup, "enderecoUsuario_shifted", tag="table"), read=True)
        chosen = None
        if t.portal.key == "tjmg-pje-1g":
            if author.address is None:
                raise InputError("Informe o endereço cadastrado do autor no TJMG.")
            # The selection response contains only the grid. Keep the original form inputs.
            self._select(html, address_rows(html, author.address), author.address)
        elif author.address is not None and inline:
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
        if not self.present(panel, author):
            raise RuntimeError("PJe did not render the author in the active-party list")
        changed = author.address is not None and self.ensure_address(draft, author, panel)
        return {"added": True, "addressChanged": changed}

    @staticmethod
    def _pj_representation(html: str, author: Author, fields: dict[str, str]) -> None:
        """No TJBA, a representação da PJ pode ser obrigatória já antes de Incluir."""
        field_id = "parte.procuradoria_defensoria"
        _, aliases = PARTY_SCALARS[field_id]
        wanted = dict(author.fields).get(field_id)
        if wanted is not None:
            name, value, _ = bound_input(html, PARTY_FORM, aliases, "choice", wanted, field_id)
            fields[name] = value
            return
        soup = BeautifulSoup(html, "html.parser")
        control = soup.select_one(f'#{PARTY_FORM} select[name$=":{aliases[0]}"]:not([disabled])')
        if control is None or fields.get(str(control["name"])) not in (None, "", jsf.NO_SELECTION):
            return
        label = soup.find("label", attrs={"for": str(control.get("id") or "")})
        if control.has_attr("required") or isinstance(label, Tag) and "*" in label.get_text():
            raise InputError(f"{field_id}: o PJe exige escolher uma opção do cadastro antes de incluir esta PJ.")

    def _insert_with_address_flag(self, html: str, fields: dict[str, str], insert: Tag, person: Author) -> None:
        field_id = "parte.endereco_desconhecido"
        wanted = dict(person.fields).get(field_id)
        if isinstance(wanted, bool):
            t = self.t
            _, choices = PARTY_SCALARS[field_id]
            if bound_value(html, PARTY_FORM, choices) is None:
                tab = jsf.field(BeautifulSoup(html, "html.parser"), "enderecoUsuario_shifted", tag="table")
                html = t.submit(t.update_url, fields, tab, read=True)
                fields.update(insert_form_fields(html))
            if not bound_matches(html, PARTY_FORM, choices, "boolean", wanted):
                name, value, action = bound_input(html, PARTY_FORM, choices, "boolean", wanted, field_id)
                if wanted:
                    fields[name] = value
                else:
                    fields.pop(name, None)
                answer = t.submit(t.update_url, fields, action, read=True)
                fields.update(insert_form_fields(answer))
                if not bound_matches(answer, PARTY_FORM, choices, "boolean", wanted):
                    raise Inconclusive("O PJe não mostrou a marca de endereço desconhecido antes da inclusão.")
                if new_form := BeautifulSoup(answer, "html.parser").find("form", id=PARTY_FORM):
                    insert = jsf.field(new_form, "btnInserirParteProcesso")
        self.t.submit(self.t.update_url, fields, insert, read=False)

    def _ensure_entry(
        self, draft: DraftRef, author: Author, html: str, fields: dict[str, str], form: str
    ) -> dict[str, bool]:
        t = self.t
        entry = dict(author.entry)
        requested: dict[str, str] = {}
        if author.kind == "J":
            private = self._radio(BeautifulSoup(html, "html.parser"), "isOrgaoPublico1SelectOneRadio", "false")
            fields[str(private["name"])] = "false"
            html = t.submit(t.update_url, fields, private, read=True)
            fields = merged(fields, html, form)
        for field_id, (suffix, kind) in PERSON_ENTRY.items():
            if field_id not in entry:
                continue
            value = entry[field_id]
            name, raw, control = bound_input(html, form, (suffix,), kind, value, field_id)
            if control.get("type") == "checkbox" and value is False:
                fields.pop(name, None)
                if not control.has_attr("checked"):
                    continue
            else:
                fields[name] = raw
                requested[name] = raw
            if kind == "lookup":
                occurrence = entry.get(AUTHORITY_OCCURRENCE)
                result = suggested(
                    t,
                    html,
                    control,
                    fields,
                    raw,
                    field_id,
                    exact_label=True,
                    occurrence=int(occurrence) if occurrence is not None else None,
                )
                if result is None:
                    raise Inconclusive("O PJe não mostrou a seleção da autoridade consultada.")
                html = result
            elif "similarityGroupingId" in str(control.get("onchange") or control.get("onclick") or ""):
                html = t.submit(t.update_url, fields, control, read=True)
            else:
                continue
            fields = {**merged(fields, html, form), **requested}
        soup = BeautifulSoup(html, "html.parser")
        if entry.get("parte.brasileiro") is False:
            html = t.submit(t.update_url, fields, jsf.field(soup, "pesquisarDocumentoPrincipal"), read=True)
            soup = BeautifulSoup(html, "html.parser")
            fields = {**merged(fields, html, form), **requested}
        name_controls = soup.select('[name$=":dsNomeCivil"],[name$=":dsNomeDocAlternativo"],[name$=":dsNomeAlcunha"]')
        for control in name_controls:
            shown = str(control.get("value") or "")
            if shown and control.has_attr("readonly") and not same_name(shown, author.name):
                raise Inconclusive("A identidade encontrada pelo PJe diverge da parte pedida.")
            if not shown and not control.has_attr("readonly"):
                fields.setdefault(str(control["name"]), author.name)
        confirm = jsf.field(soup, "btnConfirmarCadastro")
        html = t.submit(t.update_url, fields, confirm, read=False)
        details = BeautifulSoup(html, "html.parser").find("form", id=INSERT_FORM)
        if isinstance(details, Tag):
            self._insert_with_address_flag(
                html, jsf.form_fields(html, INSERT_FORM), jsf.field(details, "btnInserirParteProcesso"), author
            )
        panel = self.parties.panel(draft)
        if not self.present(panel, author):
            raise Inconclusive("O PJe não mostrou a parte identificada na grade do polo.")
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

    @staticmethod
    def _radio(soup: BeautifulSoup, suffix: str, value: str) -> Tag:
        matches = soup.select(f'input[name$=":{suffix}"][value="{value}"]:not([disabled])')
        if len(matches) != 1:
            raise RuntimeError(f"PJe did not offer the requested option for {suffix}")
        return matches[0]

    @staticmethod
    def matches(row: PartyRow, author: Author) -> bool:
        if row.oab is not None:
            return False
        entry = dict(author.entry)
        if (
            entry.get("parte.brasileiro") is False
            or entry.get("parte.nao_individualizada") is True
            or author.kind == "A"
        ):
            return (
                normalized(row.role) == normalized(author.role)
                and same_name(row.name, author.name)
                and normalized(row.tax_id) == normalized(author.tax_id)
                and (entry.get("parte.brasileiro") is not False or row.document_kind == "PASSAPORTE")
            )
        return row.is_author(author.tax_id, author.name, frozenset({author.role}))

    def present(self, panel: str, author: Author) -> bool:
        return any(self.matches(row, author) for row in self.parties.grid(panel, POLES[author.pole][0]).rows)

    def entry_selected(self, draft: DraftRef, author: Author) -> bool:
        """The grid proves the identity; the edit form must retain the additional identification fields."""
        checked_in_grid = {
            "parte.brasileiro",
            "parte.nao_individualizada",
            "parte.passaporte",
            "parte.alcunha",
            "parte.autoridade",
            AUTHORITY_OCCURRENCE,
            "parte.numero_documento_alternativo",
            "parte.nome_documento_alternativo",
        }
        expected = {key: value for key, value in author.entry if key not in checked_in_grid}
        if not expected:
            return True
        html = self.editor(draft, author)
        for field_id, value in expected.items():
            control, kind = PERSON_ENTRY[field_id]
            if not bound_matches(html, INSERT_FORM, (control,), kind, value):
                return False
        return True

    def editor(self, draft: DraftRef, author: Author, html: str | None = None) -> str:
        """Open the matching person's editor without persisting any fields."""
        t = self.t
        html = html if html is not None else self.parties.panel(draft)
        panel, _, _, _, edit = POLES[author.pole]
        area = BeautifulSoup(html, "html.parser").find(id=panel)
        if not isinstance(area, Tag):
            raise RuntimeError("PJe did not render the requested pole")
        matches = []
        for link in area.find_all("a", id=re.compile(rf":{edit}$")):
            row = link.find_parent("tr", class_="rich-table-row")
            parsed = party_of(row) if row is not None else None
            if parsed is not None and self.matches(parsed, author):
                matches.append(link)
        if len(matches) != 1:
            raise RuntimeError("Expected one editable party matching name, tax ID and role")
        form = matches[0].find_parent("form")
        if not isinstance(form, Tag) or not form.get("id"):
            raise RuntimeError("PJe did not render the party's edit action")
        return t.submit(t.update_url, jsf.form_fields(html, str(form["id"])), matches[0], read=True)

    def _editor(self, draft: DraftRef, author: Author, html: str | None = None):
        html = self.editor(draft, author, html)
        soup = BeautifulSoup(html, "html.parser")
        fields = jsf.form_fields(html, INSERT_FORM)
        update_action = jsf.ajax_event(jsf.field(soup, "btnAtualizarParte"))
        html = self.t.submit(
            self.t.update_url, fields, jsf.field(soup, "enderecoUsuario_shifted", tag="table"), read=True
        )
        if author.cpf and author.pole == "ativo":
            fields = author_form_fields(html, fields, strict=False, include_selection=False)
        return html, fields, update_action

    def address_selected(self, draft: DraftRef, author: Author, panel: str | None = None) -> bool:
        """Whether the requested address is the author's selected one. A read: it never saves."""
        if author.address is None:
            return True
        html, _, _ = self._editor(draft, author, panel)
        rows = address_rows(html, author.address)
        return len(rows) == 1 and rows[0][1] and self._address_details_match(html, rows[0][0], author.address)

    def _address_details_match(self, html: str, link: Tag, address: Address) -> bool:
        expected = (
            ("nomeEstado", "text", address.uf),
            ("nomeCidade", "text", address.cidade),
            ("inCorrespondencia", "boolean", address.correspondencia),
        )
        if all(value is None for _, _, value in expected):
            return True
        detail = self._address_details(html, link)
        return all(
            value is None or bound_matches(detail, PARTY_FORM, self._address_controls(suffix), kind, value)
            for suffix, kind, value in expected
        )

    @staticmethod
    def _address_controls(suffix: str) -> tuple[str, ...]:
        return f"cadastroPartePessoaEndereco{suffix}", f"idCadastroPPJ{suffix}"

    def _address_details(self, html: str, link: Tag) -> str:
        row = link.find_parent("tr")
        edit = row.find("a", title="Editar", onclick=True) if row is not None else None
        form = edit.find_parent("form") if isinstance(edit, Tag) else None
        if not isinstance(edit, Tag) or not isinstance(form, Tag) or not form.get("id"):
            raise Inconclusive("O PJe não mostrou a edição para conferir os dados adicionais do endereço")
        return self.t.submit(self.t.update_url, jsf.form_fields(html, str(form["id"])), edit, read=True)

    def _update_correspondence(self, html: str, link: Tag, address: Address) -> bool:
        detail = self._address_details(html, link)
        if any(
            value is not None and not bound_matches(detail, PARTY_FORM, self._address_controls(suffix), "text", value)
            for suffix, value in (("nomeEstado", address.uf), ("nomeCidade", address.cidade))
        ):
            raise InputError("parte.endereco: UF ou cidade do endereço cadastrado diverge do pedido.")
        value = address.correspondencia
        controls = self._address_controls("inCorrespondencia")
        if value is None or bound_matches(detail, PARTY_FORM, controls, "boolean", value):
            return False
        field_id = "parte.endereco.correspondencia"
        name, posted, _ = bound_input(detail, PARTY_FORM, controls, "boolean", value, field_id)
        fields = jsf.form_fields(detail, PARTY_FORM)
        if value:
            fields[name] = posted
        else:
            fields.pop(name, None)
        save = jsf.field(BeautifulSoup(detail, "html.parser"), "btnAtualizarEndereco")
        self.t.submit(self.t.update_url, fields, save, read=False)
        if self.on_change is not None:
            self.on_change(field_id)
        return True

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
        if self.t.portal.key == "tjmg-pje-1g":
            if len(rows) != 1 or not rows[0][1]:
                raise Inconclusive("O TJMG não confirmou o endereço já cadastrado do autor.")
            return False
        if len(rows) == 1 and rows[0][1]:
            if all(value is None for value in (address.uf, address.cidade, address.correspondencia)):
                return False
            changed = self._update_correspondence(html, rows[0][0], address)
            if changed and not self.address_selected(draft, author):
                raise Inconclusive("O PJe não reteve a marca de correspondência do endereço.")
            return changed
        if len(rows) == 1 and address.correspondencia is not None:
            self._update_correspondence(html, rows[0][0], address)
            html, fields, update_action = self._editor(draft, author)
            rows = address_rows(html, address)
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
        soup = BeautifulSoup(html, "html.parser")
        cep_input = jsf.field(soup, "CEP")
        prefix = (
            "idCadastroPPJ" if str(cep_input["name"]).endswith("idCadastroPPJCEP") else "cadastroPartePessoaEndereco"
        )
        posted = {INSERT_FORM: INSERT_FORM, "autoScroll": "", str(cep_input["name"]): address.cep}
        changed = ["parte.endereco.cep"]
        found = suggested(t, html, cep_input, posted, address.cep, "parte.endereco.cep", by_label=False)
        if found is None:
            raise RuntimeError("PJe did not render the CEP suggestion action")
        html = found
        soup = BeautifulSoup(html, "html.parser")
        shown = re.sub(r"\D", "", str(jsf.field(soup, f"{prefix}CEP").get("value", "")))
        if shown != re.sub(r"\D", "", address.cep):
            raise RuntimeError("PJe selected a different CEP")
        for key, suffix, kind, value in (
            ("numero", "numeroEndereco", "text", address.numero or None),
            ("complemento", "complemento", "text", address.complemento),
            ("bairro", "nomeBairro", "text", address.bairro),
            ("logradouro", "nomeLogradouro", "text", address.logradouro),
            ("uf", "nomeEstado", "text", address.uf),
            ("cidade", "nomeCidade", "text", address.cidade),
            ("correspondencia", "inCorrespondencia", "boolean", address.correspondencia),
        ):
            controls = (prefix + suffix,)
            if value is None or bound_matches(html, PARTY_FORM, controls, kind, value):
                continue
            name, raw, _ = bound_input(html, PARTY_FORM, controls, kind, value, f"parte.endereco.{key}")
            posted[name] = raw
            changed.append(f"parte.endereco.{key}")
        save = jsf.field(soup, f"{prefix}btnGravarEndereco")
        html = t.submit(t.update_url, posted, save, read=False)
        rows = address_rows(html, address)
        if rows and self.on_change is not None:
            for field_id in changed:
                self.on_change(field_id)
        fields.update({key: value for key, value in jsf_data(html)[1].items() if key in fields})
        return html, rows
