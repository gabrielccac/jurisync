"""Não Protocolados: find drafts, page by page, and delete one under column guards.

TRF5 1G (captured 12/2026) lists the account's drafts on the GET itself, 20 per page, with no result count; the pages
come from a ``rich:inputNumberSlider`` in its own form after the grid. That listing holds drafts that are not ours and
is never read: every search filters by the author's name and/or CPF, and pages only through the filtered result (a
search without a filter is refused before any request). A search reads every page the slider announces for it (up to
``MAX_PAGES``) and keeps every row as listed, a repeated ID included. It is *complete* only when every page was
read, each answer is the page asked for with the same number of pages, every page but the last holds as many rows
as the first (20 on TRF5) and no row was unreadable. A partial search never proves a draft absent, nor is it ground for a deletion.

A deletion needs a complete search by the author's CPF with exactly one row of the draft, whose link names exactly its
ID and whose active pole (its own element in the row) is the author's whole name. It then goes back to the page of that row and takes the row, its
Remover and the ViewState from that one answer, right before posting. Only a complete search without the draft
confirms the deletion.
"""

import logging
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.parsing import (
    PendingRow,
    page_slider,
    pending_page,
    remover_action,
    same_name,
)
from jurisync.connectors.pje.filing.parties import masked_cpf
from jurisync.connectors.pje.filing.transport import DraftMismatch, DraftRef, Inconclusive, PjeTransport
from jurisync.core.filing import FilingRejected

log = logging.getLogger(__name__)

FORM = "consultaProcessoNaoProtocoladoForm"
GRID = "consultaProcessoNaoProtocoladoGridList"
MAX_PAGES = 50


class DeleteUnconfirmed(RuntimeError):
    """The Remover was posted but a complete search could not confirm the draft is gone."""


@dataclass(frozen=True)
class FoundRow:
    row: PendingRow
    page: int
    url: str  # the row's own link, checked: this portal's update.seam of this ID

    @property
    def draft_id(self) -> str:
        return self.row.draft_id


@dataclass(frozen=True)
class PendingSearch:
    rows: tuple[FoundRow, ...]  # every row as listed, repeated IDs kept
    complete: bool
    total: int | None

    def with_id(self, draft_id: str) -> list[FoundRow]:
        return [found for found in self.rows if found.draft_id == draft_id]


