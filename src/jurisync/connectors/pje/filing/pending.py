"""Não Protocolados: find drafts, page by page, and delete one under column guards.

TRF5 1G (captured 12/2026) lists the account's drafts on the GET itself, 20 per page (the profile's
``page_capacity``), with no result count; the pages come from a ``rich:inputNumberSlider`` in its own form after the
grid. Public searches always filter by the author's name and/or CPF. For a draft bound to a local checkpoint the
office listing is scanned for that exact ID without filtering by party. A search
reads every page the slider announces for it (up to ``MAX_PAGES``) and keeps every row as listed, a repeated ID
included. It is *complete* only when every page was read, each answer is the page asked for with the same number of
pages, every page but the last holds the portal's page capacity (20 on TRF5) and no row was unreadable. A partial
search never proves a draft absent, nor is it ground for a deletion.

Both paths require exactly one row and recheck it immediately before posting its own Remover. A checkpoint pins the
class and date in the regular flow, and the class and incidental editor in the incidental flow. Both paths confirm
absence in a complete list and independently in a new session.
"""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.parsing import (
    INCIDENT_EDITOR,
    PendingPage,
    PendingRow,
    digits,
    messages,
    page_slider,
    pending_page,
    remover_action,
    same_name,
)
from jurisync.connectors.pje.filing.parties import masked_cpf
from jurisync.connectors.pje.filing.profiles import PjeFilingProfile, profile_for
from jurisync.connectors.pje.filing.transport import DraftMismatch, DraftRef, Inconclusive, PjeTransport
from jurisync.core.filing import FilingRejected
from jurisync.core.http import UnsafeUrlError, require_url

log = logging.getLogger(__name__)

FORM = "consultaProcessoNaoProtocoladoForm"
GRID = "consultaProcessoNaoProtocoladoGridList"
MAX_PAGES = 50


class DeleteUnconfirmed(RuntimeError):
    """The Remover was posted but the checks could not confirm the draft is gone."""


