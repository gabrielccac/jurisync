"""Parties other than the author: public bodies (passive pole and other participants) and the attorney.

The party grid identifies a public body by its CNPJ and role in the correct pole. The attorney's row is checked by
CPF, name, role and OAB.
"""

import re
from dataclasses import dataclass, replace

from bs4 import BeautifulSoup, Tag

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.parsing import (
    PartyGrid,
    PartyRow,
    action_in_form,
    data_rows,
    normalized,
    party_grid,
    party_of,
    same_name,
)
from jurisync.connectors.pje.filing.plan import Attorney, PublicBody, RepresentedParty, digits
from jurisync.connectors.pje.filing.transport import DraftRef, Inconclusive, PjeTransport
from jurisync.core.errors import InputError
from jurisync.core.filing import FilingNeedsHuman
from jurisync.core.jsf import jsf_data

ACTIVE = "poloAtivoDatalistDiv"
PASSIVE = "poloPassivoDatalistDiv"
OTHERS = "outrosParticipantesDatalistDiv"
POLES = {
    "ativo": (ACTIVE, "formVincularPoloAtivo", "A", "PA", "gridPartesPoloAtivoEdit"),
    "passivo": (PASSIVE, "formVincularPoloPassivo", "P", "PP", "gridPartesPoloPassivoEdit"),
    "outros": (OTHERS, "formVincularOutrosParticipantes", "T", "OP", "gridPartesOutrosParticipantesEdit"),
}
MAX_RESULT_PAGES = 20


def party_type_step(transport: PjeTransport, html: str, role: str) -> str:
    """The party form after its type step; ``html`` itself when there is none.

    TRF1 1G (live run, 12/2026) opens "Associar parte ao processo" with a first step, "Tipo da Parte" (AUTOR, RÉU,
    LITISCONSORTE...), and renders the person form only after one is chosen; TRF5 renders the person form at once.
    When the step is shown, the option whose label is ``role`` (accents and case aside) is chosen; none, or two, is
    refused: another type would put the party in the wrong role."""
    soup = BeautifulSoup(html, "html.parser")
    person_rendered = soup.find("input", attrs={"name": re.compile(r":tipoPessoa$")}) is not None
    container = soup.find(id="regionAssociarParte") or soup.find(id="mpAssociarParteProcessoContainer")
    select = container.find("select") if isinstance(container, Tag) else None
    if not isinstance(select, Tag):
        return html
    form = select.find_parent("form")
    wanted = normalized(role)
    options = [o for o in select.find_all("option") if normalized(o.get_text(" ", strip=True)) == wanted]
    if not isinstance(form, Tag) or not form.get("id") or len(options) != 1:
        raise InputError("parte.papel: o seletor do PJe não oferece esse papel para a classe e o polo")
    options = [option for option in options if not option.has_attr("disabled")]
    if not options or select.has_attr("disabled"):
        raise InputError("parte.papel: o seletor do PJe mostra a opção desabilitada")
    if person_rendered and (options[0].has_attr("selected") or not select.get("onchange")):
        return html
    fields = jsf.form_fields(html, str(form["id"]))
    fields[str(select["name"])] = str(options[0].get("value", ""))
    return transport.submit(transport.update_url, fields, select, read=True)


REPRESENTATIVE_FORM = "formInserirRepresentanteProcesso"
REPRESENTED = f"{REPRESENTATIVE_FORM}:checkTipoRepresentacao"
ADDRESS_REQUIRED = normalized("Selecione ao menos um endereço para utilizar no processo")
RADIO = re.compile(r"radio-button(-uncheck)?_16x16\.png$")


def representative_addresses(html: str) -> list[tuple[Tag, bool]]:
    """(selection link, selected) of each registered address in the representative's address tab."""
    table = BeautifulSoup(html, "html.parser").find(
        "table", id=re.compile(rf"{REPRESENTATIVE_FORM}:.*enderecoGridTabList$")
    )
    if not isinstance(table, Tag):
        raise RuntimeError("PJe did not render the attorney's address list")
    rows = []
    for row in table.find_all("tr", class_="rich-table-row"):
        links = [link for link in row.find_all("a", onclick=True) if link.find("img", src=RADIO)]
        if len(links) != 1:
            raise RuntimeError("PJe did not render the address selection action")
        image = links[0].find("img", src=RADIO)
        rows.append((links[0], image is not None and "uncheck" not in str(image.get("src", ""))))
    return rows


