"""Simple fields of a JSF PJe draft, filled and read back by their kind, from where the catalog says they are.

A simple field is one control (a radio, a select, a text) in one form of a draft tab, saved by that form's own button.
Its place comes from the family's field map (``catalog.FIELDS``: ``flat``), never from code written for that field:
a new field of a known kind needs only its map entry. The value is set, the form's answer read again, and the save
button pressed; the field then counts only if a new read of the tab shows the value (``read_flat``).
"""

import re
import unicodedata
from datetime import date

from bs4 import BeautifulSoup, Tag

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.catalog import FIELD_BY_ID, Flat
from jurisync.connectors.pje.filing.transport import DraftRef, PjeTransport
from jurisync.core.errors import InputError
from jurisync.core.filing.request import label_matches


def flat_of(field_id: str) -> Flat:
    found = FIELD_BY_ID.get(field_id)
    if found is None or found.flat is None:
        raise ValueError(f"{field_id} is not a simple field of the PJe draft")
    return found.flat


def _controls(soup: BeautifulSoup | Tag, flat: Flat) -> list[Tag]:
    """The field's control(s): in its form, with the name ending in the mapped control (JSF prefixes vary)."""
    nodes = [
        node
        for node in soup.find_all(["input", "select", "textarea"])
        if (not flat.form or str(node.get("name") or "").startswith(f"{flat.form}:"))
        and str(node.get("type") or "") != "hidden"
        and (
            str(node.get("name")) == f"{flat.form}:{flat.control}" or str(node.get("name")).endswith(f":{flat.control}")
        )
    ]
    if len({str(node.get("name")) for node in nodes}) > 1:
        raise RuntimeError("PJe rendered two controls for one field")
    return nodes


def _inputs(soup: BeautifulSoup, form: str) -> set[str]:
    """Names of the form's fillable controls an answer renders (a partial answer carries them without the form)."""
    return {
        str(node.get("name"))
        for node in soup.find_all(["input", "select", "textarea"])
        if str(node.get("name") or "").startswith(f"{form}:")
        and str(node.get("type") or "").lower() not in ("hidden", "button", "submit", "image")
    }


def encoded(value: bool | str) -> str:
    """The value a JSF radio or select of PJe posts: booleans as true/false."""
    return str(value).lower() if isinstance(value, bool) else value


def _folded(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower().split())


def _label(soup: BeautifulSoup | Tag, node: Tag) -> str:
    ident = str(node.get("id") or "")
    found = next((label for label in soup.find_all("label") if label.get("for") == ident), None) if ident else None
    return found.get_text(" ", strip=True) if isinstance(found, Tag) else ""


def _choices(soup: BeautifulSoup | Tag, nodes: list[Tag]) -> list[tuple[str, str]]:
    """(value, label) of each option of a radio group or a select."""
    first = nodes[0]
    if first.name == "select":
        return [
            (str(o.get("value")), o.get_text(" ", strip=True))
            for o in first.find_all("option")
            if o.get("value") not in (None, "", jsf.NO_SELECTION) and not o.has_attr("disabled")
        ]
    return [(str(node.get("value")), _label(soup, node)) for node in nodes if not node.has_attr("disabled")]


def posted(soup: BeautifulSoup | Tag, nodes: list[Tag], value: bool | str) -> str:
    """The value to post for ``value``: itself when it is an option's value (true/false), else the option whose label
    is it (accents and case aside; a label that starts with it, when only one does). Free text is posted as given."""
    wanted = encoded(value)
    first = nodes[0]
    if first.get("type") == "checkbox" and isinstance(value, bool):
        return str(first.get("value") or "on") if value else "false"
    if first.name != "select" and str(first.get("type")) not in ("radio", "checkbox"):
        return wanted
    choices = _choices(soup, nodes)
    if any(option == wanted for option, _ in choices):
        return wanted
    if isinstance(value, bool):
        wanted = "Sim" if value else "Não"
    found = label_matches([label for _, label in choices], wanted)
    if len(found) != 1:
        raise ValueError("The value is not one of the field's options in PJe")
    return choices[found[0]][0]


def read_flat(html: str, flat: Flat) -> tuple[str, str] | None:
    """(value, label) the field shows in ``html``: the checked radio, the selected option or the text; None when the
    portal does not render it (a dependent field whose parent is off)."""
    soup = BeautifulSoup(html, "html.parser")
    nodes = _controls(soup, flat)
    if not nodes:
        return None
    first = nodes[0]
    if first.get("type") == "checkbox":
        checked = str(first.has_attr("checked")).lower()
        return checked, checked
    if first.name == "input" and str(first.get("type")) == "radio":
        checked = [node for node in nodes if node.has_attr("checked")]
        return (str(checked[0].get("value")), _label(soup, checked[0])) if len(checked) == 1 else ("", "")
    if first.name == "select":
        chosen = first.find("option", selected=True) or first.find("option")
        return (str(chosen.get("value")), chosen.get_text(" ", strip=True)) if isinstance(chosen, Tag) else ("", "")
    text = str(first.get("value") or first.get_text() or "")
    return text, text