class PendingStep:
    def __init__(self, transport: PjeTransport) -> None:
        self.t = transport
        self.update_path = urlsplit(transport.update_url).path
        self.posted = False  # whether a Remover was sent (from then on, a failure leaves the outcome uncertain)

    def _first_page(self, name: str | None, cpf: str | None) -> str:
        """The first page of a search by the author's name and/or CPF. Without either it is refused before any
        request: the unfiltered listing holds the account's other drafts and is never read."""
        t = self.t
        name = (name or "").strip()
        if not (name or cpf):
            raise ValueError("Não Protocolados is only searched by the author's name or CPF")
        html = t.get(t.pending_url)
        soup = BeautifulSoup(html, "html.parser")
        fields = jsf.form_fields(html, FORM)
        if name:
            fields[str(jsf.field(soup, "nomeParteDecoration:nomeParte")["name"])] = name
        if cpf:
            fields[str(jsf.field(soup, "numeroCPFCNPJRadioCPFCNPJ:numeroCPFCNPJCPF")["name"])] = masked_cpf(cpf)
            radios = [
                radio
                for radio in soup.find_all("input", attrs={"type": "radio"})
                if "numeroCPFCNPJRadioCPFCNPJ" in str(radio.get("name") or "") and radio.get("value") == "false"
            ]
            if len(radios) != 1:
                raise RuntimeError("PJe did not render the CPF selection")
            fields[str(radios[0]["name"])] = "false"
        return t.submit(t.pending_url, fields, jsf.field(soup, f"{FORM}:consulta"), read=True)

    def _goto(self, html: str, page: int) -> str:
        """Move the page slider to ``page`` (its form's fields, the page number and the action its change submits)."""
        t = self.t
        slider = page_slider(html, GRID)
        if slider is None or not 1 <= page <= slider.pages:
            raise Inconclusive("PJe no longer shows the page of the draft")
        fields = jsf.form_fields(html, slider.form)
        fields[slider.field] = str(page)
        return t.ajax(t.pending_url, fields, "_viewRoot", {slider.action: slider.action}, read=True)

    def _page(self, name: str | None, cpf: str | None, page: int) -> str:
        """The answer that shows ``page`` of the search, reached from its first page."""
        html = self._first_page(name, cpf)
        return html if page == 1 else self._goto(html, page)

    def search(self, *, name: str | None = None, cpf: str | None = None) -> PendingSearch:
        """Every result of the search, through all the pages its slider announces."""
        html = self._first_page(name, cpf)
        rows: list[FoundRow] = []
        unreadable, pages, read, full = 0, 1, 0, 0
        for page in range(1, MAX_PAGES + 1):
            parsed = pending_page(html, self.update_path)
            read = page
            unreadable += parsed.unreadable
            for row in parsed.rows:
                try:
                    rows.append(FoundRow(row, page, self.t.draft_ref(row.href, row.draft_id, issued=True).url))
                except DraftMismatch:
                    unreadable += 1  # a link outside this portal's draft pages is not a row we can act on
            shown = parsed.slider.pages if parsed.slider is not None else 1
            if page == 1:
                pages = shown
            elif parsed.slider is None or shown != pages or parsed.slider.page != page:
                unreadable += 1  # not the page asked for, or the number of pages changed while paging
                break
            size = len(parsed.rows) + parsed.unreadable
            full = size if page == 1 else full
            if (page < pages and size != full) or (pages > 1 and not 0 < size <= full):
                unreadable += 1  # every page before the last is as full as the first: rows are missing
            if page >= pages:
                break
            html = self._goto(html, page + 1)
        complete = not unreadable and read == pages
        return PendingSearch(tuple(rows), complete, len(rows) if complete else None)

    def find(self, draft_id: str, *, cpf: str | None, name: str | None) -> FoundRow | None:
        """The draft's one row in a search by the author's CPF (or, without one, by name), with the author in its
        active pole when ``name`` is given. Raises when the search is partial (an absence would prove nothing) or the
        row is repeated or names someone else; a search with neither is refused."""
        result = self.search(cpf=cpf) if cpf else self.search(name=name)
        rows = result.with_id(draft_id)
        if len(rows) > 1:
            raise DraftMismatch("PJe listed one draft ID more than once")
        if rows:
            if name is not None and not same_name(rows[0].row.active, name):
                raise DraftMismatch("The draft's active pole does not show the author")
            return rows[0]
        if not result.complete:
            raise Inconclusive("PJe showed only part of Não Protocolados")
        return None

    def draft(self, draft_id: str, *, cpf: str | None, name: str | None) -> DraftRef | None:
        found = self.find(draft_id, cpf=cpf, name=name)
        return None if found is None else DraftRef(draft_id, found.url, issued=True)

    def delete(self, draft_id: str, *, name: str, cpf: str) -> None:
        """Remove one draft with its row's own Remover. Irreversible.

        Every guard runs before the Remover is posted; a guard that fails raises ``FilingRejected`` (nothing was sent).
        After the post, only a complete search without the draft confirms it; otherwise ``DeleteUnconfirmed``.
        """
        if not re.fullmatch(r"\d{1,12}", draft_id or ""):
            raise ValueError("draft_id must be the numeric draft number")
        if not (name or "").strip() or len(re.sub(r"\D", "", cpf or "")) != 11:
            raise ValueError("The author's name and CPF are required to delete a draft")
        result = self.search(cpf=cpf)
        if not result.complete:
            raise FilingRejected("A busca em Não Protocolados não pôde ser lida por inteiro; nada foi excluído.")
        rows = result.with_id(draft_id)
        if len(rows) != 1:
            raise FilingRejected("O rascunho não aparece uma única vez em Não Protocolados; nada foi excluído.")
        if not same_name(rows[0].row.active, name):
            raise FilingRejected("O polo ativo do rascunho não mostra o autor; nada foi excluído.")
        # Back to the row's own page: the row, its Remover and the ViewState all come from this one answer.
        html = self._page(None, cpf, rows[0].page)
        parsed = pending_page(html, self.update_path)
        fresh = [row for row in parsed.rows if row.draft_id == draft_id]
        if parsed.unreadable or len(fresh) != 1 or not same_name(fresh[0].active, name):
            raise FilingRejected("A página do rascunho mudou antes da exclusão; nada foi excluído.")
        try:
            self.t.draft_ref(fresh[0].href, draft_id, issued=True)
        except DraftMismatch:
            raise FilingRejected("O rascunho não é deste portal; nada foi excluído.") from None
        form, container, action = remover_action(fresh[0].row)
        self.posted = True
        self.t.ajax(self.t.pending_url, jsf.form_fields(str(form), str(form["id"])), container, action, read=False)
        after = self.search(cpf=cpf)
        if after.with_id(draft_id) or not after.complete:
            raise DeleteUnconfirmed("PJe did not confirm the draft is gone from Não Protocolados")
        log.info("PJe draft removed from Não Protocolados")
