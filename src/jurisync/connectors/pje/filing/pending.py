"""Não Protocolados: find drafts, page by page, and delete one under column guards.

A search reads every page of the results (up to ``MAX_PAGES``) and keeps every row as listed, a repeated ID included.
It is *complete* only when nothing on any page was unreadable and the rows read add up to the count PJe announces (or
PJe says in so many words that nothing was found). A partial search never proves a draft absent, nor is it ground for a
deletion.

A deletion needs a complete search with exactly one row of the draft, whose number column shows exactly its ID and
whose active pole ends with the author's whole name. It then goes back to the page of that row and takes the row, its
Remover and the ViewState from that one answer, right before posting. Only a complete search without the draft
confirms the deletion.
"""

import logging
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.parsing import PendingRow, ends_with_name, pager, pending_page, remover_action
from jurisync.connectors.pje.filing.parties import masked_cpf
from jurisync.connectors.pje.filing.transport import DraftMismatch, DraftRef, Inconclusive, PjeTransport
from jurisync.core.filing import FilingRejected

log = logging.getLogger(__name__)

FORM = "consultaProcessoNaoProtocoladoForm"
GRID = "consultaProcessoNaoProtocoladoGridList"
MAX_PAGES = 20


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
        """The first page of a search by name, by CPF, or with no filter (every draft of the account)."""
        t = self.t
        name = (name or "").strip()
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

    def _goto(self, html: str, scroller: str, page: int) -> str:
        """Ask the grid's datascroller for ``page`` (the RichFaces scroller takes the page number as its value)."""
        t = self.t
        node = BeautifulSoup(html, "html.parser").find(id=scroller)
        owner = node.find_parent("form") if node is not None else None
        fields = jsf.form_fields(html, str(owner["id"])) if owner is not None and owner.get("id") else {}
        return t.ajax(t.pending_url, fields, "_viewRoot", {scroller: str(page), "ajaxSingle": scroller}, read=True)

    def _page(self, name: str | None, cpf: str | None, page: int) -> str:
        """The answer that shows ``page`` of the search, reached from its first page."""
        html = self._first_page(name, cpf)
        for number in range(2, page + 1):
            scroller = pager(html, GRID).scroller
            if scroller is None:
                raise Inconclusive("PJe no longer shows the page of the draft")
            html = self._goto(html, scroller, number)
        return html

    def search(self, *, name: str | None = None, cpf: str | None = None) -> PendingSearch:
        """Every result of the search, through all its pages."""
        html = self._first_page(name, cpf)
        rows: list[FoundRow] = []
        unreadable, total, empty = 0, None, False
        for page in range(1, MAX_PAGES + 1):
            parsed = pending_page(html, self.update_path)
            unreadable += parsed.unreadable
            for row in parsed.rows:
                try:
                    rows.append(FoundRow(row, page, self.t.draft_ref(row.href, row.draft_id).url))
                except DraftMismatch:
                    unreadable += 1  # a link outside this portal's draft pages is not a row we can act on
            if page == 1:
                total, empty = parsed.pager.total, parsed.pager.empty
            elif parsed.pager.total != total:
                unreadable += 1  # the count changed while paging: the pages do not add up
            if parsed.pager.scroller is None or (total is not None and len(rows) + unreadable >= total):
                break
            html = self._goto(html, parsed.pager.scroller, page + 1)
        if total is not None:
            complete = not unreadable and len(rows) == total
        else:
            complete = not unreadable and not rows and empty
        return PendingSearch(tuple(rows), complete, total)

    def find(self, draft_id: str, *, cpf: str | None, name: str | None) -> FoundRow | None:
        """The draft's one row, with the author in its active pole when ``name`` is given.

        Without a CPF the search has no filter (a draft without an author is not found by a party search). Raises when
        the search is partial (an absence would prove nothing) or the row is repeated or names someone else.
        """
        result = self.search(cpf=cpf)
        rows = result.with_id(draft_id)
        if len(rows) > 1:
            raise DraftMismatch("PJe listed one draft ID more than once")
        if rows:
            if name is not None and not ends_with_name(rows[0].row.active, name):
                raise DraftMismatch("The draft's active pole does not show the author")
            return rows[0]
        if not result.complete:
            raise Inconclusive("PJe showed only part of Não Protocolados")
        return None

    def draft(self, draft_id: str, *, cpf: str | None, name: str | None) -> DraftRef | None:
        found = self.find(draft_id, cpf=cpf, name=name)
        return None if found is None else DraftRef(draft_id, found.url)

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
        if not ends_with_name(rows[0].row.active, name):
            raise FilingRejected("O polo ativo do rascunho não mostra o autor; nada foi excluído.")
        # Back to the row's own page: the row, its Remover and the ViewState all come from this one answer.
        html = self._page(None, cpf, rows[0].page)
        parsed = pending_page(html, self.update_path)
        fresh = [row for row in parsed.rows if row.draft_id == draft_id]
        if parsed.unreadable or len(fresh) != 1 or not ends_with_name(fresh[0].active, name):
            raise FilingRejected("A página do rascunho mudou antes da exclusão; nada foi excluído.")
        try:
            self.t.draft_ref(fresh[0].href, draft_id)
        except DraftMismatch:
            raise FilingRejected("O rascunho não é deste portal; nada foi excluído.") from None
        form, container, action = remover_action(fresh[0].row)
        self.posted = True
        self.t.ajax(self.t.pending_url, jsf.form_fields(str(form), str(form["id"])), container, action, read=False)
        after = self.search(cpf=cpf)
        if after.with_id(draft_id) or not after.complete:
            raise DeleteUnconfirmed("PJe did not confirm the draft is gone from Não Protocolados")
        log.info("PJe draft removed from Não Protocolados")
