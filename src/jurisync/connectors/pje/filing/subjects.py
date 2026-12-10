"""Draft subjects (assuntos): search, association and the read-only check.

The subject list and its search form live in the draft's ``assunto`` tab. A page opened by Incluir's link shows that
tab first; one opened by a Não Protocolados link (``tab=form``) shows the "Dados iniciais" tab and no subject list at
all (TRF5, live run 12/2026). So the tab is always opened explicitly, as the other areas' tabs are.
"""

import re
from collections.abc import Callable
from typing import Any

from bs4 import BeautifulSoup

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.parsing import associated_codes, subject_rows
from jurisync.connectors.pje.filing.plan import Subject
from jurisync.connectors.pje.filing.transport import DraftRef, Inconclusive, PjeTransport
from jurisync.core.errors import InputError

SEARCH_FORM = "r_processoAssuntoListSearchForm"
TAB = "assunto"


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
            raise ValueError("Subject search needs text and a positive page number")
        html = self._query(self.t.open_tab(draft, TAB), term.strip(), page)
        soup = BeautifulSoup(html, "html.parser")
        table = soup.find(id="r_processoAssuntoListList")
        if table is None:
            raise RuntimeError("PJe did not render the subject search results")
        results = []
        for _, code, full_path, complementary in subject_rows(table):
            name = re.sub(rf"\s*\({code}\)$", "", full_path.split("|")[-1]).strip()
            results.append({"code": code, "name": name, "path": full_path, "complementary": complementary})
        count = re.search(r"(\d+)\s+resultados?\s+encontrados?", soup.get_text(" ", strip=True), re.I)
        return {
            "search": term.strip(),
            "page": page,
            "total": int(count.group(1)) if count else None,
            "results": results,
        }

    def read(self, draft: DraftRef) -> tuple[list[str], bool]:
        """(codes on the draft, whether the list is complete). A read."""
        return associated_codes(self.t.open_tab(draft, TAB))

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
            html = self._query(html, subject.search, 1)
            table = BeautifulSoup(html, "html.parser").find(id="r_processoAssuntoListList")
            if table is None:
                raise RuntimeError("PJe did not render the subject search results")
            matches = [
                row for row, code, path, _ in subject_rows(table) if code == subject.code and subject.name in path
            ]
            if len(matches) != 1:
                raise InputError(
                    f"A busca de assuntos no PJe não retornou uma única linha selecionável com o código "
                    f"{subject.code} e o nome informados. Confira os resultados da busca no portal."
                )
            link = matches[0].find("a", onclick=True)
            if link is None:
                raise RuntimeError("PJe did not render the subject selection action")
            container, action = jsf.ajax_event(link)  # before the form: a link without an action is a RuntimeError
            form = link.find_parent("form")
            if form is None or not form.get("id"):
                raise RuntimeError("PJe did not render the subject selection action")
            html = t.ajax(t.update_url, jsf.form_fields(html, str(form["id"])), container, action, read=False)
            if subject.code not in associated_codes(html)[0]:
                raise RuntimeError("PJe did not show the subject on the draft")
            on_item(position, True)