def shows(html: str, flat: Flat, value: bool | str) -> bool:
    """Whether the field shows ``value`` (its option value, or its option label)."""
    found = read_flat(html, flat)
    if found is None:
        return False
    wanted = encoded(value)
    return found[0] == wanted or (bool(found[1]) and _folded(found[1]) == _folded(wanted))


def matches_value(kind: str, actual: str, value: bool | str) -> bool:
    wanted = encoded(value)
    if kind in ("cpf", "cnpj", "cep"):
        return re.sub(r"\D", "", actual) == re.sub(r"\D", "", wanted)
    if kind == "date" and "/" in actual:
        actual = "-".join(reversed(actual.split("/")))
    if kind in ("choice", "boolean"):
        if kind == "boolean" and isinstance(value, bool):
            return _folded(actual) in (("true", "sim", "s") if value else ("false", "nao", "n"))
        return _folded(actual) == _folded(wanted)
    return " ".join(actual.split()) == " ".join(wanted.split())


def bound_value(html: str, form: str, controls: tuple[str, ...]) -> tuple[str, str] | None:
    for control in controls:
        found = read_flat(html, Flat("", form, control, ""))
        if found is not None:
            return found
    return None


def bound_matches(html: str, form: str, controls: tuple[str, ...], kind: str, value: bool | str) -> bool:
    shown = bound_value(html, form, controls)
    return shown is not None and any(matches_value(kind, part, value) for part in shown)


def ajax_form(element: Tag) -> str:
    script = str(element.get("onchange") or element.get("onclick") or "")
    form = re.search(r"A4J\.AJAX\.Submit\('([\w:]+)'", script)
    if form is None:
        raise RuntimeError("PJe did not identify the form for this Ajax action")
    return form[1]


def bound_input(
    html: str, form: str, controls: tuple[str, ...], kind: str, value: bool | str, field_id: str
) -> tuple[str, str, Tag]:
    soup = BeautifulSoup(html, "html.parser")
    for control in controls:
        nodes = _controls(soup, Flat("", form, control, ""))
        if not nodes:
            continue
        if kind == "date" and isinstance(value, str):
            value = date.fromisoformat(value).strftime("%d/%m/%Y")
        choice = posted(soup, nodes, value)
        target = next((node for node in nodes if str(node.get("value")) == choice), nodes[0])
        if target.has_attr("disabled") or target.has_attr("readonly"):
            evidence = "disabled" if target.has_attr("disabled") else "readonly"
            raise InputError(f"{field_id}: bloqueado no formulário do PJe ({evidence})")
        return str(target["name"]), choice, target
    raise InputError(f"{field_id}: o PJe não exibiu o controle na aba e no perfil atuais")


def suggested(
    t: PjeTransport,
    html: str,
    node: Tag,
    fields: dict[str, str],
    query: str,
    field_id: str,
    *,
    by_label: bool = True,
    exact_label: bool = False,
    occurrence: int | None = None,
) -> str | None:
    """Use the RichFaces suggestion attached to this control, when it has one."""
    ident = re.escape(str(node.get("id") or ""))
    pattern = re.compile(rf"new RichFaces\.Suggestion\('([\w:]+)','{ident}','([\w:]+)'")
    for script in BeautifulSoup(html, "html.parser").find_all("script"):
        source = script.get_text()
        match = pattern.search(source)
        if match is not None:
            break
    else:
        return None
    form, suggestion_id = match.groups()
    source = source[match.end() :]
    container = re.search(r"'containerId':'([\w:]+)'", source)
    select = re.search(r"'onselect':function.*?'similarityGroupingId':'([\w:]+)'", source, re.S)
    if container is None or select is None:
        raise InputError(f"{field_id}: o PJe não expôs a ação de seleção da busca")
    posted = {form: form, "autoScroll": "", **fields}
    answer = t.ajax(
        t.update_url,
        posted,
        container[1],
        {suggestion_id: suggestion_id, "ajaxSingle": suggestion_id, "inputvalue": query},
        read=True,
    )
    soup = BeautifulSoup(answer, "html.parser")
    table = soup.find("table", id=f"{suggestion_id}:suggest")
    entries = (table if isinstance(table, Tag) else soup).find_all("tr", class_="richfaces_suggestionEntry")
    if exact_label:
        # A busca de autoridades do PJe repete o nome em duas colunas da mesma linha.
        wanted = {_folded(query)}
        indexes = [
            index
            for index, entry in enumerate(entries)
            if {
                _folded(text)
                for cell in entry.find_all("td", recursive=False)
                if (text := cell.get_text(" ", strip=True))
            }
            == wanted
        ]
    elif by_label:
        indexes = label_matches([entry.get_text(" ", strip=True) for entry in entries], query)
    else:
        indexes = list(range(len(entries)))
    if occurrence is not None:
        if not 1 <= occurrence <= len(indexes):
            raise InputError(f"{field_id}: a ocorrência indicada para o nome completo não apareceu na busca do PJe.")
        index = indexes[occurrence - 1]
    elif len(indexes) != 1:
        raise InputError(f"{field_id}: a busca do PJe precisa identificar uma única opção")
    else:
        index = indexes[0]
    fields[f"{suggestion_id}_selection"] = str(index)
    posted.update(fields)
    return t.ajax(
        t.update_url,
        posted,
        container[1],
        {select[1]: select[1], "ajaxSingle": suggestion_id},
        read=True,
    )


