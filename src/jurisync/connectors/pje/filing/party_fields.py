"""Preenchimento e releitura dos controles e grades do editor de partes."""

import re
from collections.abc import Callable
from typing import cast

from bs4 import BeautifulSoup, Tag

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.catalog import (
    CASE_ADDRESS,
    FIELD_BY_ID,
    PARTY_FORM,
    PARTY_LISTS,
    PARTY_SCALARS,
    PartyForm,
)
from jurisync.connectors.pje.filing.flat import (
    ajax_form,
    bound_input,
    bound_matches,
    bound_value,
    matches_value,
    suggested,
)
from jurisync.connectors.pje.filing.parsing import data_rows, pager, refused
from jurisync.connectors.pje.filing.plan import Author
from jurisync.connectors.pje.filing.transport import Inconclusive, PjeTransport

Value = bool | str
Controls = dict[str, tuple[str, ...]]
# O PJe mantém a caixa de nome social separada do texto que ela habilita.
ENABLE = {"parte.nome_social": "informarNomeSocial"}


def _action(html: str, save: str) -> Tag:
    soup = BeautifulSoup(html, "html.parser")
    if not save.startswith("@"):
        return cast(Tag, jsf.field(soup, save))
    matches = [
        tag
        for tag in soup.select('input[type="button"][onclick]')
        if tag.get("value") == save[1:] and str(tag.get("name", "")).startswith(f"{PARTY_FORM}:")
    ]
    if len(matches) != 1:
        raise RuntimeError("O PJe não mostrou uma ação única de inclusão na aba da parte")
    return matches[0]


def open_party_tab(t: PjeTransport, editor: str, tab: str) -> str:
    if not tab:
        return editor
    link = jsf.field(BeautifulSoup(editor, "html.parser"), f":{tab}_shifted", tag="table")
    return t.submit(t.update_url, jsf.form_fields(editor, PARTY_FORM), link, read=True)


def _body(action: Tag, requested: dict[str, str]) -> dict[str, str]:
    form = ajax_form(action)
    return {form: form, "autoScroll": "", **requested}


