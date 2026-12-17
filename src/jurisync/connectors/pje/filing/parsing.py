"""Pure readers of the draft pages: HTML in, values out. No request is made here.

Every grid is read whole or not at all: a data row (a ``<tr>`` with ``<td>`` cells) this module cannot read is counted
as *unreadable*, never dropped, and a grid that PJe pages (a RichFaces datascroller) or that announces more results
than it shows is *partial*. Callers treat both as inconclusive: an absence there proves nothing.

People and bodies are compared by their own fields (name, CPF/CNPJ, role) and by the whole normalized name, never by
a subset of the words of a row.
"""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup, Tag

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.manifest import ListedDocument, Listing
from jurisync.core import cnj

TOTAL = re.compile(r"(\d+)\s+resultados?\s+encontrados?", re.I)
EMPTY = re.compile(r"nenhum\s+(?:registro|resultado|processo)\s+encontrado", re.I)
INCIDENT_EDITOR = "CadastroProcessoIncidente/listView.seam"
AUTHOR_ROLES = frozenset({"AUTOR", "AUTORA", "REQUERENTE", "EXEQUENTE", "IMPETRANTE", "RECLAMANTE"})
ATTORNEY_ROLES = frozenset({"ADVOGADO", "ADVOGADA"})
# "NAME - CPF: 000.000.000-00 (AUTOR)", "NAME - OAB PE12345 - CPF: ... (ADVOGADO)", "INSTITUTO ... - INSS - CNPJ: ...
# (RÉU) Procuradoria ... (xxx/xxx)": the role is the first parenthesis after the number; what follows is the party's
# representation, not part of its identity (TRF5 1G, captured 12/2026).
PARTY_ROW = re.compile(
    r"^(?P<name>.+?)\s+-\s+(?:OAB\s*(?P<uf>[A-Z]{2})\s*(?P<oab>\d+)\s+-\s+)?(?P<kind>CPF|CNPJ):\s*(?P<doc>[\d./\-]+)"
    r"\s*\((?P<role>[^()]+)\)(?:\s+.*)?$"
)
PARTY_OTHER_DOCUMENT = re.compile(
    r"^(?P<name>.+?)\s+-\s+(?P<kind>PASSAPORTE|RG|DOCUMENTO(?: ALTERNATIVO)?):\s*(?P<doc>[\w./-]+)"
    r"\s*\((?P<role>[^()]+)\)$",
    re.I,
)
PARTY_NO_DOCUMENT = re.compile(r"^(?P<name>[^:()]+?)\s*\((?P<role>[^()]+)\)$")


def normalized(value: str) -> str:
    """Accents, case, punctuation and repeated spaces removed: how two names are compared."""
    plain = "".join(char for char in unicodedata.normalize("NFD", value) if unicodedata.category(char) != "Mn")
    return " ".join(re.findall(r"[a-z0-9]+", plain.casefold()))


def same_name(actual: str, expected: str) -> bool:
    """The whole name, normalized: a shorter or a longer name is another person."""
    wanted = normalized(expected)
    return bool(wanted) and normalized(actual) == wanted


def ends_with_name(text: str, expected: str) -> bool:
    """``text`` ends with the whole name, after a word boundary (the summary cell puts the class before the name)."""
    wanted, plain = normalized(expected), normalized(text)
    return bool(wanted) and (plain == wanted or plain.endswith(" " + wanted))


def digits(value: str) -> str:
    return re.sub(r"\D", "", value or "")


def has_identifier(text: str, identifier: str) -> bool:
    """Whether ``text`` shows the CPF/CNPJ ``identifier`` as one whole number (not inside a longer one)."""
    wanted = digits(identifier)
    if not wanted:
        return False
    return any(digits(number) == wanted for number in re.findall(r"\d[\d.\-/]*\d|\d", text))


def text(node: Any) -> str:
    return " ".join(node.get_text(" ", strip=True).replace("\xa0", " ").split())


def action_in_form(html: str, form_id: str, action_suffix: str) -> Tag:
    form = BeautifulSoup(html, "html.parser").find("form", id=form_id)
    if form is None:
        raise RuntimeError("PJe did not render an expected form")
    matches = [
        element
        for element in form.find_all(onclick=True)
        if f"'similarityGroupingId':'{form_id}:{action_suffix}'" in element["onclick"]
    ]
    if not matches:
        raise RuntimeError("PJe did not render an expected action")
    return matches[0]