def attorney_listed(soup: BeautifulSoup, attorney: Attorney) -> bool:
    """Whether the attorney lookup's table (TRF1 1G) lists exactly this attorney: one row, with its name, CPF and OAB
    number."""
    table = soup.find("table", id=re.compile(r"preCadastroAdvogadoForm:table$"))
    if not isinstance(table, Tag):
        return False
    rows = table.find_all("tr", class_="rich-table-row")
    if len(rows) != 1:
        return False
    cells = [cell.get_text(" ", strip=True) for cell in rows[0].find_all("td", recursive=False)]
    if len(cells) < 3:
        return False
    digits = re.sub(r"\D", "", cells[1])
    oab = re.sub(r"\D", "", cells[2]).lstrip("0")
    return (
        same_name(cells[0], attorney.name)
        and digits == re.sub(r"\D", "", attorney.cpf)
        and oab == re.sub(r"\D", "", attorney.oab_number).lstrip("0")
    )


def masked_cpf(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    if len(digits) != 11:
        raise ValueError("CPF must have 11 digits")
    return f"{digits[:3]}.{digits[3:6]}.{digits[6:9]}-{digits[9:]}"


@dataclass(frozen=True)
class LookupSlider:
    """The page slider of the public-body lookup (a ``rich:inputNumberSlider`` in the lookup's region)."""

    field: str  # the input that holds the page number
    onchange: str  # the A4J submit its change sends
    page: int
    pages: int


def region(html: str, lookup: str) -> Tag:
    """Where an answer of the lookup is read: its ``<form>`` when it came whole, otherwise the partial A4J answer
    itself (TRF5 sends the lookup's region without the form, every id carrying the form's ``lookup:`` prefix)."""
    soup = BeautifulSoup(html, "html.parser")
    form = soup.find("form", id=lookup)
    return form if isinstance(form, Tag) else soup


def merged(fields: dict[str, str], html: str, lookup: str) -> dict[str, str]:
    """The lookup form's fields (from the page that had the form) with those the answer's region carries."""
    shown = jsf_data(str(region(html, lookup)))[1]
    return {**fields, **{name: value for name, value in shown.items() if name.startswith(f"{lookup}:")}}


def row_index(row: Tag, grid: str) -> int | None:
    """The row's index in its grid, from its cells' ids (``<grid>:<index>:...``); None when they disagree."""
    found = {
        int(match.group(1))
        for cell in row.find_all(True, id=True)
        if (match := re.match(rf"{re.escape(grid)}:(\d+):", str(cell["id"])))
    }
    return found.pop() if len(found) == 1 else None


def row_of(area: Tag, grid: str, index: int) -> Tag | None:
    table = area.find("table", id=grid)
    rows = [row for row in data_rows(table) if row_index(row, grid) == index] if isinstance(table, Tag) else []
    return rows[0] if len(rows) == 1 else None


CHECKED = re.compile(r"/radio-button_16x16\.png$")
UNCHECKED = re.compile(r"/radio-button-uncheck_16x16\.png$")


def selection_shows(html: str, lookup: str, grid: str, index: int, cnpj: str) -> bool:
    """Whether the selection's answer marks exactly the chosen row, and that row shows the body's CNPJ alone.

    TRF5 (live run, 12/2026) answers the selection with the result rows again, each with a radio icon: the chosen
    one ``radio-button_16x16.png``, the others ``radio-button-uncheck_16x16.png``; the CNPJ appears only in its row.
    A row without one of the two icons, a second marked row or another CNPJ in the marked row proves nothing."""
    rows: dict[int, Tag] = {}
    for tr in region(html, lookup).find_all("tr"):
        at = row_index(tr, grid)
        if at is not None and at not in rows:  # the outer row first: its cells hold the inner tables
            rows[at] = tr
    marked = []
    for at, tr in rows.items():
        icons = [str(img.get("src") or "") for img in tr.find_all("img")]
        checked = [src for src in icons if CHECKED.search(src)]
        unchecked = [src for src in icons if UNCHECKED.search(src)]
        if len(checked) + len(unchecked) != 1:
            return False
        if checked:
            marked.append(at)
    return marked == [index] and cnpjs_in(rows[index].get_text(" ", strip=True)) == [cnpj]


def lookup_slider(grid: Tag, lookup: str) -> LookupSlider | None:
    """The page slider after the result grid, inside the lookup's region; None when the result has one page."""
    table = grid.find_next("table", class_="rich-inslider")
    if not isinstance(table, Tag) or not str(table.get("id") or "").startswith(f"{lookup}:"):
        return None
    script = next((s.get_text() for s in table.find_all("script") if "Richfaces.Slider" in s.get_text()), "")
    script = script.replace("\\'", "'")
    numbers = dict(re.findall(r"'(maxValue|sliderValue)':'(\d+)'", script))
    field = table.find("input", class_="rich-inslider-field")
    if (
        not isinstance(field, Tag)
        or not field.get("name")
        or "maxValue" not in numbers
        or "A4J.AJAX.Submit" not in script
    ):
        raise Inconclusive("PJe rendered a public-body page slider this client cannot read")
    page = int(numbers.get("sliderValue") or str(field.get("value") or "") or 1)
    return LookupSlider(str(field["name"]), script, page, int(numbers["maxValue"]))


def cnpjs_in(text: str) -> list[str]:
    """Every CNPJ written in ``text`` (formatted or bare), as digits, in order."""
    return [re.sub(r"\D", "", found) for found in re.findall(r"(?<!\d)\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2}(?!\d)", text)]


def attorney_present(grid: PartyGrid, attorney: Attorney) -> bool:
    return any(representative_matches(row, attorney) for row in grid.rows)


def representative_matches(row: PartyRow, representative: Attorney) -> bool:
    if normalized(representative.kind) == "advogado":
        return row.is_attorney(
            representative.cpf, representative.name, representative.oab_state, representative.oab_number
        )
    if representative.uses_oab and row.oab != f"{representative.oab_state.upper()}{int(representative.oab_number)}":
        return False
    return row.is_author(representative.cpf, representative.name, frozenset({representative.kind}))


def represented_choices(html: str) -> list[tuple[str, str, bool]]:
    soup = BeautifulSoup(html, "html.parser")
    grid = soup.find("table", id=REPRESENTED)
    if not isinstance(grid, Tag):
        raise Inconclusive("O PJe não mostrou a aba Partes vinculadas do representante.")
    choices = []
    for node in grid.find_all("input", attrs={"type": "checkbox", "name": REPRESENTED}):
        label = grid.find("label", attrs={"for": str(node.get("id") or "")})
        if not isinstance(label, Tag) or not node.get("value"):
            raise Inconclusive("O PJe mostrou uma parte vinculada sem identificação.")
        choices.append((normalized(label.get_text(" ", strip=True)), str(node["value"]), node.has_attr("checked")))
    if len({value for _, value, _ in choices}) != len(choices):
        raise Inconclusive("O PJe repetiu identificadores na aba Partes vinculadas.")
    return choices


def represented_label(target: RepresentedParty) -> str:
    return normalized(f"{target.name} ({target.role})")


class PartiesStep:
    def __init__(self, transport: PjeTransport) -> None:
        self.t = transport
        self._lookup_page: dict[str, str] = {}  # the lookup slider's field on the selected row's page

    def panel(self, draft: DraftRef, *, fresh_view: bool = False) -> str:
        return self.t.open_tab(draft, "tabPartes", fresh_view=fresh_view)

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

    def _body_modal(self, html: str, *, passive: bool) -> str:
        toolbar = "formVincularPoloPassivo" if passive else "formVincularOutrosParticipantes"
        reset = "supResetarVincPartePP" if passive else "supResetarVincParteOP"
        return self.t.submit(
            self.t.update_url, jsf.form_fields(html, toolbar), action_in_form(html, toolbar, reset), read=True
        )

    def open_person(self, html: str, pole: str, role: str) -> str:
        if pole != "ativo":
            html = self._body_modal(html, passive=pole == "passivo")
        else:
            _, toolbar, suffix, _, _ = POLES[pole]
            form = BeautifulSoup(html, "html.parser").find("form", id=toolbar)
            marker = form.find(id=f"addParte{suffix}") if form is not None else None
            opener = marker.find_parent(attrs={"onclick": True}) if marker is not None else None
            if opener is None:
                raise RuntimeError("PJe party action was not rendered")
            html = self.t.submit(self.t.update_url, jsf.form_fields(html, toolbar), opener, read=True)
        if pole != "outros":
            return party_type_step(self.t, html, role)
        selector, value, _ = jsf.select_option(BeautifulSoup(html, "html.parser"), "comboParticipacao", role)
        fields = jsf.form_fields(html, "formPasso1AssociarParticipante")
        fields[str(selector["name"])] = value
        return self.t.submit(self.t.update_url, fields, selector, read=True)

    def other_role_select(self, html: str) -> Tag:
        modal = self._body_modal(html, passive=False)
        return jsf.select_field(BeautifulSoup(modal, "html.parser"), "comboParticipacao")

    def resolve_other_roles(self, html: str, labels: list[str]) -> list[str]:
        select = self.other_role_select(html)
        return [jsf.choose_option(select, label)[0] for label in labels]

    def ensure_body(self, draft: DraftRef, body: PublicBody, html: str) -> tuple[bool, str]:
        """Associate the body unless present. Returns whether it was added and the panel that shows it."""
        t = self.t
        present, conclusive = self.body_present(html, body)
        if present:
            return False, html
        if not conclusive:
            raise Inconclusive("PJe showed only part of a party panel")
        panel = html
        html = self._body_modal(html, passive=body.role is None)
        if body.role is None:
            html = party_type_step(t, html, body.shown_role)
        if body.role is not None:
            soup = BeautifulSoup(html, "html.parser")
            selector, role_value, shown = jsf.select_option(soup, "comboParticipacao", body.role)
            body = replace(body, role=shown)
            if self.body_present(panel, body)[0]:
                return False, self.panel(draft)
            fields = jsf.form_fields(html, "formPasso1AssociarParticipante")
            fields[str(selector["name"])] = role_value
            html = t.submit(t.update_url, fields, selector, read=True)
        lookup = "preCadastroPessoaFisicaForm" if body.role is None else "preCadastroParticipantePessoaFisicaForm"
        soup = BeautifulSoup(html, "html.parser")
        fields = jsf.form_fields(html, lookup)
        people = soup.select(f'input[name^="{lookup}:"][name$=":tipoPessoa"][value="J"]')
        if len(people) != 1:
            raise RuntimeError("PJe did not render the public-body person options")
        person = people[0]
        fields[str(person["name"])] = "J"
        public_selector = f'input[name^="{lookup}:"][name$=":isOrgaoPublico1SelectOneRadio"][value="true"]'
        options = soup.select(public_selector)
        if not options:
            html = t.submit(t.update_url, fields, person, read=True)
            soup = BeautifulSoup(html, "html.parser")
            fields = merged(fields, html, lookup)
            options = soup.select(public_selector)
        if len(options) != 1:
            raise RuntimeError("PJe did not render the public-body person options")
        public = options[0]
        fields[str(public["name"])] = "true"
        if soup.select_one(f'input[name^="{lookup}:"][name$="_nomePJ"]') is None:
            html = t.submit(t.update_url, fields, public, read=True)
            soup = BeautifulSoup(html, "html.parser")
            fields = merged(fields, html, lookup)
        fields[str(jsf.field(soup, "_nomePJ")["name"])] = body.search
        html = t.submit(t.update_url, fields, jsf.field(soup, "btnPesquisarOrgaoPublico"), read=True)
        # TRF5 answers the lookup, its pages and the selection with a partial A4J region and no <form> (live run,
        # 12/2026): each answer is read in that region, and posted with this form's fields merged with the region's.
        html, grid, index = self._body_row(fields, html, lookup, body)
        row = row_of(region(html, lookup), grid, index)
        links = row.find_all("a", onclick=True) if row is not None else []
        if len(links) != 1:
            raise RuntimeError("PJe public-body result has no unique selection action")
        # The selection and Inserir go with the lookup form's own fields, as the e7213e15 runs that filled drafts live
        # did (posting the region's fields as well got HTTP 404 on TRF5, 12/2026), and the slider on the row's page.
        posted = {**fields, **self._lookup_page}
        html = t.submit(t.update_url, posted, links[0], read=True)
        # The selection must mark the chosen row, and that row must show this body's CNPJ, before anything is written.
        if not selection_shows(html, lookup, grid, index, body.cnpj):
            raise RuntimeError("PJe did not show the selected public body's CNPJ before Inserir")
        insert = jsf.field(region(html, lookup), "btnInserirOrgPub")
        t.submit(t.update_url, posted, insert, read=False)
        panel = self.panel(draft)
        if not self.body_present(panel, body)[0]:
            raise RuntimeError("PJe did not associate the public body with the draft")
        return True, panel

    def _results(self, html: str, lookup: str) -> tuple[str, list[tuple[str, int]], int, LookupSlider | None]:
        """(the result grid's id, rows as (CNPJ, index), unreadable rows, the page slider) of one answer of the
        lookup, read in its region: the one ``rich-table`` whose id carries the form's prefix, and the slider after it.
        A row's CNPJ comes from its cells' text, never from its action; a row with more than one CNPJ, or no index, is
        unreadable; a row with an index and no CNPJ (a body registered without one) is skipped."""
        area = region(html, lookup)
        grids = [
            table
            for table in area.find_all("table", class_="rich-table")
            if str(table.get("id") or "").startswith(f"{lookup}:")
        ]
        if len(grids) != 1:
            raise Inconclusive("PJe did not show the public-body lookup")
        grid = str(grids[0]["id"])
        rows, unreadable = [], 0
        for row in data_rows(grids[0]):
            found = cnpjs_in(row.get_text(" ", strip=True))
            index = row_index(row, grid)
            if len(found) == 1 and index is not None:
                rows.append((found[0], index))
            elif not found and index is not None:
                # A body registered without a CNPJ (TRF5 lists them, live run 12/2026): never the one asked for,
                # since the selection must show the CNPJ; it neither matches nor hides a match.
                continue
            else:
                unreadable += 1
        return grid, rows, unreadable, lookup_slider(grids[0], lookup)

    def _body_row(self, fields: dict[str, str], html: str, lookup: str, body: PublicBody) -> tuple[str, str, int]:
        """(the answer showing it, the result grid's id, the row's index) of the one result row with the body's CNPJ,
        read through every page of the lookup.

        Complete only when every page the slider announces was read, each answer being the page asked for with the
        same number of pages, and no row was unreadable; a partial lookup is ``Inconclusive`` (retryable). The CNPJ
        must appear exactly once in the whole result; the selection is then made on that row's own page."""
        grid, rows, unreadable, slider = self._results(html, lookup)
        pages = slider.pages if slider is not None else 1
        if (slider is not None and slider.page != 1) or pages > MAX_RESULT_PAGES:
            raise Inconclusive("PJe did not show the public-body lookup from its first page")
        matches = [(1, index) for cnpj, index in rows if cnpj == body.cnpj]
        current = html
        for page in range(2, pages + 1):
            current = self._goto(fields, current, lookup, slider, page)
            grid, rows, more, shown = self._results(current, lookup)
            unreadable += more
            if shown is None or (shown.page, shown.pages) != (page, pages):
                raise Inconclusive("PJe did not show the public-body result page asked for")
            slider = shown
            matches += [(page, index) for cnpj, index in rows if cnpj == body.cnpj]
        if unreadable:
            raise Inconclusive("PJe showed public-body results that could not be read")
        if len(matches) > 1:
            raise RuntimeError("PJe public-body lookup returned the CNPJ more than once")
        if not matches:
            raise RuntimeError("PJe public-body lookup did not return the requested CNPJ")
        page, index = matches[0]
        self._lookup_page = {slider.field: str(page)} if slider is not None else {}
        if page == pages:
            return current, grid, index
        current = self._goto(fields, current, lookup, slider, page)
        grid, rows, more, shown = self._results(current, lookup)
        found = [at for cnpj, at in rows if cnpj == body.cnpj]
        if more or shown is None or shown.page != page or len(found) != 1:
            raise Inconclusive("PJe changed the public-body result page before the selection")
        return current, grid, found[0]

    def _goto(self, fields: dict[str, str], html: str, lookup: str, slider: "LookupSlider | None", page: int) -> str:
        """Move the lookup's own page slider to ``page``: its input, and the A4J action its change submits."""
        if slider is None:
            raise Inconclusive("PJe no longer shows the public-body result pages")
        t = self.t
        posted = merged(fields, html, lookup)
        posted[slider.field] = str(page)
        container, action = jsf.ajax_event({"onchange": slider.onchange})
        return t.ajax(t.update_url, posted, container, action, read=True)

    def ensure_attorney(self, draft: DraftRef, attorney: Attorney, html: str) -> tuple[bool, str]:
        """Associate the attorney unless present. Returns whether it was added and the panel that shows it."""
        t = self.t
        if attorney.uses_oab and not all((attorney.cpf, attorney.name, attorney.oab_number, attorney.oab_state)):
            raise ValueError("Attorney CPF, name, OAB number and state are required")
        panel_id, toolbar, suffix, reset, _ = POLES[attorney.pole]
        grid = self.grid(html, panel_id)
        if not grid.complete:
            raise Inconclusive("PJe showed only part of a party panel")
        self._check_targets(grid, attorney)
        if attorney_present(grid, attorney):
            if not attorney.targets:
                return False, html
            editor = self._representative_editor(html, attorney)
            requested, linked = self._links(editor, attorney)
            if set(requested) == linked:
                return False, self.panel(draft)
            if linked - set(requested):
                raise InputError("O PJe já mostra vínculo com uma parte fora do pedido.")
            self._link_representative(editor, attorney)
            panel = self.panel(draft)
            if not self.representative_linked(panel, attorney):
                raise Inconclusive("O PJe não confirmou o vínculo após gravar o representante.")
            return True, self.panel(draft)
        if any(
            row.tax_id == attorney.cpf
            and (normalized(row.role) == normalized(attorney.kind) or attorney.uses_oab and row.oab)
            for row in grid.rows
        ):
            raise RuntimeError("Draft attorney CPF is present with a different name or OAB")
        if attorney.source_process:
            for target in attorney.targets:
                self._reuse_attorney(html, attorney, target)
                html = self.panel(draft)
            if not self.representative_linked(html, attorney):
                raise Inconclusive("O PJe não confirmou o vínculo do advogado aproveitado.")
            return True, self.panel(draft)
        if attorney.pole == "ativo":
            opener = action_in_form(html, toolbar, "supResetarVincRepPA")
        else:
            form = BeautifulSoup(html, "html.parser").find("form", id=toolbar)
            marker = form.find(id=f"addRepresentante{suffix}") if form is not None else None
            opener = marker.find_parent(attrs={"onclick": True}) if marker is not None else None
            if opener is None:
                opener = action_in_form(html, toolbar, f"supResetarVincRep{reset}")
        html = t.submit(
            t.update_url,
            jsf.form_fields(html, toolbar),
            opener,
            read=True,
        )
        soup = BeautifulSoup(html, "html.parser")
        role, value, shown = jsf.select_option(soup, "comboRepresentacao", attorney.kind)
        if not attorney.uses_oab and (role.has_attr("disabled") or normalized(shown) != normalized(attorney.kind)):
            raise InputError("representante.tipo: o seletor do PJe não oferece o tipo solicitado para esta classe.")
        fields = jsf.form_fields(html, "formTipoRepresentacao")
        fields[str(role["name"])] = value
        html = t.submit(t.update_url, fields, role, read=True)
        html = self._representative_lookup(html, attorney)
        if attorney.uses_oab or BeautifulSoup(html, "html.parser").select_one(
            f'form#{REPRESENTATIVE_FORM} [name$=":btnInserirRepresentante"]:not([disabled])'
        ):
            self._link_representative(html, attorney)
        panel = self.panel(draft)
        if not attorney_present(self.grid(panel, panel_id), attorney) or not self.representative_linked(
            panel, attorney
        ):
            if not attorney.uses_oab:
                raise FilingNeedsHuman("O PJe não confirmou o vínculo do representante legal. Confira a aba Partes.")
            raise RuntimeError("PJe did not associate the representative with the requested parties")
        return True, self.panel(draft) if attorney.targets else panel

    def _representative_lookup(self, html: str, representative: Attorney) -> str:
        t = self.t
        if representative.uses_oab:
            form, cpf, search = "preCadastroAdvogadoForm", "preCadastroAdvogado_nrCPF", "btnPesquisarAdvogado"
        else:
            form = "preCadastroPessoaFisicaRepresentanteForm"
            cpf, search = "preCadastroPessoaFisicaRepresentante_nrCPF", "pesquisarDocumentoPrincipal"
        soup = BeautifulSoup(html, "html.parser")
        fields = jsf.form_fields(html, form)
        cpf_field = str(jsf.field(soup, cpf)["name"])
        fields[cpf_field] = masked_cpf(representative.cpf)
        html = t.submit(t.update_url, fields, jsf.field(soup, search), read=True)
        soup = BeautifulSoup(html, "html.parser")
        fields = merged(fields, html, form) if representative.uses_oab else jsf.form_fields(html, form, previous=fields)
        name_control = "dsNomeAdvogadoCivil" if representative.uses_oab else "dsNomeCivil"
        if representative.social_name:
            civil = str(jsf.field(soup, name_control).get("value", ""))
            checkbox = jsf.field(soup, "verificarNomeSocialAdvogado")
            if checkbox.has_attr("disabled") or checkbox.has_attr("readonly"):
                raise InputError("representante.nome_social: opção desabilitada pelo PJe.")
            fields[str(checkbox["name"])] = str(checkbox.get("value") or "on")
            html = t.submit(t.update_url, fields, checkbox, read=True)
            soup = BeautifulSoup(html, "html.parser")
            fields = merged(fields, html, form)
            name_control = "dsNomeAdvogadoSocial"
            if same_name(civil, representative.name):
                raise InputError("representante.nome_social: o PJe não mostrou nome social distinto do civil.")
        if representative.uses_oab and not soup.select(f'[name$="{name_control}"]'):
            # TRF1 1G (live run, 12/2026) lists the attorney found in a table (name, CPF, OAB) to be confirmed,
            # instead of filling the name field: that list must hold this attorney alone.
            if not attorney_listed(soup, representative):
                raise RuntimeError("PJe attorney lookup did not list exactly the expected attorney")
        else:
            name = jsf.field(soup, name_control)
            if not representative.uses_oab and (
                not (name.has_attr("readonly") or name.has_attr("disabled"))
                or digits(fields.get(cpf_field, "")) != representative.cpf
            ):
                raise FilingNeedsHuman("O PJe não confirmou um cadastro existente para o CPF do representante legal.")
            if not same_name(str(name.get("value", "")), representative.name):
                raise RuntimeError("PJe attorney lookup did not match the expected name")
            fields[str(name["name"])] = str(name["value"])
        confirm = jsf.field(soup, "btnConfirmarCadastro")
        if not representative.uses_oab and confirm.has_attr("disabled"):
            raise FilingNeedsHuman("O PJe não disponibilizou a confirmação do cadastro do representante legal.")
        return t.submit(t.update_url, fields, confirm, read=False)

    def _reuse_attorney(self, html: str, attorney: Attorney, target: RepresentedParty) -> None:
        panel = BeautifulSoup(html, "html.parser").find(id=POLES[attorney.pole][0])
        links = []
        if isinstance(panel, Tag):
            for link in panel.select('a[id$="AproveitarAdvogados"][onclick]'):
                row = link.find_parent("tr", class_="rich-table-row")
                parsed = party_of(row) if row is not None else None
                if parsed and parsed.is_author(target.tax_id, target.name, frozenset({target.role})):
                    links.append(link)
        if len(links) != 1:
            raise Inconclusive("O PJe não mostrou a ação de aproveitar advogados na linha da parte.")
        link = links[0]
        row = link.find_parent("tr", class_="rich-table-row")
        form = link.find_parent("form")
        modal = row.select_one('form[id$=":aproveitarAdvOutrosProcessosForm"]') if row is not None else None
        if not isinstance(form, Tag) or not form.get("id") or modal is None:
            raise Inconclusive("O PJe não mostrou o formulário de aproveitamento da parte.")
        form_id = str(modal["id"])
        t = self.t
        html = t.submit(t.update_url, jsf.form_fields(html, str(form["id"])), link, read=True)
        area = region(html, form_id)
        mode = area.select_one('input[name$=":pesquisarNomeParteSelect"][value="false"]:not([disabled])')
        if mode is None:
            raise Inconclusive("O PJe não abriu a busca de aproveitamento pelo número do processo.")
        fields = jsf.form_fields(html, form_id)
        fields[str(mode["name"])] = "false"
        html = t.submit(t.update_url, fields, mode, read=True)
        area = region(html, form_id)
        fields = merged(fields, html, form_id)
        cnj = attorney.source_process
        for suffix, value in zip(
            (
                "numeroSequencial",
                "numeroDigitoVerificador",
                "aproveitarAno",
                "ramoJustica",
                "respectivoTribunal",
                "aproveitarNumeroOrgaoJustica",
            ),
            (cnj[:7], cnj[7:9], cnj[9:13], cnj[13], cnj[14:16], cnj[16:]),
            strict=True,
        ):
            fields[str(jsf.field(area, f":{suffix}")["name"])] = value
        html = t.submit(t.update_url, fields, jsf.field(area, ":btnPesquisar"), read=True)
        area = region(html, form_id)
        rendered_cnj = re.findall(r"\b\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4}\b", area.get_text(" ", strip=True))
        if {digits(number) for number in rendered_cnj} != {cnj}:
            raise Inconclusive("O PJe não confirmou um único processo de origem na busca.")
        options = []
        for option in area.select('input[type="checkbox"][name]:not([disabled])'):
            row = option.find_parent("tr")
            if row is not None and representative_matches(party_of(row) or PartyRow("", "", "", None), attorney):
                options.append(option)
        if len(options) != 1:
            raise Inconclusive("O PJe não mostrou um único advogado identificado na origem.")
        fields = merged(fields, html, form_id)
        for option in area.select('input[type="checkbox"][name]'):
            fields.pop(str(option["name"]), None)
        selected = options[0]
        fields[str(selected["name"])] = str(selected.get("value") or "on")
        t.submit(t.update_url, fields, jsf.field(area, ":btnVincularAdvogados"), read=False)

    @staticmethod
    def _check_targets(grid: PartyGrid, representative: Attorney) -> None:
        for target in representative.targets:
            same_label = [
                row
                for row in grid.rows
                if same_name(row.name, target.name) and normalized(row.role) == normalized(target.role)
            ]
            if len(same_label) != 1 or same_label[0].tax_id != target.tax_id:
                raise Inconclusive("O PJe não mostrou uma parte única para o vínculo solicitado.")

    def _representative_editor(self, html: str, representative: Attorney) -> str:
        panel, _, _, _, edit = POLES[representative.pole]
        area = BeautifulSoup(html, "html.parser").find(id=panel)
        links = []
        if isinstance(area, Tag):
            for link in area.find_all("a", id=re.compile(rf":{edit}$")):
                row = link.find_parent("tr", class_="rich-table-row")
                parsed = party_of(row) if row is not None else None
                if parsed is not None and representative_matches(parsed, representative):
                    links.append(link)
        if len(links) != 1:
            raise Inconclusive("O PJe não mostrou uma ficha única para o representante.")
        link = links[0]
        form = link.find_parent("form")
        if not isinstance(form, Tag) or not form.get("id"):
            raise Inconclusive("O PJe não mostrou a ação da ficha do representante.")
        editor = self.t.submit(self.t.update_url, jsf.form_fields(html, str(form["id"])), link, read=True)
        soup = BeautifulSoup(editor, "html.parser")
        if soup.find("table", id=REPRESENTED) is not None:
            return editor
        tab = soup.select_one('table[id$=":partesVinculadasRichTab_shifted"]')
        if tab is None:
            raise Inconclusive("O PJe não mostrou a aba Partes vinculadas na ficha.")
        return self.t.submit(self.t.update_url, jsf.form_fields(editor, REPRESENTATIVE_FORM), tab, read=True)

    def _links(self, html: str, representative: Attorney) -> tuple[list[str], set[str]]:
        choices = represented_choices(html)
        values = []
        for target in representative.targets:
            matches = [value for label, value, _ in choices if label == represented_label(target)]
            if len(matches) != 1:
                raise Inconclusive("O PJe não mostrou a parte representada na ficha.")
            values.extend(matches)
        return values, {value for _, value, checked in choices if checked}

    def _links_match(self, html: str, representative: Attorney) -> bool:
        values, checked = self._links(html, representative)
        return set(values) == checked

    def representative_linked(self, html: str, representative: Attorney) -> bool:
        if not representative.targets:
            return True
        grid = self.grid(html, POLES[representative.pole][0])
        self._check_targets(grid, representative)
        return self._links_match(self._representative_editor(html, representative), representative)

    def _link_representative(self, html: str, representative: Attorney) -> None:
        t = self.t
        soup = BeautifulSoup(html, "html.parser")
        fields = jsf.form_fields(html, REPRESENTATIVE_FORM)
        insert = jsf.field(soup, "btnInserirRepresentante")
        wanted = self._links(html, representative)[0] if representative.targets else []

        def save(fields: dict[str, str]) -> str:
            if not representative.targets:
                return t.submit(t.update_url, fields, insert, read=False)
            container, action = jsf.ajax_event(insert)
            fields = {key: value for key, value in fields.items() if key != REPRESENTED}
            body = {
                **fields,
                "AJAXREQUEST": container,
                "javax.faces.ViewState": t.state or "",
                **action,
                "AJAX:EVENTS_COUNT": "1",
            }
            return t.post(t.update_url, [*body.items(), *((REPRESENTED, value) for value in wanted)], read=False)

        answer = save(fields)
        if ADDRESS_REQUIRED in normalized(BeautifulSoup(answer, "html.parser").get_text(" ", strip=True)):
            # TRF1 1G asks for a registered address for this case. With none or several, a person decides.
            _, fields = self._only_address(html, fields)
            save(fields)

    def _only_address(self, html: str, fields: dict[str, str]) -> tuple[str, dict[str, str]]:
        """Open the representative's address tab and choose its only registered address for the case."""
        t = self.t
        tab = jsf.field(BeautifulSoup(html, "html.parser"), "enderecoUsuario_shifted", tag="table")
        html = t.submit(t.update_url, fields, tab, read=True)
        rows = representative_addresses(html)
        if len(rows) != 1:
            raise FilingNeedsHuman("O PJe exige escolher um endereço do representante na ficha. Confira a aba Partes.")
        link, selected = rows[0]
        if not selected:
            form = link.find_parent("form")
            if not isinstance(form, Tag) or not form.get("id"):
                raise RuntimeError("PJe did not render the address selection action")
            container, action = jsf.ajax_event(link)
            html = t.ajax(t.update_url, jsf.form_fields(html, str(form["id"])), container, action, read=False)
            rows = representative_addresses(html)
            if len(rows) != 1 or not rows[0][1]:
                raise RuntimeError("PJe did not select the attorney's address")
        fields = dict(fields)
        fields.update(
            {
                key: value
                for key, value in jsf_data(html)[1].items()
                if key.startswith(f"{REPRESENTATIVE_FORM}:") and "enderecoGridTabList" not in key and "btn" not in key
            }
        )
        return html, fields

    @staticmethod
    def author_present(html: str, cpf: str, name: str, role: str) -> tuple[bool, bool]:
        """(present, conclusive): one active-pole row with the author's CPF, whole name and the reviewed role."""
        grid = PartiesStep.grid(html, ACTIVE)
        present = any(row.is_author(cpf, name, frozenset({role})) for row in grid.rows)
        return present, present or grid.complete