@dataclass(frozen=True)
class CheckpointDraft:
    id: str
    judicial_class: str
    created_on: date | None
    incidental: bool = False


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
    def __init__(
        self, transport: PjeTransport, *, capacity: int | None = None, profile: PjeFilingProfile | None = None
    ) -> None:
        """The profile is ``profile``, else the transport portal's own, resolved before anything else: a portal
        without one is refused here (``NotSupported``), before any search or deletion, and a profile of another portal
        too (``ValueError``), whatever ``capacity`` says. ``capacity``: the rows of a full Não Protocolados page (a full
        page is the only evidence that a page before the last lost no row), by default the profile's."""
        profile = profile or profile_for(transport.portal.key)
        if profile.portal != transport.portal.key:
            raise ValueError("The filing profile is another portal's")
        if capacity is not None and capacity < 1:
            raise ValueError("A page holds at least one row")
        self.t = transport
        self.update_path = urlsplit(transport.regular_update_url).path
        self.capacity = capacity if capacity is not None else profile.page_capacity
        self.grid_only_pagination = profile.pending_grid_only_pagination
        self.unassigned_active_label = profile.unassigned_active_label
        self.posted = False  # whether a Remover was sent (from then on, a failure leaves the outcome uncertain)
        self._filter: tuple[str, str] | None = None

    def _first_page(self, name: str | None, cpf: str | None) -> str:
        """The first page of a search by the author's name and/or CPF. Without either it is refused before any
        request: the unfiltered listing holds the account's other drafts and is never read. Of the GET only the search
        form is taken (its grid, the account's whole listing, is never parsed), and the answer must echo the filter."""
        t = self.t
        name = (name or "").strip()
        if not (name or cpf):
            raise ValueError("Não Protocolados is only searched by the author's name or CPF")
        page = t.get(t.pending_url)
        form = BeautifulSoup(page, "html.parser").find("form", id=FORM)
        if form is None:
            raise RuntimeError("PJe did not render the Não Protocolados search form")
        html = str(form)  # the search form alone
        soup = BeautifulSoup(html, "html.parser")
        fields = jsf.form_fields(html, FORM)
        masked = masked_cpf(cpf) if cpf else ""
        fields[str(jsf.field(soup, "nomeParteDecoration:nomeParte")["name"])] = name
        fields[str(jsf.field(soup, "numeroCPFCNPJRadioCPFCNPJ:numeroCPFCNPJCPF")["name"])] = masked
        if cpf:
            radios = [
                radio
                for radio in soup.find_all("input", attrs={"type": "radio"})
                if "numeroCPFCNPJRadioCPFCNPJ" in str(radio.get("name") or "") and radio.get("value") == "false"
            ]
            if len(radios) != 1:
                raise RuntimeError("PJe did not render the CPF selection")
            fields[str(radios[0]["name"])] = "false"
        self._filter = (name, digits(masked))
        answer = t.submit(t.pending_url, fields, jsf.field(soup, f"{FORM}:consulta"), read=True)
        self._check_filter(answer)
        return answer

    def _check_filter(self, html: str, *, paginated: bool = False) -> None:
        """An answer is the filtered result only if it echoes the filter it was asked for and carries no message
        (a validation answer can come back with the account's whole listing)."""
        if messages(html):
            raise Inconclusive("PJe answered the Não Protocolados search with a message")
        soup = BeautifulSoup(html, "html.parser")
        form = soup.find("form", id=FORM)
        if form is None:
            # Some RichFaces sliders replace only the grid in the previously checked filtered view.
            if (
                paginated
                and self.grid_only_pagination
                and self._filter is not None
                and self.t.answer_state
                and soup.find("meta", attrs={"name": "Ajax-Response", "content": "true"})
                and soup.find(
                    "meta", attrs={"name": "Ajax-Update-Ids", "content": "consultaProcessoNaoProtocoladoGrid"}
                )
                and soup.find(id=GRID)
            ):
                return
            raise Inconclusive("PJe did not show which filter its Não Protocolados answer applied")
        soup = BeautifulSoup(str(form), "html.parser")
        shown_name = str(jsf.field(soup, "nomeParteDecoration:nomeParte").get("value") or "").strip()
        shown_cpf = digits(str(jsf.field(soup, "numeroCPFCNPJRadioCPFCNPJ:numeroCPFCNPJCPF").get("value") or ""))
        if (shown_name, shown_cpf) != self._filter:
            raise Inconclusive("PJe answered Não Protocolados with another filter")

    def _goto(self, html: str, page: int) -> str:
        """Move the page slider to ``page`` (its form's fields, the page number and the action its change submits)."""
        t = self.t
        slider = page_slider(html, GRID)
        if slider is None or not 1 <= page <= slider.pages:
            raise Inconclusive("PJe no longer shows the page of the draft")
        fields = jsf.form_fields(html, slider.form)
        fields[slider.field] = str(page)
        answer = t.ajax(t.pending_url, fields, "_viewRoot", {slider.action: slider.action}, read=True)
        self._check_filter(answer, paginated=True)
        return answer

    def _office_page(self) -> str:
        html = self.t.get(self.t.pending_url)
        self._filter = ("", "")
        self._check_filter(html)
        return html

    def _rows(self, page: PendingPage, exact_id: str | None, include_incidents: bool = False) -> tuple[PendingRow, ...]:
        if exact_id is None and not include_incidents:
            return page.rows
        return tuple(row for row in (*page.rows, *page.incidents) if exact_id is None or row.draft_id == exact_id)

    def _row_url(self, row: PendingRow) -> str:
        url = urljoin(self.t.regular_update_url, row.href)
        incident_path = self.update_path.removesuffix("update.seam") + INCIDENT_EDITOR
        if urlsplit(url).path == incident_path:
            try:
                require_url(url, hosts={self.t.portal.host}, path_prefix=incident_path, label="PJe incidental draft")
            except UnsafeUrlError:
                raise DraftMismatch("PJe linked an incidental draft outside this portal") from None
            return url
        return self.t.draft_ref(row.href, row.draft_id, issued=True).url

    def search(self, *, name: str | None = None, cpf: str | None = None) -> PendingSearch:
        """Every result of the filtered search, through all the pages its slider announces.

        Complete only on positive evidence: the first answer is page 1; every page before the last holds exactly the
        portal's capacity; the last holds 1 to capacity rows and its slider says it is the last; with no slider the
        one page holds fewer rows than the capacity (a full page without a slider could hide a second one); and no
        row was unreadable. Anything else is partial.
        """
        return self._scan(self._first_page(name, cpf))

    def search_checkpoint(self, draft: CheckpointDraft) -> PendingSearch:
        """Scan the office list for a checkpoint ID, without exposing the other rows."""
        return self._scan(self._office_page(), exact_id=draft.id)

    def office_class(self, judicial_class: str) -> tuple[FoundRow, ...]:
        result = self._scan(self._office_page(), judicial_class=judicial_class)
        if not result.complete:
            raise Inconclusive("PJe showed only part of Não Protocolados")
        return result.rows

    def incidental_draft(self, draft_id: str, judicial_class: str) -> DraftRef | None:
        result = self._scan(self._office_page(), exact_id=draft_id)
        if not result.complete:
            raise Inconclusive("PJe showed only part of Não Protocolados")
        if not result.rows:
            return None
        if len(result.rows) != 1 or not result.rows[0].row.matches_class(judicial_class):
            raise DraftMismatch("PJe did not list one draft with the expected ID and class")
        draft = self.t.draft_ref(result.rows[0].url, draft_id, issued=True)
        if not draft.incidental:
            raise DraftMismatch("PJe did not list the draft with an incidental editor")
        return draft

    def _scan(self, html: str, *, exact_id: str | None = None, judicial_class: str | None = None) -> PendingSearch:
        rows: list[FoundRow] = []
        unreadable, pages, read = 0, 1, 0
        for page in range(1, MAX_PAGES + 1):
            parsed = pending_page(html, self.update_path, read_parties=exact_id is None and judicial_class is None)
            read = page
            unreadable += parsed.unreadable
            for row in self._rows(parsed, exact_id, include_incidents=judicial_class is not None):
                if judicial_class is not None and not row.matches_class(judicial_class):
                    continue
                try:
                    rows.append(FoundRow(row, page, self._row_url(row)))
                except DraftMismatch:
                    unreadable += 1  # a link outside this portal's draft pages is not a row we can act on
            size = len(parsed.rows) + parsed.incident_rows + parsed.unreadable
            slider = parsed.slider
            if page == 1:
                pages = slider.pages if slider is not None else 1
                if (slider is not None and slider.page != 1) or (slider is None and size >= self.capacity):
                    unreadable += 1  # not page 1, or a full page whose next page would not be announced
                    break
            elif slider is None or slider.pages != pages or slider.page != page:
                unreadable += 1  # not the page asked for, or the number of pages changed while paging
                break
            if (page < pages and size != self.capacity) or (
                page == pages and pages > 1 and not 0 < size <= self.capacity
            ):
                unreadable += 1  # a page before the last lost rows, or the last one is not a last page
            if page >= pages:
                break
            html = self._goto(html, page + 1)
        complete = not unreadable and read == pages
        return PendingSearch(tuple(rows), complete, len(rows) if complete else None)

    def find(
        self, draft_id: str, *, cpf: str | None, name: str | None, allow_unassigned: bool = False
    ) -> FoundRow | None:
        """The draft's one row in a complete search by the author's CPF (or, without one, by name), with the author in
        its active pole when ``name`` is given. A partial search raises even when the row is in it: a second row of the
        same ID could be in the part not read. Raises too when the row is repeated or names someone else."""
        result = self.search(cpf=cpf) if cpf else self.search(name=name)
        if not result.complete:
            raise Inconclusive("PJe showed only part of Não Protocolados")
        rows = result.with_id(draft_id)
        if len(rows) > 1:
            raise DraftMismatch("PJe listed one draft ID more than once")
        expected_names = (name, self.unassigned_active_label) if allow_unassigned else (name,)
        if (
            rows
            and name is not None
            and not any(expected and same_name(rows[0].row.active, expected) for expected in expected_names)
        ):
            raise DraftMismatch("The draft's active pole does not show the author")
        return rows[0] if rows else None

    def draft(
        self, draft_id: str, *, cpf: str | None, name: str | None, allow_unassigned: bool = False
    ) -> DraftRef | None:
        found = self.find(draft_id, cpf=cpf, name=name, allow_unassigned=allow_unassigned)
        return None if found is None else DraftRef(draft_id, found.url, issued=True)

    def delete(
        self,
        draft_id: str,
        *,
        name: str = "",
        cpf: str = "",
        checkpoint: CheckpointDraft | None = None,
        gone: Callable[[str], bool] | None = None,
    ) -> None:
        """Remove one draft with its row's own Remover. Irreversible.

        Every guard runs before the Remover is posted; a guard that fails raises ``FilingRejected`` (nothing was sent).
        ``gone(link)`` checks the draft's own link in a new session and can require a second search there. Without
        that check nothing is sent. After the post, the deletion is confirmed only by a complete search without
        the draft *and* ``gone``; otherwise ``DeleteUnconfirmed``.
        """
        if not re.fullmatch(r"\d{1,12}", draft_id or ""):
            raise ValueError("draft_id must be the numeric draft number")
        if checkpoint is not None and checkpoint.id != draft_id:
            raise ValueError("The draft ID differs from the checkpoint")
        if checkpoint is None and (not (name or "").strip() or len(digits(cpf)) != 11):
            raise ValueError("The author's name and CPF are required to delete a draft")

        def matches(row: PendingRow) -> bool:
            if checkpoint is not None:
                if checkpoint.incidental:
                    return DraftRef(row.draft_id, row.href).incidental and row.matches_class(checkpoint.judicial_class)
                return checkpoint.created_on is not None and row.matches_creation(
                    checkpoint.judicial_class, checkpoint.created_on
                )
            return same_name(row.active, name)

        def search() -> PendingSearch:
            return self.search_checkpoint(checkpoint) if checkpoint is not None else self.search(cpf=cpf)

        result = search()
        if not result.complete:
            raise FilingRejected("A busca em Não Protocolados não pôde ser lida por inteiro; nada foi excluído.")
        rows = result.with_id(draft_id)
        if len(rows) != 1:
            raise FilingRejected("O rascunho não aparece uma única vez em Não Protocolados; nada foi excluído.")
        if not matches(rows[0].row):
            if checkpoint is not None:
                raise FilingRejected(
                    "A classe ou o editor do incidente diverge do checkpoint; nada foi excluído."
                    if checkpoint.incidental
                    else "A classe ou a data do rascunho diverge do checkpoint; nada foi excluído."
                )
            raise FilingRejected("O polo ativo do rascunho não mostra o autor; nada foi excluído.")
        # Back to the row's own page: the row, its Remover and the ViewState all come from this one answer.
        html = self._office_page() if checkpoint is not None else self._first_page(None, cpf)
        if rows[0].page > 1:
            html = self._goto(html, rows[0].page)
        parsed = pending_page(html, self.update_path, read_parties=checkpoint is None)
        fresh = [row for row in self._rows(parsed, checkpoint.id if checkpoint else None) if row.draft_id == draft_id]
        page = parsed.slider.page if parsed.slider else 1
        if page != rows[0].page or parsed.unreadable or len(fresh) != 1 or not matches(fresh[0]):
            raise FilingRejected("A página do rascunho mudou antes da exclusão; nada foi excluído.")
        try:
            link = self._row_url(fresh[0])
        except DraftMismatch:
            raise FilingRejected("O rascunho não é deste portal; nada foi excluído.") from None
        if self.t.answer_state is None:
            raise FilingRejected("A página do rascunho veio sem estado próprio; nada foi excluído.")
        if gone is None:
            raise FilingRejected("Confirmar a exclusão exige uma sessão nova do portal; nada foi excluído.")
        form, container, action = remover_action(fresh[0].row)
        self.posted = True
        self.t.ajax(self.t.pending_url, jsf.form_fields(str(form), str(form["id"])), container, action, read=False)
        after = search()
        if after.with_id(draft_id) or not after.complete:
            raise DeleteUnconfirmed("PJe did not confirm the draft is gone from Não Protocolados")
        if not gone(link):
            raise DeleteUnconfirmed("The draft's own link did not confirm the draft is gone")
        log.info("PJe draft removed from Não Protocolados")