def data_rows(table: Any) -> list[Any]:
    """The rows of a grid that hold data (``<td>`` cells): its own rows only, never those of a table nested in a cell
    (PJe renders modals and toolbars inside the cells), and without its header and footer rows."""
    rows = []
    for row in table.find_all("tr"):
        if row.find_parent("table") is not table or row.find("td", recursive=False) is None:
            continue
        if (
            row.find_parent(["thead", "tfoot"]) is not None
            and row.find_parent(["thead", "tfoot"]).find_parent("table") is table
        ):
            continue
        classes = row.get("class") or []
        if "rich-table-footer" in classes or "rich-table-subheader" in classes or "rich-table-header" in classes:
            continue
        rows.append(row)
    return rows


def last_text(row: Any) -> str:
    """The text of the row's last cell that has any (the grids put actions first and the data after)."""
    for cell in reversed(row.find_all("td", recursive=False)):
        value = text(cell)
        if value:
            return value
    return ""


# -- paging ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Pager:
    scroller: str | None  # the datascroller's component id, when the grid is paged
    total: int | None  # the "N resultados encontrados" count, when shown
    empty: bool = False  # the page says, in so many words, that nothing was found


def hidden(node: Any) -> bool:
    return bool(re.search(r"display\s*:\s*none", str(node.get("style") or ""), re.I))


def pager(html: str, near: str | None = None) -> Pager:
    """The visible datascroller, the result count and the explicit "nothing found" of a grid (the ``near`` table and
    its own footer). A datascroller PJe renders hidden (``display: none``) is a grid that fits one page."""
    soup = BeautifulSoup(html, "html.parser")
    scope: Any = soup
    if near is not None:
        node = soup.find(id=near)
        scope = node if node is not None else soup
    scroller = None
    for element in scope.find_all(class_=re.compile(r"\brich-datascr\b")):
        if element.get("id") and not hidden(element):
            scroller = str(element["id"])
            break
    content = text(scope)
    count = TOTAL.search(content)
    return Pager(scroller, int(count.group(1)) if count else None, bool(EMPTY.search(content)))


@dataclass(frozen=True)
class Slider:
    """The page slider of Não Protocolados: a ``rich:inputNumberSlider`` in its own form after the grid."""

    form: str
    field: str  # the input that holds the page number
    action: str  # the A4J component its change submits
    page: int
    pages: int


def page_slider(html: str, grid_id: str) -> Slider | None:
    """The first page slider after the grid, found by structure (``rich-inslider``), not by its generated ids."""
    soup = BeautifulSoup(html, "html.parser")
    grid = soup.find(id=grid_id)
    if grid is None:
        return None
    table = grid.find_next("table", class_=re.compile(r"\brich-inslider\b"))
    if table is None:
        return None
    form = table.find_parent("form")
    script = next((s.get_text() for s in table.find_all("script") if "Richfaces.Slider" in s.get_text()), "").replace(
        "\\'", "'"
    )
    numbers = dict(re.findall(r"'(minValue|maxValue|sliderValue)':'(\d+)'", script))
    action = re.search(r"'similarityGroupingId':'([^']+)'", script)
    field = table.find("input", class_=re.compile(r"rich-inslider-field"))
    if form is None or not form.get("id") or field is None or not action or "maxValue" not in numbers:
        raise RuntimeError("PJe rendered a page slider this client cannot read")
    page = int(numbers.get("sliderValue") or str(field.get("value") or "") or 1)
    return Slider(str(form["id"]), str(field["name"]), action.group(1), page, int(numbers["maxValue"]))


# -- the draft page --------------------------------------------------------------------------------------------


def draft_identity(html: str, update_path: str) -> set[str]:
    """Every draft ID the page itself names: its forms' and links' ``update.seam?idProcesso=`` and hidden inputs."""
    soup = BeautifulSoup(html, "html.parser")
    found: set[str] = set()
    for node, attribute in [(form, "action") for form in soup.find_all("form", action=True)] + [
        (link, "href") for link in soup.find_all("a", href=True)
    ]:
        parts = urlsplit(str(node.get(attribute) or ""))
        if parts.path == update_path:
            found.update(parse_qs(parts.query).get("idProcesso", []))
    for node in soup.find_all("input", attrs={"name": re.compile(r"(?:^|:)idProcesso$")}):
        found.add(str(node.get("value") or ""))
    return {value for value in found if value}


