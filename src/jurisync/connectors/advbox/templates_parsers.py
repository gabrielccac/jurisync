"""Pure parsing and building for ADVBOX document templates: the library list, the template form and its text, the
editor page that generates a document, and the merge-field data. No requests are made here."""

import html as htmllib
import json
import re
from datetime import datetime, timedelta
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

from jurisync.connectors.advbox.form_parsers import parse_form

BRASILIA = ZoneInfo("America/Sao_Paulo")
FIELD = re.compile(r"\[\[([^\[\]\n]{1,80})\]\]")
MONTHS = {
    name: number
    for number, name in enumerate(
        ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"], 1
    )
}
# The blank ADVBOX's editor shows for a field with no value.
BLANK = "____________"
REGIONS = ("header", "content", "footer")


def _plain_attribute(tag, name):
    found = re.search(rf'(?<![\w-]){name}="([^"]*)"', tag)
    return htmllib.unescape(found[1]) if found else None


def library_date(text, today=None):
    """``Atualizado 3 jan 2023`` as an ISO date (``Atualizado Hoje 17:13`` as that day and time, Brasília), or None."""
    text = str(text).lower()
    recent = re.search(r"(hoje|ontem)\s+(\d{1,2}):(\d{2})", text)
    if recent:
        day = (today or datetime.now(BRASILIA).date()) - timedelta(days=recent[1] == "ontem")
        return f"{day.isoformat()}T{int(recent[2]):02d}:{recent[3]}:00"
    found = re.search(r"(\d{1,2})\s+([a-zç]{3})\.?\s+(\d{4})", text)
    month = MONTHS.get(found[2]) if found else None
    return f"{found[3]}-{month:02d}-{int(found[1]):02d}" if found and month else None


def parse_library(html):
    """The templates of one ``POST /library`` answer: ``[{"templateId", "name", "updatedAt"}]`` (48 at most)."""
    rows = []
    for chunk in re.split(r'<li class="item">', str(html))[1:]:
        anchor = re.search(r'<a\b[^>]*class="item-preview[^"]*"[^>]*>', chunk)
        found = re.search(r'\bdata-id="(\d+)"', anchor[0]) if anchor else None
        if not anchor or not found:
            continue
        shown = re.search(r'<p class="datetime">([^<]*)</p>', chunk)
        rows.append(
            {
                "templateId": found[1],
                "name": (_plain_attribute(anchor[0], "title") or "").strip(),
                "updatedAt": library_date(shown[1]) if shown else None,
            }
        )
    return rows


def region_html(html, region):
    """The inner HTML of the editor box ``<div id="header|content|footer" class="editor">``, nested divs included;
    None when the page has no such box."""
    start = re.search(rf'<div id="{region}" class="editor"[^>]*>', html)
    if not start:
        return None
    depth = 1
    for tag in re.finditer(r"<(/?)div\b[^>]*>", html[start.end() :]):
        depth += -1 if tag[1] else 1
        if not depth:
            return html[start.end() : start.end() + tag.start()]
    return None


