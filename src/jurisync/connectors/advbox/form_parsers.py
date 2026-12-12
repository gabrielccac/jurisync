"""Parsing and serialization for shared ADVBOX form fields."""

from html.parser import HTMLParser


class _FormFields(HTMLParser):
    """The fields one ``<form class="...">`` would submit, in document order, the way jQuery's ``serialize`` (which
    the ADVBOX screens use) builds them: enabled named inputs (checkboxes and radios only when checked), the selected
    options of each select (a single select without one submits its first option) and textareas."""

    SKIPPED_TYPES = {"submit", "button", "reset", "file", "image"}

    def __init__(self, form_class):
        super().__init__(convert_charrefs=True)
        self.form_class = form_class
        self.depth = 0  # 0 outside the form, else the number of open <form> elements since it started
        self.found = False
        self.action = ""
        self.method = ""
        self.pairs = []
        self.selects = {}
        self._select = None
        self._option = None
        self._textarea = None

    def handle_starttag(self, tag, attrs):
        attributes = {key: value if value is not None else "" for key, value in attrs}
        if tag == "form":
            if self.depth:
                self.depth += 1
            elif not self.found and self.form_class in attributes.get("class", "").split():
                self.found, self.depth = True, 1
                self.action, self.method = attributes.get("action", ""), attributes.get("method", "GET").upper()
            return
        if not self.depth:
            return
        name = attributes.get("name")
        disabled = "disabled" in attributes
        if tag == "input" and name and not disabled:
            kind = attributes.get("type", "text").lower()
            if kind in self.SKIPPED_TYPES or (kind in ("checkbox", "radio") and "checked" not in attributes):
                return
            self.pairs.append([name, attributes.get("value", "on" if kind in ("checkbox", "radio") else "")])
        elif tag == "select" and name:
            self._select = {
                "name": name,
                "multiple": "multiple" in attributes,
                "disabled": disabled,
                "default": attributes.get("data-default", ""),
                "options": [],
            }
        elif tag == "option" and self._select is not None:
            self._option = {"value": attributes.get("value"), "selected": "selected" in attributes, "text": ""}
            self._select["options"].append(self._option)
        elif tag == "textarea" and name and not disabled:
            self._textarea = [name, ""]

    def handle_endtag(self, tag):
        if tag == "form" and self.depth:
            self.depth -= 1
        elif tag == "option":
            self._option = None
        elif tag == "select" and self._select is not None:
            select, self._select = self._select, None
            for option in select["options"]:
                option["text"] = option["text"].strip()
                if option["value"] is None:
                    option["value"] = option["text"]
            self.selects[select["name"]] = select
            if select["disabled"]:
                return
            chosen = [option for option in select["options"] if option["selected"]]
            if not chosen and not select["multiple"] and select["options"]:
                chosen = select["options"][:1]
            self.pairs += [[select["name"], option["value"]] for option in chosen]
        elif tag == "textarea" and self._textarea is not None:
            self.pairs.append(self._textarea)
            self._textarea = None

    def handle_data(self, data):
        if self._option is not None:
            self._option["text"] += data
        elif self._textarea is not None:
            self._textarea[1] += data


def parse_form(html, form_class):
    """``{"action", "method", "pairs": [[name, value], ...], "selects": {name: {...options}}}`` of the first form
    with ``form_class``; ValueError when the page has none."""
    parser = _FormFields(form_class)
    parser.feed(str(html or ""))
    parser.close()
    if not parser.found:
        raise ValueError(f"ADVBOX page has no form {form_class!r}")
    # The browser drops the newline that directly follows <textarea>.
    pairs = [[name, value[1:] if value.startswith("\n") else value] for name, value in parser.pairs]
    return {"action": parser.action, "method": parser.method, "pairs": pairs, "selects": parser.selects}


def build_form_body(pairs, overrides=None, *, drop=()):
    """The screen's save of a form (every field as the form holds it) with only ``overrides`` replaced.

    ``overrides`` maps a field to its new value, or to a list for a repeated ``name[]`` field (which replaces all of
    its values); a field the form lacks is added. ``drop`` names fields to leave out (the form's own ``_token`` always
    is: the session sends its own)."""
    overrides = overrides or {}
    body = {}
    for name, value in pairs:
        if name == "_token" or name in drop:
            continue
        if name in overrides:
            continue
        if name.endswith("[]"):
            body.setdefault(name, []).append(value)
        else:
            body[name] = value  # PHP keeps the last of repeated names
    for name, value in overrides.items():
        body[name] = [str(item) for item in value] if isinstance(value, list | tuple) else str(value)
    return body


def _values(form):
    """Field -> value of a parsed form (``parse_form``); PHP keeps the last of repeated names."""
    values = {}
    for name, value in form["pairs"]:
        values[name] = value
    return values


def _selected(form, name):
    """``(value, label)`` of the selected option of a form select; empty strings when nothing is chosen."""
    for option in (form["selects"].get(name) or {}).get("options", []):
        if option["selected"] and option["value"] not in (None, ""):
            return str(option["value"]), option["text"]
    return "", ""


def _selected_all(form, name):
    """``[{"id", "name"}]`` of every selected option of a multiple select."""
    seen, found = set(), []
    for option in (form["selects"].get(name) or {}).get("options", []):
        if option["selected"] and option["value"] and option["value"] not in seen:
            seen.add(option["value"])
            found.append({"id": str(option["value"]), "name": option["text"]})
    return found