# (plan attribute, combo suffix) of TRF5 1G; a portal's own come from its profile (``PjeFilingProfile.remote_combos``).
CLASSIFICATION_COMBOS: tuple[tuple[str, str], ...] = (
    ("area", "areaDireitoCombo"),
    ("jurisdiction", "jurisdicaoCombo"),
    ("judicial_class", "classeJudicialCombo"),
)


def reference_inputs(soup: BeautifulSoup, control: str | tuple[str, ...] | None) -> list[Tag]:
    """The class can change the input name. Never choose between two visible alternatives."""
    names = (control,) if isinstance(control, str) else control or ()
    return [field for name in names for field in soup.select(f'input[name$=":{name}"]')]


def remote_classification(
    html: str,
    combos: tuple[tuple[str, str], ...] = CLASSIFICATION_COMBOS,
    *,
    reference_control: str | tuple[str, ...] | None = None,
) -> dict[str, str] | None:
    """The option each of ``combos`` shows selected on the draft, keyed by its plan attribute; None if not shown, or
    if two attributes resolve to the same control (one control cannot prove two attributes)."""
    soup = BeautifulSoup(html, "html.parser")
    found = {}
    seen: list[Any] = []
    for key, suffix in combos:
        selects = [s for s in soup.find_all("select") if str(s.get("name") or "").endswith(suffix)]
        if len(selects) != 1 or any(selects[0] is other for other in seen):
            return None
        seen.append(selects[0])
        option = selects[0].find("option", selected=True)
        if option is None or option.get("value") in (None, "", jsf.NO_SELECTION):
            return None
        found[key] = text(option)
    if reference_control:
        controls = reference_inputs(soup, reference_control)
        if len(controls) > 1:
            return None
        if controls and (value := str(controls[0].get("value") or "").strip()):
            if not cnj.NUMBER.fullmatch(value) and not re.fullmatch(r"\d{20}", value):
                return None
            found["reference_process"] = cnj.mask(value) or value
    return found


def filing_blocked(soup: BeautifulSoup) -> bool:
    """Only explicit blockers on the final tab. An enabled button cannot prove submission will succeed."""
    buttons = soup.select('[id="btnProtocolar"], [id$=":btnProtocolar"]')
    return any(button.has_attr("disabled") or button.get("aria-disabled") == "true" for button in buttons)


# -- subjects --------------------------------------------------------------------------------------------------


def subject_rows(table: Any):
    for row in table.find_all("tr") if table else []:
        cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td", recursive=False)]
        if len(cells) >= 4 and re.fullmatch(r"\d+", cells[1]):
            yield row, cells[1], cells[2], cells[3] == "Sim"


def associated_codes(html: str) -> tuple[list[str], bool]:
    codes, complete, _ = subject_grid(html)
    return codes, complete


def subject_grid(html: str) -> tuple[list[str], bool, str | None]:
    """Read the primary marker independently of row order. An ambiguous grid proves no primary."""
    marked: list[str] = []
    readable = True
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find(id="l_processoAssuntoListList")
    if table is None:
        raise RuntimeError("PJe did not render the draft's subject list")
    codes, unreadable = [], 0
    for row in data_rows(table):
        cells = row.find_all("td", recursive=False)
        code = cells[1].get_text(" ", strip=True) if len(cells) > 1 else ""
        if re.fullmatch(r"\d+", code):
            codes.append(code)
            icons = cells[2].find_all("img") if len(cells) >= 3 else []
            names = [str(icon.get("src", "")).split("?", 1)[0].rsplit("/", 1)[-1] for icon in icons]
            if names == ["radio-button_16x16.png"]:
                marked.append(code)
            elif names != ["radio-button-uncheck_16x16.png"]:
                readable = False
        else:
            unreadable += 1
    paged = pager(html, "l_processoAssuntoListList")
    complete = not unreadable and paged.scroller is None and (paged.total is None or paged.total == len(codes))
    return codes, complete, marked[0] if readable and len(marked) == 1 else None


