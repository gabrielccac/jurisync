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
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup, Tag

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.manifest import ListedDocument, Listing

TOTAL = re.compile(r"(\d+)\s+resultados?\s+encontrados?", re.I)
EMPTY = re.compile(r"nenhum\s+(?:registro|resultado|processo)\s+encontrado", re.I)
AUTHOR_ROLES = frozenset({"AUTOR", "AUTORA", "REQUERENTE", "EXEQUENTE", "IMPETRANTE", "RECLAMANTE"})
ATTORNEY_ROLES = frozenset({"ADVOGADO", "ADVOGADA"})
PARTY_ROW = re.compile(
    r"^(?P<name>.+?)\s+-\s+(?:OAB\s*(?P<uf>[A-Z]{2})\s*(?P<oab>\d+)\s+-\s+)?(?P<kind>CPF|CNPJ):\s*(?P<doc>[\d./\-]+)"
    r"\s*\((?P<role>[^()]+)\)$"
)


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
    """The rows of a grid that hold data (``<td>`` cells), header rows aside."""
    return [row for row in table.find_all("tr") if row.find("td", recursive=False) is not None]


# -- paging ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Pager:
    scroller: str | None  # the datascroller's component id, when the grid is paged
    total: int | None  # the "N resultados encontrados" count, when shown
    empty: bool = False  # the page says, in so many words, that nothing was found


def pager(html: str, near: str | None = None) -> Pager:
    """The datascroller, the result count and the explicit "nothing found" of a page (near ``near`` when given)."""
    soup = BeautifulSoup(html, "html.parser")
    scope: Any = soup
    if near is not None:
        node = soup.find(id=near)
        scope = (node.find_parent("form") or node.parent if node is not None else soup) or soup
    scroller = None
    for element in scope.find_all(class_=re.compile(r"\brich-datascr\b")):
        found = element.get("id")
        if found:
            scroller = str(found)
            break
    if scroller is None:
        script = next((s.get_text() for s in scope.find_all("script") if "Datascroller" in s.get_text()), "")
        match = re.search(r"Datascroller\(\s*['\"]([^'\"]+)['\"]", script)
        scroller = match.group(1) if match else None
    content = text(scope)
    count = TOTAL.search(content)
    return Pager(scroller, int(count.group(1)) if count else None, bool(EMPTY.search(content)))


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


CLASSIFICATION_COMBOS = (
    ("area", "areaDireitoCombo"),
    ("jurisdiction", "jurisdicaoCombo"),
    ("judicial_class", "classeJudicialCombo"),
)


def remote_classification(html: str) -> dict[str, str] | None:
    """The area, jurisdiction and class the draft shows (the selected option of each combo); None if not shown."""
    soup = BeautifulSoup(html, "html.parser")
    found = {}
    for key, suffix in CLASSIFICATION_COMBOS:
        selects = [s for s in soup.find_all("select") if str(s.get("name") or "").endswith(suffix)]
        if len(selects) != 1:
            return None
        option = selects[0].find("option", selected=True)
        if option is None or option.get("value") in (None, "", jsf.NO_SELECTION):
            return None
        found[key] = text(option)
    return found


# -- subjects --------------------------------------------------------------------------------------------------


def subject_rows(table: Any):
    for row in table.find_all("tr") if table else []:
        cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td", recursive=False)]
        if len(cells) >= 4 and re.fullmatch(r"\d+", cells[1]):
            yield row, cells[1], cells[2], cells[3] == "Sim"


def associated_codes(html: str) -> tuple[list[str], bool]:
    """The codes of the subjects on the draft and whether the grid shows them all (and only readable rows)."""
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
        else:
            unreadable += 1
    paged = pager(html, "l_processoAssuntoListList")
    complete = not unreadable and paged.scroller is None and (paged.total is None or paged.total == len(codes))
    return codes, complete


# -- parties ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PartyRow:
    name: str
    tax_id: str  # digits
    role: str  # upper case, as PJe shows it
    oab: str | None  # "PE12345"

    def is_author(self, cpf: str, name: str) -> bool:
        return self.role in AUTHOR_ROLES and self.tax_id == digits(cpf) and same_name(self.name, name)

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
    complete: bool  # no unreadable row and no pager


def party_row(value: str) -> PartyRow | None:
    match = PARTY_ROW.match(value)
    if match is None:
        return None
    oab = f"{match['uf']}{int(match['oab'])}" if match["oab"] else None
    return PartyRow(match["name"].strip(), digits(match["doc"]), " ".join(match["role"].upper().split()), oab)