class _Text(HTMLParser):
    """HTML as readable plain text: paragraphs, lists, bold (``**x**``), titles (``#``) and merge fields (which are
    already ``[[Name]]`` text in a template)."""

    BREAKS = {"p", "div", "ul", "ol", "table", "figure", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self.lists = []
        self.skipped = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skipped += 1
        elif tag in self.BREAKS:
            self.out.append("\n\n")
            self.out.append({"h1": "# ", "h2": "## ", "h3": "**", "h4": "**", "h5": "**", "h6": "**"}.get(tag, ""))
            if tag in ("ul", "ol"):
                self.lists.append([tag, 0])
        elif tag == "li":
            marker = "- "
            if self.lists and self.lists[-1][0] == "ol":
                self.lists[-1][1] += 1
                marker = f"{self.lists[-1][1]}. "
            self.out.append(f"\n{marker}")
        elif tag in ("strong", "b"):
            self.out.append("**")
        elif tag == "br":
            self.out.append("\n")
        elif tag == "hr":
            self.out.append("\n\n---\n\n")
        elif tag == "img":
            self.out.append("[imagem]")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skipped = max(0, self.skipped - 1)
        elif tag in self.BREAKS:
            self.out.append("**" if tag in ("h3", "h4", "h5", "h6") else "")
            self.out.append("\n\n")
            if tag in ("ul", "ol") and self.lists:
                self.lists.pop()
        elif tag in ("strong", "b"):
            self.out.append("**")
        elif tag == "tr":
            self.out.append("\n")
        elif tag in ("td", "th"):
            self.out.append(" | ")

    def handle_data(self, data):
        if not self.skipped:
            self.out.append(re.sub(r"\s+", " ", data))


def html_to_text(html):
    """The readable text of an HTML fragment (see ``_Text``); blank lines separate paragraphs."""
    parser = _Text()
    parser.feed(str(html or ""))
    parser.close()
    text = "".join(parser.out)
    text = re.sub(r"\*\*\s*\*\*", "", text)
    text = re.sub(r" \| (?=\n|$)", "", text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def field_names(text):
    """The merge fields ``[[Name]]`` of a text, once each, in order of appearance."""
    return list(dict.fromkeys(name.strip() for name in FIELD.findall(str(text))))


def _inline(text):
    text = htmllib.escape(text, quote=False)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    return FIELD.sub(lambda found: f'<span class="placeholder">[[{found[1].strip()}]]</span>', text)


def _block(lines):
    if len(lines) == 1 and (title := re.fullmatch(r"(#{1,2}) (.+)", lines[0])):
        return f"<h{len(title[1])}>{_inline(title[2])}</h{len(title[1])}>"
    for tag, marker in (("ul", r"[-*] "), ("ol", r"\d{1,3}[.)] ")):
        if all(re.match(marker, line) for line in lines):
            return (
                f"<{tag}>"
                + "".join(f"<li>{_inline(re.sub(marker, '', line, count=1))}</li>" for line in lines)
                + f"</{tag}>"
            )
    return "<p>" + "<br>".join(_inline(line) for line in lines) + "</p>"


def text_to_html(text):
    """The editor HTML of a plain text: the text is escaped, blank lines separate paragraphs, ``- `` and ``1. `` start
    lists, ``# `` and ``## `` are titles, ``**x**`` is bold and ``[[Name]]`` is a merge field (stored the way ADVBOX
    does: ``<span class="placeholder">[[Name]]</span>``)."""
    blocks = re.split(r"\n\s*\n", str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip())
    return "".join(
        _block([line.strip() for line in block.split("\n") if line.strip()]) for block in blocks if block.strip()
    )


def build_document(header, content, footer):
    """The ``document`` field the editor saves: the header and footer in their wrappers around the body."""
    return (
        (f'<div class="page-header">{header}</div>' if header else "")
        + content
        + (f'<div class="page-footer">{footer}</div>' if footer else "")
    )


def _selected(form, name):
    """``(value, label)`` of the selected option of a template form select, or ``("", "")``."""
    for option in (form["selects"].get(name) or {}).get("options", []):
        if option["selected"] and option["value"]:
            return option["value"], option["text"]
    return "", ""


def parse_template_form(html):
    """The template form (``GET /documents/<id>/edit`` or ``/documents/create``) with its stored text: ``form`` (for
    ``build_form_body``), the field values, the readable selections and the raw header, body and footer HTML."""
    form = parse_form(html, "document")
    values = dict(form["pairs"])  # PHP keeps the last of repeated names
    regions = {region: region_html(html, region) for region in REGIONS}
    if regions["content"] is None:
        raise ValueError("ADVBOX template page has no text box (content)")
    return {
        "form": form,
        "values": values,
        "type": _selected(form, "documents_type_id"),
        "area": _selected(form, "areas_expertise_id"),
        "level": _selected(form, "level"),
        "group": _selected(form, "groups_id"),
        "regions": {region: html_ or "" for region, html_ in regions.items()},
    }


def parse_document_files(payload):
    """``POST /document/files`` (the ``.advbox`` documents of a customer) as ``[{"fileId", "name"}]``, ``name`` with
    the time stamp ADVBOX adds and without the extension."""
    data = json.loads(payload) if isinstance(payload, str | bytes) else payload
    if not isinstance(data, list):
        raise ValueError("ADVBOX document list was not a JSON list")
    return [
        {"fileId": str(item["id"]), "name": str(item.get("name") or "")}
        for item in data
        if isinstance(item, dict) and item.get("id") is not None
    ]


def parse_placeholder_data(html):
    """The merge data of ``POST /document/placeholders``: ``{field name: inner HTML of its value}`` (empty when the
    record has none)."""
    data = {}
    # A value may hold spans of its own: each chunk runs up to the next field, and its value to the chunk's last </span>.
    for chunk in re.split(r'(?=<span class="placeholder__data")', str(html)):
        found = re.match(r'<span class="placeholder__data" data-tag="([^"]*)">([\s\S]*)</span>\s*$', chunk)
        if found:
            data[htmllib.unescape(found[1])] = found[2]
    return data


def has_value(inner):
    """Whether a merge value shows any text (ADVBOX's editor leaves ``____________`` for one that does not)."""
    return bool(html_to_text(inner).strip())


_FIELD_SPAN = re.compile(r'<span\b([^>]*\bclass="placeholder__input"[^>]*)>([\s\S]*?)</span>')


def input_fields(html):
    """The merge fields an editor page marks in a text (``span.placeholder__input``), once each, in order."""
    return list(
        dict.fromkeys(
            htmllib.unescape(name)
            for span in _FIELD_SPAN.finditer(html)
            if (name := _plain_attribute(span[1], "placeholder"))
        )
    )


def merge_fields(html, values):
    """``html`` with each merge field's text replaced by its value, or by the blank, as the editor does: the span
    stays and only its content changes. ``values`` maps a field to the inner HTML of its data."""

    def fill(span):
        name = _plain_attribute(span[1], "placeholder") or ""
        value = values.get(name)
        return f"<span{span[1]}>{value if value is not None and has_value(value) else BLANK}</span>"

    return _FIELD_SPAN.sub(fill, html)


def _option_values(html, name):
    select = re.search(rf'<select\b[^>]*\bname="{name}"[^>]*>([\s\S]*?)</select>', html)
    return re.findall(r'<option\b[^>]*\bvalue="(\d+)"', select[1]) if select else []


def _hidden(html, name, default=""):
    found = re.search(rf'<input\b[^>]*\bname="{name}"[^>]*>', html)
    return (_plain_attribute(found[0], "value") or default) if found else default


def parse_generate_page(html):
    """The editor page that opens a template for a customer and lawsuit (``GET /document?documents[]=<id>&...``):
    the raw text boxes, the customers and lawsuits it accepted, the user it fills ``Nome do usuário`` from, the
    margins and the letterhead flag the template carries, and the name ADVBOX proposes."""
    html = str(html or "")
    regions = {region: region_html(html, region) or "" for region in REGIONS}
    user = re.search(r'<select\b[^>]*\bname="user"[^>]*>([\s\S]*?)</select>', html)
    chosen = re.search(r'<option\b[^>]*\bvalue="(\d+)"[^>]*\bselected', user[1]) if user else None
    return {
        "regions": regions,
        "customerIds": _option_values(html, "customer"),
        "lawsuitIds": _option_values(html, "lawsuit"),
        "partIds": _option_values(html, "parts"),
        "userId": chosen[1] if chosen else "",
        "margins": [_hidden(html, side, "2.00") for side in ("top", "right", "bottom", "left")],
        "letterhead": _hidden(html, "letterhead", "0") == "1",
        "proposedName": _hidden(html, "document_name"),
    }