# -- parties ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PartyRow:
    name: str
    tax_id: str  # digits
    role: str  # upper case, as PJe shows it
    oab: str | None  # "PE12345"
    document_kind: str = ""

    def is_author(self, cpf: str, name: str, roles: frozenset[str] = AUTHOR_ROLES) -> bool:
        """The author's row: its CPF, its whole name and one of ``roles`` (the plan's own role, when it gives it)."""
        wanted = {normalized(role) for role in roles}
        return normalized(self.role) in wanted and self.tax_id == digits(cpf) and same_name(self.name, name)

    def is_attorney(self, cpf: str, name: str, oab_state: str, oab_number: str) -> bool:
        return (
            self.role in ATTORNEY_ROLES
            and self.tax_id == digits(cpf)
            and same_name(self.name, name)
            and self.oab == f"{oab_state.upper()}{int(digits(oab_number) or 0)}"
        )

    def is_body(self, cnpj: str, role: str | None) -> bool:
        return self.tax_id == digits(cnpj) and (role is None or normalized(self.role) == normalized(role))


@dataclass(frozen=True)
class PartyGrid:
    rows: tuple[PartyRow, ...]
    complete: bool  # no unreadable row and no visible pager


def party_row(value: str) -> PartyRow | None:
    match = PARTY_ROW.match(value)
    if match is None:
        other = PARTY_OTHER_DOCUMENT.match(value)
        if other:
            return PartyRow(
                other["name"].strip(),
                other["doc"],
                " ".join(other["role"].upper().split()),
                None,
                other["kind"].upper(),
            )
        bare = PARTY_NO_DOCUMENT.match(value)
        return PartyRow(bare["name"].strip(), "", " ".join(bare["role"].upper().split()), None) if bare else None
    oab = f"{match['uf']}{int(match['oab'])}" if match["oab"] else None
    return PartyRow(match["name"].strip(), digits(match["doc"]), " ".join(match["role"].upper().split()), oab)


def party_of(row: Any) -> PartyRow | None:
    """Read the party's identity and role, together or in the editor's two data cells."""
    last = last_text(row)
    if found := party_row(last):
        return found
    cells = row.find_all("td", recursive=False)
    if len(cells) != 3 or not re.fullmatch(r"[^\W\d_]+(?:[ /-][^\W\d_]+)*", last):
        return None
    identity = text(cells[1])
    found = party_row(identity) or party_row(f"{identity} ({last})")
    return found if found is not None and same_name(found.role, last) else None


def party_grid(html: str, panel_id: str) -> PartyGrid | None:
    """The rows of one pole's grid (``gridPartes…List`` in the panel), each read from its own fields; None if the
    panel is not rendered."""
    soup = BeautifulSoup(html, "html.parser")
    panel = soup.find(id=panel_id)
    if panel is None:
        return None
    grids = panel.find_all("table", id=re.compile(r"^gridPartes\w*List$"))
    if not grids:
        # No grid: an empty pole only when the panel says so; otherwise nothing proves the pole is empty.
        return PartyGrid((), bool(EMPTY.search(panel.get_text(" ", strip=True))))
    grid = grids[0] if len(grids) == 1 else panel
    rows, unreadable = [], 0
    for row in data_rows(grid) if grid is not panel else panel.find_all("tr", class_="rich-table-row"):
        found = party_of(row)
        if found is None:
            unreadable += 1
        else:
            rows.append(found)
    paged = pager(str(grid))
    counted = paged.total is None or paged.total == len(rows) + unreadable  # a count shown must match the rows
    return PartyGrid(tuple(rows), not unreadable and paged.scroller is None and counted and len(grids) <= 1)


# -- characteristics -------------------------------------------------------------------------------------------


def priority_labels(html: str, *, incidental: bool = False) -> tuple[list[str], bool] | None:
    """The priorities saved on the draft, read from their own grid (never from the selector or the page text), and
    whether every row of it could be read. None when neither the grid nor the priority form is rendered."""
    soup = BeautifulSoup(html, "html.parser")
    grid = soup.find(id="processoPrioridadeProcessoGridTabList" if incidental else "processoPrioridadeProcessoAbaList")
    if grid is None:
        if soup.find("form", id="formAddPrioridadeProcesso") is None:
            return None
        # The form without the grid: no priority only when the area says so (a message such as "Nenhum registro
        # encontrado"); otherwise the grid simply was not rendered and nothing is known.
        area = soup.find(id="divPrioridadeProcesso") or soup
        return [], bool(EMPTY.search(area.get_text(" ", strip=True)))
    labels, unreadable = [], 0
    for row in data_rows(grid):
        label = last_text(row)  # the first cell holds the remove action
        if label:
            labels.append(label)
        else:
            unreadable += 1
    paged = pager(str(grid))
    counted = paged.total is None or paged.total == len(labels) + unreadable  # a count shown must match the rows
    return labels, not unreadable and paged.scroller is None and counted