def party_grid(html: str, panel_id: str) -> PartyGrid | None:
    """The rows of one pole's panel, each read from its own fields; None if the panel is not rendered."""
    soup = BeautifulSoup(html, "html.parser")
    panel = soup.find(id=panel_id)
    if panel is None:
        return None
    rows, unreadable = [], 0
    for row in data_rows(panel):
        cells = row.find_all("td", recursive=False)
        found = party_row(text(cells[0])) if cells else None
        if found is None:
            unreadable += 1
        else:
            rows.append(found)
    return PartyGrid(tuple(rows), not unreadable and pager(str(panel)).scroller is None)


# -- characteristics -------------------------------------------------------------------------------------------


def priority_labels(html: str) -> tuple[list[str], bool] | None:
    """The priorities saved on the draft, read from their own grid (never from the selector or the page text), and
    whether every row of it could be read. None when neither the grid nor the priority form is rendered."""
    soup = BeautifulSoup(html, "html.parser")
    grid = soup.find(id="processoPrioridadeProcessoAbaList")
    if grid is None:
        return None if soup.find("form", id="formAddPrioridadeProcesso") is None else ([], True)
    labels, unreadable = [], 0
    for row in data_rows(grid):
        cells = row.find_all("td", recursive=False)
        label = text(cells[0]) if cells else ""
        if label:
            labels.append(label)
        else:
            unreadable += 1
    return labels, not unreadable and pager(str(grid)).scroller is None


# -- documents -------------------------------------------------------------------------------------------------


def document_listing(html: str) -> Listing:
    """The rows of the Informativo document grid: stored name, type and description."""
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find(id="processoDocumentoGridList")
    if table is None:
        raise RuntimeError("PJe did not render the draft document list")
    rows, unreadable = [], 0
    for row in data_rows(table):
        cells = row.find_all("td", recursive=False)
        link = row.find("a", title=re.compile(r"\.pdf\s*\(", re.I))
        if len(cells) < 8 or link is None:
            unreadable += 1
            continue
        name = re.sub(r"\s*\([^)]*\)$", "", cast(str, link["title"])).strip()
        rows.append(ListedDocument(name, text(cells[7]), text(cells[6])))
    paged = pager(html, "processoDocumentoGridList")
    complete = not unreadable and paged.scroller is None and (paged.total is None or paged.total == len(rows))
    return Listing(tuple(rows), complete)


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
    href: str  # the row's own opening link, as PJe wrote it (the caller checks it against the portal)
    active: str  # the active pole as the row shows it
    passive: str
    summary: str
    row: Any  # the parsed <tr>, for its actions


@dataclass(frozen=True)
class PendingPage:
    rows: tuple[PendingRow, ...]
    unreadable: int  # data rows whose ID, link or parties could not be told apart
    pager: Pager


def pending_page(html: str, update_path: str) -> PendingPage:
    """Each row of the Não Protocolados grid, read column by column, and what could not be read.

    The ID is the one of the row's opening link, and the cell of that link must show it; the parties are the one cell
    that separates the poles with `` X ``.
    """
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find(id="consultaProcessoNaoProtocoladoGridList")
    if table is None:
        raise RuntimeError("PJe did not render the unfiled-process results")
    found, unreadable = [], 0
    for row in data_rows(table):
        parsed = _pending_row(row, update_path)
        if parsed is None:
            unreadable += 1
        else:
            found.append(parsed)
    return PendingPage(tuple(found), unreadable, pager(html, "consultaProcessoNaoProtocoladoGridList"))


def _pending_row(row: Any, update_path: str) -> PendingRow | None:
    links = [
        link
        for link in row.find_all("a", href=True)
        if urlsplit(cast(str, link["href"])).path == update_path
        and parse_qs(urlsplit(cast(str, link["href"])).query).get("idProcesso")
    ]
    ids = {tuple(parse_qs(urlsplit(cast(str, link["href"])).query).get("idProcesso", [])) for link in links}
    if len(ids) != 1 or len(next(iter(ids))) != 1 or not next(iter(ids))[0].isdigit():
        return None
    draft_id = next(iter(ids))[0]
    cells = row.find_all("td", recursive=False)
    id_cells = [cell for cell in cells if any(link in cell.find_all("a") for link in links)]
    if len(id_cells) != 1 or digits(text(id_cells[0])) != draft_id:
        return None
    party_cells = [cell for cell in cells if len(re.findall(r"\sX\s", f" {text(cell)} ")) == 1]
    if len(party_cells) != 1:
        return None
    summary = text(party_cells[0])
    active, passive = re.split(r"\sX\s", f" {summary} ", maxsplit=1)
    return PendingRow(draft_id, cast(str, links[0]["href"]), active.strip(), passive.strip(), summary, row)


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


def created_location(html: str) -> str:
    """The draft URL PJe redirects to after Incluir (the A4J ``Location`` meta)."""
    redirect = BeautifulSoup(html, "html.parser").find("meta", attrs={"name": "Location"})
    location = str(redirect.get("content", "")) if redirect is not None else ""
    if not location:
        raise RuntimeError("PJe did not return a new draft URL after Incluir")
    return location
