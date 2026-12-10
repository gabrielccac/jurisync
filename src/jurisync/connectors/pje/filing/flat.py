"""Simple fields of a JSF PJe draft, filled and read back by their kind, from where the catalog says they are.

A simple field is one control (a radio, a select, a text) in one form of a draft tab, saved by that form's own button.
Its place comes from the family's field map (``catalog.FIELDS``: ``flat``), never from code written for that field:
a new field of a known kind needs only its map entry. The value is set, the form's answer read again, and the save
button pressed; the field then counts only if a new read of the tab shows the value (``read_flat``).
"""

import unicodedata

from bs4 import BeautifulSoup, Tag

from jurisync.connectors.pje import jsf
from jurisync.connectors.pje.filing.catalog import FIELD_BY_ID, Flat
from jurisync.connectors.pje.filing.transport import DraftRef, PjeTransport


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
        if str(node.get("name") or "").startswith(f"{flat.form}:")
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
        return [(str(o.get("value")), o.get_text(" ", strip=True)) for o in first.find_all("option")]
    return [(str(node.get("value")), _label(soup, node)) for node in nodes]


def posted(soup: BeautifulSoup | Tag, nodes: list[Tag], value: bool | str) -> str:
    """The value to post for ``value``: itself when it is an option's value (true/false), else the option whose label
    is it (accents and case aside; a label that starts with it, when only one does). Free text is posted as given."""
    wanted = encoded(value)
    first = nodes[0]
    if first.name != "select" and str(first.get("type")) not in ("radio", "checkbox"):
        return wanted
    choices = _choices(soup, nodes)
    if any(option == wanted for option, _ in choices):
        return wanted
    exact = [option for option, label in choices if _folded(label) == _folded(wanted)]
    prefix = [option for option, label in choices if _folded(label).startswith(_folded(wanted))]
    found = exact or (prefix if len(prefix) == 1 else [])
    if len(found) != 1:
        raise ValueError("The value is not one of the field's options in PJe")
    return found[0]


def read_flat(html: str, flat: Flat) -> tuple[str, str] | None:
    """(value, label) the field shows in ``html``: the checked radio, the selected option or the text; None when the
    portal does not render it (a dependent field whose parent is off)."""
    soup = BeautifulSoup(html, "html.parser")
    nodes = _controls(soup, flat)
    if not nodes:
        return None
    first = nodes[0]
    if first.name == "input" and str(first.get("type")) == "radio":
        checked = [node for node in nodes if node.has_attr("checked")]
        return (str(checked[0].get("value")), _label(soup, checked[0])) if len(checked) == 1 else ("", "")
    if first.name == "select":
        chosen = first.find("option", selected=True)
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
    fields = jsf.form_fields(html, flat.form)
    choice = posted(soup, nodes, value)
    fields[str(nodes[0]["name"])] = choice
    target = next((node for node in nodes if str(node.get("value")) == choice), nodes[0])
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