# -- documents -------------------------------------------------------------------------------------------------


def document_columns(table: Any) -> tuple[int, int, int]:
    """(Id, Documento, Tipo) column positions of the document grid, by header; TRF5's (0, 6, 7) without headers."""
    header = table.find("thead")
    names = [normalized(text(cell)) for cell in header.find_all("th")] if header is not None else []
    wanted = [normalized(label) for label in ("Id", "Documento", "Tipo")]
    if all(names.count(label) == 1 for label in wanted):
        return names.index(wanted[0]), names.index(wanted[1]), names.index(wanted[2])
    return 0, 6, 7


def document_listing(html: str, *, incidental: bool = False) -> Listing:
    """The rows of the Informativo document grid: stored name, type and description."""
    soup = BeautifulSoup(html, "html.parser")
    grid = "processoDocumentoGridTabList" if incidental else "processoDocumentoGridList"
    table = soup.find(id=grid)
    if table is None:
        raise RuntimeError("PJe did not render the draft document list")
    # TRF5 1G: Id, Id na origem, Número, Origem, Juntado em, Juntado por, Documento, Tipo... TRF1 1G (live run,
    # 12/2026) has other columns before them: the columns are found by their headers, TRF5's positions otherwise.
    columns = document_columns(table)
    rows, unreadable = [], 0
    for row in data_rows(table):
        cells = row.find_all("td", recursive=False)
        link = row.find("a", title=re.compile(r"\.pdf\s*\(", re.I))
        editor = link is None and row.select_one("a:has(i.fa-file-text-o)") is not None
        if len(cells) <= max(columns) or (link is None and not editor):
            unreadable += 1
            continue
        name = re.sub(r"\s*\([^)]*\)$", "", cast(str, link["title"])).strip() if link is not None else ""
        query = parse_qs(urlsplit(str(link.get("href") or "")).query) if link is not None else {}
        remote_id = digits(text(cells[columns[0]]))
        digest = (query.get("numeroDocumento") or [""])[0].lower()
        rows.append(
            ListedDocument(name, text(cells[columns[2]]), text(cells[columns[1]]), remote_id, digest, editor=editor)
        )
    # TRF1 1G lists the newest document first, TRF5 the oldest (live runs, 12/2026): the reviewed order is compared
    # with the order the documents were added, which their numeric IDs keep.
    if rows and all(row.remote_id.isdigit() for row in rows):
        rows.sort(key=lambda row: int(row.remote_id))
    paged = pager(html, grid)
    complete = not unreadable and paged.scroller is None and (paged.total is None or paged.total == len(rows))
    return Listing(tuple(rows), complete, filing_blocked(soup))


SUCCESS = re.compile(r"sucesso", re.I)


def messages(html: str) -> list[str]:
    """The texts of the messages PJe rendered. They may quote the content: never log them."""
    return [text(node) for node in BeautifulSoup(html, "html.parser").select(".rich-messages-label")]


def refused(html: str) -> bool:
    """Whether an answer carries a message that is not a plain success (a validation error, a warning)."""
    return any(not SUCCESS.search(message) for message in messages(html))


# -- Não Protocolados ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PendingRow:
    draft_id: str
    href: str  # the row's own opening link (with the portal's ``ca`` token), as PJe wrote it
    active: str  # the active pole as the row shows it, in its own element
    passive: str
    summary: str
    row: Any  # the parsed <tr>, for its actions

    def matches_class(self, judicial_class: str) -> bool:
        code_suffix = r"\s*\(\d+\)$"
        # The incidental list can prefix the class with its acronym and omit its code.
        title = re.sub(code_suffix, "", judicial_class)
        labels = [re.sub(r"^[A-Za-z][A-Za-z0-9]{1,23}\s+-\s+", "", text(node)) for node in self.row.select("td b")]
        return (
            sum(same_name(label, judicial_class if re.search(code_suffix, label) else title) for label in labels) == 1
        )

    def matches_creation(self, judicial_class: str, created_on: date) -> bool:
        if len(self.row.select("td b")) != 1 or not self.matches_class(judicial_class):
            return False
        dates = set()
        for cell in self.row.find_all("td", recursive=False):
            value = text(cell)
            field = cell.get("data-label") or ""
            if not field:
                field, _, value = value.partition(":")
            if normalized(field) not in {"data de criacao", "criado em", "data de cadastro", "cadastrado em"}:
                continue
            timestamp = cell.find("time", attrs={"datetime": True})
            if timestamp is not None:
                value = str(timestamp["datetime"])
            value = value.strip()
            match = re.fullmatch(r"(\d{2}/\d{2}/\d{4}|\d{4}-\d{2}-\d{2})(?:[ T]\d{2}:\d{2}(?::\d{2})?)?", value)
            if match is not None:
                dates.add(match[1])
        return bool(dates) and dates <= {created_on.isoformat(), created_on.strftime("%d/%m/%Y")}