def set_flat(
    t: PjeTransport,
    draft: DraftRef,
    html: str,
    flat: Flat,
    value: bool | str,
    dependents: tuple[tuple[Flat, bool | str], ...] = (),
) -> tuple[bool, str]:
    """Set the field (and the fields it reveals, ``dependents``) and save its form, unless the draft already shows
    them all. Returns whether it was saved and the tab read after the save.

    The control's own event (a radio's A4J submit) runs first, as the screen does, so a field it reveals is seen: a
    revealed field the request does not fill stops here, naming it (the portal would refuse it, or save something
    unreviewed). TRF5 (live run, 12/2026) reveals a required "Motivo" when segredo de justiça is set to Sim."""
    if shows(html, flat, value) and all(shows(html, dep, dep_value) for dep, dep_value in dependents):
        return False, html
    soup = BeautifulSoup(html, "html.parser")
    nodes = _controls(soup, flat)
    if not nodes:
        raise RuntimeError("PJe did not render the field on its tab")
    try:
        choice = posted(soup, nodes, value)
    except ValueError:
        raise InputError(f"{flat.control}: o seletor do PJe não oferece essa opção para o rascunho atual.") from None
    target = next((node for node in nodes if str(node.get("value")) == choice), nodes[0])
    if target.has_attr("disabled") or target.has_attr("readonly"):
        evidence = "disabled" if target.has_attr("disabled") else "readonly"
        raise InputError(f"{flat.control}: bloqueado no formulário do PJe ({evidence})")
    form = flat.form or ajax_form(target)
    fields = jsf.form_fields(html, form)
    name = str(target["name"])
    if not name.startswith(f"{form}:"):
        raise RuntimeError("PJe returned a field outside its Ajax form")
    fields[name] = choice
    if not flat.save:
        t.submit(t.update_url, fields, target, read=False)
        after = t.open_tab(draft, flat.tab, fresh_view=True)
        if not shows(after, flat, value):
            raise RuntimeError("PJe did not retain the field")
        return True, after
    shown = _inputs(soup, flat.form)
    if target.get("onclick") or target.get("onchange"):
        answer = BeautifulSoup(t.submit(t.update_url, fields, target, read=True), "html.parser")
        revealed = _inputs(answer, flat.form) - shown
        for dep, dep_value in dependents:
            dep_nodes = _controls(answer, dep) or _controls(soup, dep)
            if not dep_nodes:
                raise RuntimeError("PJe did not render a field the request fills after this one")
            name = str(dep_nodes[0]["name"])
            fields[name] = posted(answer, dep_nodes, dep_value)
            revealed.discard(name)
        if revealed:
            labels = sorted(
                {
                    _label(answer, node) or str(node.get("name"))
                    for node in answer.find_all(["input", "select", "textarea"])
                    if str(node.get("name")) in revealed
                }
            )
            raise RuntimeError(
                f"PJe asked for another field after this one, not in the request: {', '.join(labels)[:200]}"
            )
    save = jsf.field(soup, flat.save)
    t.submit(t.update_url, fields, save, read=False)
    after = t.open_tab(draft, flat.tab)
    if not shows(after, flat, value) or not all(shows(after, dep, dep_value) for dep, dep_value in dependents):
        raise RuntimeError("PJe did not retain the field")
    return True, after


__all__ = ["encoded", "flat_of", "posted", "read_flat", "set_flat", "shows"]
