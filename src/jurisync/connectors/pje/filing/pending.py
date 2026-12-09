"""Não Protocolados: find drafts, page by page, and delete one under column guards.

A search reads every page of the results (up to ``MAX_PAGES``); one that could not read them all is *partial*, and a
partial search never proves a draft absent. A deletion posts the row's own Remover only when the row's number column
shows exactly the draft's ID and its active pole names the author; it is confirmed only by a complete search.
"""

import logging
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.parsing import PendingRow, name_matches, pager, pending_rows, remover_action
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
class PendingSearch:
    rows: tuple[PendingRow, ...]
    complete: bool

    def with_id(self, draft_id: str) -> list[PendingRow]:
        return [row for row in self.rows if row.draft_id == draft_id]


class PendingStep:
    def __init__(self, transport: PjeTransport) -> None:
        self.t = transport
        self.update_path = urlsplit(transport.update_url).path
        self.posted = False  # whether a Remover was sent (from then on, a failure leaves the outcome uncertain)

    def _first_page(self, name: str | None, cpf: str | None) -> str:
        t = self.t
        name = (name or "").strip()
        if not (name or cpf):
            raise ValueError("Name or CPF is required to search Não Protocolados")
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

    def _next_page(self, html: str, scroller: str, page: int) -> str:
        """Ask the grid's datascroller for ``page`` (the RichFaces scroller takes the page number as its value)."""
        t = self.t
        form = BeautifulSoup(html, "html.parser").find(id=scroller)
        owner = form.find_parent("form") if form is not None else None
        fields = jsf.form_fields(html, str(owner["id"])) if owner is not None and owner.get("id") else {}
        return t.ajax(t.pending_url, fields, "_viewRoot", {scroller: str(page), "ajaxSingle": scroller}, read=True)

    def search(self, *, name: str | None = None, cpf: str | None = None) -> PendingSearch:
        """Every result of the search, through all its pages; ``complete`` False when they could not all be read."""
        html = self._first_page(name, cpf)
        rows: dict[str, PendingRow] = {}
        for page in range(1, MAX_PAGES + 1):
            found = pending_rows(html, self.update_path)
            new = [row for row in found if row.draft_id not in rows]
            rows.update((row.draft_id, row) for row in found)
            paged = pager(html, GRID)
            if paged.total is not None and len(rows) >= paged.total:
                return PendingSearch(tuple(rows.values()), len(rows) == paged.total)
            if paged.scroller is None:
                return PendingSearch(tuple(rows.values()), paged.total is None or len(rows) == paged.total)
            if not new and page > 1:
                break
            html = self._next_page(html, paged.scroller, page + 1)
        return PendingSearch(tuple(rows.values()), False)

    def find(self, draft_id: str, *, cpf: str, name: str) -> PendingRow | None:
        """The draft's row in a search by the author's CPF, with the author in its active pole.

        Raises when the search is partial (an absence would prove nothing) or the row is ambiguous.
        """
        result = self.search(cpf=cpf)
        rows = result.with_id(draft_id)
        if len(rows) > 1:
            raise RuntimeError("PJe returned more than one row for one draft ID")
        if rows:
            if not name_matches(rows[0].active, name):
                raise DraftMismatch("The draft's active pole does not show the author")
            return rows[0]
        if not result.complete:
            raise Inconclusive("PJe showed only part of Não Protocolados")
        return None

    def draft(self, draft_id: str, *, cpf: str, name: str) -> DraftRef | None:
        row = self.find(draft_id, cpf=cpf, name=name)
        return None if row is None else self.t.draft_ref(row.url, draft_id)

    def delete(self, draft_id: str, *, name: str, cpf: str | None = None) -> None:
        """Remove one draft with its row's own Remover. Irreversible.

        Every guard runs before the Remover is posted; a guard that fails raises ``FilingRejected`` (nothing was done).
        After the post, only a complete search without the draft confirms it; otherwise ``DeleteUnconfirmed``.
        """
        if not re.fullmatch(r"\d{1,12}", draft_id or ""):
            raise ValueError("draft_id must be the numeric draft number")
        if not (name or "").strip():
            raise ValueError("The author's name is required to delete a draft")
        query = {"cpf": cpf} if cpf else {"name": name.split()[0][:4]}
        result = self.search(**query)
        rows = result.with_id(draft_id)
        if len(rows) != 1:
            raise FilingRejected("O rascunho não aparece uma única vez em Não Protocolados; nada foi excluído.")
        row = rows[0]
        if not name_matches(row.active, name):
            raise FilingRejected("O polo ativo do rascunho não mostra o autor; nada foi excluído.")
        try:
            self.t.draft_ref(row.url, draft_id)
        except DraftMismatch:
            raise FilingRejected("O rascunho não é deste portal; nada foi excluído.") from None
        form, container, action = remover_action(row.row)
        # The row's own form fields and the last answer's ViewState go with the post.
        self.posted = True
        self.t.ajax(self.t.pending_url, jsf.form_fields(str(form), str(form["id"])), container, action, read=False)
        after = self.search(**query)
        if after.with_id(draft_id) or not after.complete:
            raise DeleteUnconfirmed("PJe did not confirm the draft is gone from Não Protocolados")
        log.info("PJe draft removed from Não Protocolados")