@dataclass(frozen=True)
class PendingPage:
    rows: tuple[PendingRow, ...]
    unreadable: int  # data rows whose link, ID or parties could not be told apart
    slider: Slider | None  # None: the results fit one page
    grid: bool  # the grid itself was rendered (with no rows: positive evidence of an empty page)
    incidents: tuple[PendingRow, ...] = ()

    @property
    def incident_rows(self) -> int:
        return len(self.incidents)


def pending_page(html: str, update_path: str, *, read_parties: bool = True) -> PendingPage:
    """Each row of the Não Protocolados grid and what could not be read.

    TRF5 1G (captured 12/2026): the columns are actions (open link and Remover), a checkbox, the process (class in
    ``<b>``, subject in ``<h6>``, the poles in their own ``<div>`` as ``ACTIVE X PASSIVE``) and the situation. The draft
    ID is not shown as text: it is the ``idProcesso`` (and ``id``) of the row's one opening link, which carries the
    portal's ``ca`` token. There is no result count; pages come from the slider after the grid.
    """
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find(id="consultaProcessoNaoProtocoladoGridList")
    if table is None:
        raise RuntimeError("PJe did not render the unfiled-process results")
    found, incidents, unreadable = [], [], 0
    incident_path = update_path.removesuffix("update.seam") + INCIDENT_EDITOR
    for row in data_rows(table):
        parsed = _pending_row(row, update_path, read_parties=read_parties)
        if parsed is not None:
            found.append(parsed)
        elif (incident := _pending_row(row, incident_path, read_parties=read_parties)) is not None:
            incidents.append(incident)
        else:
            unreadable += 1
    return PendingPage(
        tuple(found), unreadable, page_slider(html, "consultaProcessoNaoProtocoladoGridList"), True, tuple(incidents)
    )


def _pending_row(row: Any, update_path: str, *, read_parties: bool = True) -> PendingRow | None:
    links = [link for link in row.find_all("a", href=True) if urlsplit(cast(str, link["href"])).path == update_path]
    if len(links) != 1:
        return None
    query = parse_qs(urlsplit(cast(str, links[0]["href"])).query)
    ids, others, tokens = query.get("idProcesso", []), query.get("id", []), query.get("ca", [])
    if len(ids) != 1 or not ids[0].isdigit() or others not in ([], ids) or len(tokens) != 1 or not tokens[0]:
        return None
    if not read_parties:
        return PendingRow(ids[0], cast(str, links[0]["href"]), "", "", "", row)
    poles = [
        node
        for node in row.find_all(["div", "span", "td"])
        if node.find(["div", "td"]) is None and len(re.findall(r"\sX\s", f" {text(node)} ")) == 1
    ]
    if len(poles) != 1:
        return None
    summary = text(poles[0])
    active, passive = re.split(r"\sX\s", f" {summary} ", maxsplit=1)
    return PendingRow(ids[0], cast(str, links[0]["href"]), active.strip(), passive.strip(), text(row), row)


def remover_action(row: Any) -> tuple[Any, str, dict[str, str]]:
    """(form, container, parameters) of the row's own Remover link, its paging values included."""
    links = [link for link in row.find_all("a") if (link.get("title") or "").strip() == "Remover"]
    form = links[0].find_parent("form") if len(links) == 1 else None
    if form is None or not form.get("id"):
        raise RuntimeError("PJe did not render one Remover action for this draft")
    container, action = jsf.ajax_event(links[0])
    # The paging values are unquoted numbers in the link, which ajax_event does not read.
    parameters = re.search(r"'parameters':\{([^}]*)\}", links[0].get("onclick", ""))
    action.update(dict(re.findall(r"'(\w+)':(\d+)", parameters.group(1) if parameters else "")))
    return form, container, action


# -- creation --------------------------------------------------------------------------------------------------
