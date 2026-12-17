"""Draft subjects (assuntos): search, association and the read-only check.

The subject list and its search form live in the draft's ``assunto`` tab. A page opened by Incluir's link shows that
tab first; one opened by a Não Protocolados link (``tab=form``) shows the "Dados iniciais" tab and no subject list at
all (TRF5, live run 12/2026). So the tab is always opened explicitly, as the other areas' tabs are.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from itertools import count
from typing import Any

from bs4 import BeautifulSoup

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.parsing import associated_codes, subject_grid, subject_rows
from jurisync.connectors.pje.filing.plan import Subject
from jurisync.connectors.pje.filing.transport import DraftRef, Inconclusive, PjeTransport
from jurisync.core.errors import InputError

SEARCH_FORM = "r_processoAssuntoListSearchForm"
TAB = "assunto"


@dataclass(frozen=True)
class SubjectChoice:
    code: str
    path: str
    complementary: bool
    form: str
    container: str
    action: dict[str, str]

    @property
    def name(self) -> str:
        leaf = self.path.rsplit("|", 1)[-1].strip()
        return re.sub(rf"\s*\({self.code}\)$", "", leaf).strip()


def _choices(html: str) -> tuple[list[SubjectChoice], int, int | None]:
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find(id="r_processoAssuntoListList")
    if table is None:
        raise RuntimeError("PJe did not render the subject search results")
    rows = list(subject_rows(table))
    choices = []
    for row, code, path, complementary in rows:
        link = row.find("a", onclick=True)
        form = link.find_parent("form") if link is not None else None
        if form is None or not form.get("id"):
            continue
        try:
            container, action = jsf.ajax_event(link)
        except RuntimeError:
            continue
        choices.append(SubjectChoice(code, path, complementary, str(form["id"]), container, action))
    scope = table.find_parent("form") or soup
    count = re.search(r"(\d+)\s+resultados?\s+encontrados?", scope.get_text(" ", strip=True), re.I)
    return choices, len(rows), int(count.group(1)) if count else None


def _matches(choices: list[SubjectChoice], code: str, name: str) -> list[SubjectChoice]:
    return [choice for choice in choices if choice.code == code and name in choice.path]


def has_subject_code(table: Any, code: str) -> bool:
    for row in table.find_all("tr") if table else []:
        cells = row.find_all("td", recursive=False)
        if len(cells) > 1 and cells[1].get_text(" ", strip=True) == code:
            return True
    return False


class SubjectsStep:
    def __init__(self, transport: PjeTransport) -> None:
        self.t = transport

    def _query(self, html: str, term: str, page: int) -> str:
        t = self.t
        soup = BeautifulSoup(html, "html.parser")
        fields = jsf.form_fields(html, SEARCH_FORM)
        fields[str(jsf.field(soup, "assuntoCompleto")["name"])] = term
        fields[f"{SEARCH_FORM}:page"] = str(page)
        fields[f"{SEARCH_FORM}:searching"] = "true"
        return t.submit(t.update_url, fields, jsf.field(soup, f"{SEARCH_FORM}:search"), read=True)

    def search(self, draft: DraftRef, term: str, page: int = 1) -> dict[str, Any]:
        """List PJe assunto choices without associating one with the draft."""
        if not term.strip() or page < 1:
            raise InputError("Informe um texto de busca e uma página maior ou igual a 1.")
        html = self._query(self.t.open_tab(draft, TAB), term.strip(), page)
        choices, row_count, total = _choices(html)
        return {
            "search": term.strip(),
            "page": page,
            "total": total,
            "rows": row_count,
            "results": [
                {"code": choice.code, "name": choice.name, "path": choice.path, "complementary": choice.complementary}
                for choice in choices
                if choice.name and len(_matches(choices, choice.code, choice.name)) == 1
            ],
        }

    def _find(self, html: str, subject: Subject) -> tuple[str, SubjectChoice]:
        seen = 0
        previous = None
        offered: dict[str, str] = {}
        for page in count(1):
            html = self._query(html, subject.search, page)
            choices, row_count, total = _choices(html)
            matches = _matches(choices, subject.code, subject.name)
            if len(matches) == 1:
                return html, matches[0]
            for choice in choices:
                if choice.name and len(_matches(choices, choice.code, choice.name)) == 1:
                    offered.setdefault(choice.code, choice.name)
            seen += row_count
            signature = [(choice.code, choice.path) for choice in choices]
            if matches or not row_count or total is None or seen >= total or (signature and signature == previous):
                break
            previous = signature
        # The agent picks one of the selectable rows from the case and resumes the same draft: nothing was written.
        shown = "; ".join(f"{code} {name!r}" for code, name in list(offered.items())[:10]) or "nenhuma"
        more = (
            f" Há {len(offered) - 10} outras: veja todas, com o caminho na árvore, na consulta de opções --assunto "
            "deste rascunho, ou refine o texto da busca."
            if len(offered) > 10
            else ""
        )
        raise InputError(
            f"A busca de assuntos {subject.search!r} no PJe não tem uma linha selecionável com o código "
            f"{subject.code} e o nome informados. Linhas selecionáveis: {shown}.{more} Escolha a que corresponde ao "
            "caso, corrija codigo e nome do assunto no pedido e retome o mesmo rascunho."
        )

    def read(self, draft: DraftRef) -> tuple[list[str], bool]:
        """(codes on the draft, whether the list is complete). A read."""
        return associated_codes(self.t.open_tab(draft, TAB))

    def inspect(self, draft: DraftRef) -> tuple[list[str], bool, str | None]:
        return subject_grid(self.t.open_tab(draft, TAB))

    def ensure(self, draft: DraftRef, subjects: tuple[Subject, ...], on_item: Callable[[int, bool], None]) -> None:
        """Associate each subject the draft lacks; ``on_item(position, added)`` after each one."""
        t = self.t
        html = t.open_tab(draft, TAB)
        for position, subject in enumerate(subjects, 1):
            codes, complete = associated_codes(html)
            if subject.code in codes:
                on_item(position, False)
                continue
            if not complete:
                raise Inconclusive("PJe showed only part of the draft's subjects")
            html, choice = self._find(html, subject)
            if position == 1 and choice.complementary:
                raise InputError("processo.assuntos: o primeiro assunto não pode ser complementar.")
            html = t.ajax(t.update_url, jsf.form_fields(html, choice.form), choice.container, choice.action, read=False)
            if subject.code not in associated_codes(html)[0]:
                raise RuntimeError("PJe did not show the subject on the draft")
            on_item(position, True)
