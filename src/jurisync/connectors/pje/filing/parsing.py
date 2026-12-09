"""Pure readers of the draft pages: HTML in, values out. No request is made here.

A grid that PJe pages (a RichFaces datascroller) or that announces more results than it shows is read as *partial*:
its absences prove nothing, so callers treat it as inconclusive.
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


def _words(value: str) -> set[str]:
    plain = "".join(char for char in unicodedata.normalize("NFD", value.lower()) if unicodedata.category(char) != "Mn")
    return set(re.findall(r"[a-z0-9]+", plain))


def name_matches(actual: str, expected: str) -> bool:
    """Every word of ``expected`` appears in ``actual`` (accents and case ignored)."""
    wanted = _words(expected)
    return bool(wanted) and wanted <= _words(actual)


def has_identifier(text: str, identifier: str) -> bool:
    """Whether ``text`` shows the CPF/CNPJ ``identifier`` as one whole number (not inside a longer one)."""
    wanted = re.sub(r"\D", "", identifier)
    if not wanted:
        return False
    numbers = re.findall(r"\d[\d.\-/]*\d|\d", text)
    return any(re.sub(r"\D", "", number) == wanted for number in numbers)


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


# -- paging ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Pager:
    scroller: str | None  # the datascroller's component id, when the grid is paged
    total: int | None  # the "N resultados encontrados" count, when shown


def pager(html: str, near: str | None = None) -> Pager:
    """The datascroller and the result count of a page (of the element ``near`` when given)."""
    soup = BeautifulSoup(html, "html.parser")
    scope: Any = soup
    if near is not None:
        node = soup.find(id=near)
        scope = node.find_parent("form") or node.parent if node is not None else soup
        scope = scope or soup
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
    count = TOTAL.search(text(scope))
    return Pager(scroller, int(count.group(1)) if count else None)


# -- subjects --------------------------------------------------------------------------------------------------


def subject_rows(table: Any):
    for row in table.find_all("tr") if table else []:
        cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td", recursive=False)]
        if len(cells) >= 4 and re.fullmatch(r"\d+", cells[1]):
            yield row, cells[1], cells[2], cells[3] == "Sim"


def associated_codes(html: str) -> tuple[list[str], bool]:
    """The codes of the subjects on the draft and whether the grid shows them all."""
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find(id="l_processoAssuntoListList")
    if table is None:
        raise RuntimeError("PJe did not render the draft's subject list")
    codes = []
    for row in table.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) > 1 and re.fullmatch(r"\d+", cells[1].get_text(" ", strip=True)):
            codes.append(cells[1].get_text(" ", strip=True))
    paged = pager(html, "l_processoAssuntoListList")
    complete = paged.scroller is None and (paged.total is None or paged.total <= len(codes))
    return codes, complete


# -- parties ---------------------------------------------------------------------------------------------------


def pole_rows(html: str, panel_id: str) -> tuple[list[str], bool] | None:
    """The text of each row of a party panel and whether the panel shows every row; None if not rendered."""
    soup = BeautifulSoup(html, "html.parser")
    panel = soup.find(id=panel_id)
    if panel is None:
        return None
    rows = [text(row) for row in panel.find_all("tr", class_="rich-table-row")]
    if not rows:  # older layouts without the row class
        rows = [text(row) for row in panel.find_all("tr") if text(row)]
    return rows, pager(str(panel)).scroller is None


def has_party(rows: list[str], identifier: str, name: str) -> bool:
    """A row that shows this exact CPF/CNPJ and this name (homonyms with another number do not count)."""
    return any(has_identifier(row, identifier) and name_matches(row, name) for row in rows)


# -- characteristics -------------------------------------------------------------------------------------------


def priority_labels(html: str) -> list[str] | None:
    """The priorities saved on the draft, read from their own grid (never from the selector or the page text).

    None when the grid is not rendered at all: the page could not be read.
    """
    soup = BeautifulSoup(html, "html.parser")
    grid = soup.find(id="processoPrioridadeProcessoAbaList")
    if grid is None:
        return None if soup.find("form", id="formAddPrioridadeProcesso") is None else []
    labels = []
    for row in grid.find_all("tr"):
        for cell in row.find_all("td", recursive=False):
            value = text(cell)
            if value:
                labels.append(value)
    return labels


# -- documents -------------------------------------------------------------------------------------------------


def document_listing(html: str) -> Listing:
    """The rows of the Informativo document grid: stored name, type and description."""
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find(id="processoDocumentoGridList")
    if table is None:
        raise RuntimeError("PJe did not render the draft document list")
    rows = []
    for row in table.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) < 8:
            continue
        link = row.find("a", title=re.compile(r"\.pdf\s*\(", re.I))
        if link is None:
            continue
        name = re.sub(r"\s*\([^)]*\)$", "", cast(str, link["title"])).strip()
        rows.append(ListedDocument(name, text(cells[7]), text(cells[6])))
    paged = pager(html, "processoDocumentoGridList")
    complete = paged.scroller is None and (paged.total is None or paged.total <= len(rows))
    return Listing(tuple(rows), complete)


def messages(html: str) -> int:
    """How many error messages PJe rendered (their text may quote the content, so only the count leaves here)."""
    return len(BeautifulSoup(html, "html.parser").select(".rich-messages-label"))


# -- Não Protocolados ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PendingRow:
    draft_id: str
    url: str
    active: str  # the active pole as the row shows it
    passive: str
    summary: str
    row: Any  # the parsed <tr>, for its actions


def pending_rows(html: str, update_path: str) -> list[PendingRow]:
    """Each row of the Não Protocolados grid with its draft ID, read column by column.

    The ID is the one of the row's opening link, and the cell of that link must show it; the parties are the cell
    that separates the poles with `` X ``. A row whose columns cannot be told apart raises: a guard needs them.
    """
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find(id="consultaProcessoNaoProtocoladoGridList")
    if table is None:
        raise RuntimeError("PJe did not render the unfiled-process results")
    found = []
    for row in table.find_all("tr"):
        links = [
            link
            for link in row.find_all("a", href=True)
            if urlsplit(cast(str, link["href"])).path == update_path
            and parse_qs(urlsplit(cast(str, link["href"])).query).get("idProcesso")
        ]
        if not links:
            continue
        ids = {tuple(parse_qs(urlsplit(cast(str, link["href"])).query).get("idProcesso", [])) for link in links}
        if len(ids) != 1 or len(next(iter(ids))) != 1 or not next(iter(ids))[0].isdigit():
            raise RuntimeError("PJe returned a draft row without one numeric ID")
        draft_id = next(iter(ids))[0]
        cells = row.find_all("td", recursive=False)
        id_cells = [cell for cell in cells if any(link in cell.find_all("a") for link in links)]
        if len(id_cells) != 1 or re.sub(r"\D", "", text(id_cells[0])) != draft_id:
            raise RuntimeError("PJe returned a draft row whose number column does not show its ID")
        party_cells = [cell for cell in cells if len(re.findall(r"\sX\s", f" {text(cell)} ")) == 1]
        if len(party_cells) != 1:
            raise RuntimeError("PJe returned a draft row whose parties column could not be read")
        summary = text(party_cells[0])
        active, passive = re.split(r"\sX\s", f" {summary} ", maxsplit=1)
        found.append(PendingRow(draft_id, cast(str, links[0]["href"]), active.strip(), passive.strip(), summary, row))
    return found


def remover_action(row: Any) -> tuple[Any, str, dict[str, str]]:
    """(form, container, parameters) of the row's own Remover link."""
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
