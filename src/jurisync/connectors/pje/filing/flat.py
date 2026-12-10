"""Simple fields of a JSF PJe draft, filled and read back by their kind, from where the catalog says they are.

A simple field is one control (a radio, a select, a text) in one form of a draft tab, saved by that form's own button.
Its place comes from the family's field map (``catalog.FIELDS``: ``flat``), never from code written for that field:
a new field of a known kind needs only its map entry. The value is set, the form's answer read again, and the save
button pressed; the field then counts only if a new read of the tab shows the value (``read_flat``).
"""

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


def read_flat(html: str, flat: Flat) -> str | None:
    """The field's current value in ``html``: the checked radio, the selected option or the text; None if absent."""
    soup = BeautifulSoup(html, "html.parser")
    nodes = _controls(soup, flat)
    if not nodes:
        return None
    first = nodes[0]
    if first.name == "input" and str(first.get("type")) == "radio":
        checked = [node for node in nodes if node.has_attr("checked")]
        return str(checked[0].get("value")) if len(checked) == 1 else ""
    if first.name == "select":
        chosen = first.find("option", selected=True)
        return str(chosen.get("value")) if isinstance(chosen, Tag) else ""
    return str(first.get("value") or first.get_text() or "")


def set_flat(t: PjeTransport, draft: DraftRef, flat: Flat, value: bool | str) -> bool:
    """Set the field to ``value`` and save its form, unless the draft already shows it. True if it was saved.

    The control's own event (a radio's A4J submit) runs first, as the screen does, so a field it reveals is seen: a
    revealed field the request does not fill stops here (the portal would refuse, or save something unreviewed)."""
    wanted = encoded(value)
    html = t.open_tab(draft, flat.tab)
    if read_flat(html, flat) == wanted:
        return False
    soup = BeautifulSoup(html, "html.parser")
    nodes = _controls(soup, flat)
    if not nodes:
        raise RuntimeError("PJe did not render the field on its tab")
    fields = jsf.form_fields(html, flat.form)
    name = str(nodes[0]["name"])
    target = next((node for node in nodes if str(node.get("value")) == wanted), nodes[0])
    fields[name] = wanted
    shown = _inputs(soup, flat.form)
    if target.get("onclick") or target.get("onchange"):
        answer = t.submit(t.update_url, fields, target, read=True)
        if _inputs(BeautifulSoup(answer, "html.parser"), flat.form) - shown:
            raise RuntimeError("PJe asked for another field after this one; it is not in the request")
    save = jsf.field(soup, flat.save)
    t.submit(t.update_url, fields, save, read=False)
    if read_flat(t.open_tab(draft, flat.tab), flat) != wanted:
        raise RuntimeError("PJe did not retain the field")
    return True


__all__ = ["encoded", "flat_of", "read_flat", "set_flat"]