def _set_values(
    t: PjeTransport, html: str, controls: Controls, values: dict[str, Value], *, item: bool
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Prepara os campos pedidos usando o HTML novo que cada dependência revela."""
    fields: dict[str, str] = {}
    changed = []
    current = html
    # A ordem do catálogo respeita as dependências, independentemente da ordem das chaves do pedido.
    order = sorted(values, key=lambda key: (len(FIELD_BY_ID[key].depends_on), list(FIELD_BY_ID).index(key)))
    for field_id in order:
        value = values[field_id]
        kind = FIELD_BY_ID[field_id].kind
        aliases = controls[field_id]
        source = current if bound_value(current, PARTY_FORM, aliases) is not None else html
        if not item and bound_matches(source, PARTY_FORM, aliases, kind, value):
            continue
        if (enable := ENABLE.get(field_id)) and not bound_matches(source, PARTY_FORM, (enable,), "boolean", True):
            name, raw, action = bound_input(source, PARTY_FORM, (enable,), "boolean", True, field_id)
            fields[name] = raw
            source = current = t.submit(t.update_url, _body(action, fields), action, read=True)
        name, raw, action = bound_input(source, PARTY_FORM, aliases, kind, value, field_id)
        fields[name] = raw
        changed.append(field_id)
        suggestion = suggested(t, source, action, fields, raw, field_id)
        if suggestion is not None:
            current = suggestion
            continue
        reveals = any(field_id in FIELD_BY_ID[other].depends_on for other in values)
        if reveals and "similarityGroupingId" in str(action.get("onchange") or action.get("onclick") or ""):
            current = t.submit(t.update_url, _body(action, fields), action, read=True)
    return fields, tuple(changed)


def _shows(html: str, controls: Controls, values: dict[str, Value]) -> bool:
    return all(
        bound_matches(html, PARTY_FORM, controls[field_id], FIELD_BY_ID[field_id].kind, value)
        for field_id, value in values.items()
    )


def _row_matches(t: PjeTransport, html: str, form: PartyForm, controls: Controls, values: dict[str, Value]) -> bool:
    soup = BeautifulSoup(html, "html.parser")
    grid = soup.find("table", id=re.compile(rf":{form.grid}$"))
    if not isinstance(grid, Tag):
        region = soup.find(id=re.compile(rf":{form.empty_region}$")) if form.empty_region else None
        if isinstance(region, Tag):
            grids = region.select("table.rich-table")
            if not grids:
                return False
            if len(grids) == 1:
                grid = grids[0]
        if not isinstance(grid, Tag):
            raise Inconclusive("O PJe não mostrou a grade da aba da parte")
    rows = data_rows(grid)
    paging = pager(str(grid))
    if paging.scroller is not None or (paging.total is not None and paging.total != len(rows)):
        raise Inconclusive("O PJe não mostrou a grade completa da aba da parte")
    matches = 0
    for row in rows:
        cells = row.find_all("td", recursive=False)
        if len(cells) != len(form.columns):
            raise Inconclusive("O PJe alterou as colunas da grade da parte")
        remaining = {}
        for field_id, value in values.items():
            key = field_id.rsplit(".", 1)[-1]
            if key not in form.columns:
                remaining[field_id] = value
            elif not matches_value(
                FIELD_BY_ID[field_id].kind, cells[form.columns.index(key)].get_text(" ", strip=True), value
            ):
                break
        else:
            if remaining:
                edit = row.find("a", title=re.compile(r"^Editar\b"), onclick=True)
                if not isinstance(edit, Tag):
                    raise Inconclusive("O PJe não mostrou os dados adicionais do item da grade")
                detail = t.submit(t.update_url, _body(edit, {}), edit, read=True)
                if not _shows(detail, controls, remaining):
                    raise RuntimeError("O item encontrado na grade tem dados diferentes do pedido")
            matches += 1
    if matches > 1:
        raise Inconclusive("O PJe mostrou mais de um item compatível na grade")
    return matches == 1


class PartyFields:
    def __init__(self, transport: PjeTransport, editor: Callable[[], str], person: Author) -> None:
        self.t = transport
        self.editor = editor
        self.person = person

    def _open(self, form: PartyForm) -> str:
        html = self.editor()
        if form == CASE_ADDRESS and bound_value(html, PARTY_FORM, PARTY_SCALARS["parte.endereco_desconhecido"][1]):
            return html
        return open_party_tab(self.t, html, form.tab)

    def apply(self, *, write: bool, on_change: Callable[[str], None]) -> bool:
        """Confere todos os campos pedidos, incluindo os itens já existentes no cadastro."""
        grouped: dict[PartyForm, dict[str, Value]] = {}
        for field_id, value in self.person.fields:
            form, _ = PARTY_SCALARS[field_id]
            if form.person_type and form.person_type != {"F": "PF", "J": "PJ"}.get(self.person.kind):
                raise ValueError(f"{field_id}: não se aplica a este tipo de pessoa")
            grouped.setdefault(form, {})[field_id] = value
        for form, values in grouped.items():
            controls = {key: PARTY_SCALARS[key][1] for key in values}
            html = self._open(form)
            if _shows(html, controls, values):
                continue
            if not write:
                return False
            action = _action(html, form.save)
            fields, changed = _set_values(self.t, html, controls, values, item=False)
            data = _body(action, fields) if form.global_record else {**jsf.form_fields(html, PARTY_FORM), **fields}
            after = self.t.submit(self.t.update_url, data, action, read=False)
            if refused(after) or not _shows(self._open(form), controls, values):
                raise RuntimeError("O PJe não reteve os campos pedidos da parte")
            if form.global_record:
                for field_id in changed:
                    on_change(field_id)
        for key, items in self.person.lists:
            pf, pj, bindings = PARTY_LISTS[key]
            form = pf if self.person.kind == "F" else pj
            if form is None:
                raise ValueError(f"parte.{key}: não se aplica a este tipo de pessoa")
            for item in items:
                values = {f"parte.{key}.{field}": value for field, value in item.items()}
                controls = {f"parte.{key}.{field}": bind for field, bind in bindings.items()}
                html = self._open(form)
                if _row_matches(self.t, html, form, controls, values):
                    continue
                if not write:
                    return False
                action = _action(html, form.save)
                fields, changed = _set_values(self.t, html, controls, values, item=True)
                after = self.t.submit(self.t.update_url, _body(action, fields), action, read=False)
                if refused(after) or not _row_matches(self.t, self._open(form), form, controls, values):
                    raise RuntimeError(f"O PJe não reteve o item pedido da grade parte.{key}")
                for field_id in changed:
                    on_change(field_id)
        return True
