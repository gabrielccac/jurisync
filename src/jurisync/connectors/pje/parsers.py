"""Parsers shared by the TRF1 PJe 1G and 2G search flows."""

import datetime
import re
from html import unescape
from typing import NotRequired, cast
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

from jurisync.core import cnj
from jurisync.core.contracts import Party
from jurisync.core.jsf import jsf_data, response_html  # noqa: F401 - the PJe modules import them from here

SIDES = re.compile(r"\s+[Xx]\s+")
AND_OTHERS = re.compile(r"\s+e outros(?:\s*\((\d+)\))?$", re.IGNORECASE)
PARTY = re.compile(
    r"^(?P<name>.*?)(?:\s+-\s+(?:CPF|CNPJ):\s*(?P<taxId>[^()]*?))?(?:\s+\((?P<role>[^()]*)\))?$", re.DOTALL
)
POLES = {"active": "active", "passive": "passive", "other_interested": "other"}


PT_DATE = re.compile(r"(\d{1,2}) (jan|fev|mar|abr|mai|jun|jul|ago|set|out|nov|dez)\.? (\d{4})", re.IGNORECASE)
PT_MONTHS = ("jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez")


def iso_pt(value):
    """``"19 jun. 2025"`` (the PJe process page) as ``"2025-06-19"``; anything else is returned as is."""
    found = PT_DATE.fullmatch(" ".join(str(value or "").split()))
    if not found:
        return value
    day, month, year = found.groups()
    try:
        return datetime.date(int(year), PT_MONTHS.index(month.casefold()) + 1, int(day)).isoformat()
    except ValueError:
        return value


class SideParty(Party):
    andOthers: NotRequired[bool]
    otherPartyCount: NotRequired[int]


def parties_of_sides(text: str | None, *, include_other_party_count: bool = False) -> list[SideParty]:
    """Parties of a list's "AUTHOR X DEFENDANT" text, with ``andOthers`` and the optional printed count.

    The lists show no role, only the two sides, so ``role`` is None (the process has it: pje_get_process).
    """
    parties = []
    sides = SIDES.split(text or "", maxsplit=1)
    for pole, side in zip(("active", "passive"), sides, strict=False):
        others = AND_OTHERS.search(side)
        name = (side[: others.start()] if others else side).strip()
        if not name:
            continue
        party: SideParty = {"pole": pole, "role": None, "name": name}
        if others:
            party["andOthers"] = True
            if include_other_party_count and (count := others.group(1)):
                party["otherPartyCount"] = int(count)
        parties.append(party)
    return parties


def party_entries(groups):
    """``[{pole, role, name, taxId?}]`` of the process' ``{active, passive, other_interested}`` texts such as
    "NAME - CPF: 123.***.***-09 (EXEQUENTE)"; the CPF comes already masked."""
    parties = []
    for group, entries in (groups or {}).items():
        for entry in entries:
            found = PARTY.match(entry)
            assert found is not None  # the name group matches any entry, including line breaks
            party = {"pole": POLES.get(group, "other"), "role": found["role"], "name": found["name"].strip()}
            parties.append({**party, "taxId": found["taxId"].strip()} if found["taxId"] else party)
    return parties


def parse_process_number(value):
    parts = cnj.parse(value.strip())
    if not parts:
        raise ValueError("Process number must use NNNNNNN-DD.AAAA.J.TR.OOOO format")
    return parts


def clean_text(value):
    return re.sub(r"\s+", " ", BeautifulSoup(value or "", "html.parser").get_text(" ")).strip()


def _coded_value(value):
    value = clean_text(value)
    match = re.fullmatch(r"(.*?)\s*\(([^()]+)\)", value)
    return {"name": match.group(1).strip(), "code": match.group(2).strip()} if match else {"name": value, "code": None}


def _coded_values(value):
    parts, current, depth = [], [], 0
    for char in clean_text(value):
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        if char == "/" and depth == 0:
            item = clean_text("".join(current))
            if item:
                parts.append(item)
            current = []
        else:
            current.append(char)
    item = clean_text("".join(current))
    if item:
        parts.append(item)
    return [_coded_value(item) for item in parts]


def _yes_no(value):
    value = clean_text(value).upper()
    return {"SIM": True, "NÃO": False, "NAO": False}.get(value, value or None)


def parse_process_details(html):
    soup = BeautifulSoup(html, "html.parser")
    details = soup.find(id="maisDetalhes")
    if not details:
        return {}
    values = {}
    for label in details.find_all("dt"):
        key = clean_text(label.get_text(" "))
        siblings = []
        for sibling in label.next_siblings:
            if not isinstance(sibling, Tag):
                continue
            if sibling.name == "dt" and clean_text(sibling.get_text(" ")):
                break
            if sibling.name == "dd":
                if key == "Assunto" and sibling.find("li"):
                    siblings.extend(clean_text(item.get_text(" ")) for item in sibling.find_all("li"))
                    continue
                text = clean_text(sibling.get_text(" "))
                if text:
                    siblings.append(text)
        if key and siblings:
            values[key] = siblings

    mapped = {
        "Classe judicial": ("judicial_class", lambda v: _coded_value(v[0])),
        "Assunto": ("subjects", lambda v: [_coded_value(item) for item in v] if len(v) > 1 else _coded_values(v[0])),
        "Jurisdição": ("jurisdiction", lambda v: v[0]),
        "Autuação": ("filed_at", lambda v: v[0]),
        "Última distribuição": ("last_distribution", lambda v: v[0]),
        "Valor da causa": ("case_value", lambda v: v[0]),
        "Segredo de justiça?": ("confidential", lambda v: _yes_no(v[0])),
        "Juízo 100% digital?": ("digital_court", lambda v: _yes_no(v[0])),
        "Justiça gratuita?": ("legal_aid", lambda v: _yes_no(v[0])),
        "Tutela/liminar?": ("injunction", lambda v: _yes_no(v[0])),
        "Prioridade?": ("priority", lambda v: v[0]),
        "Órgão julgador": ("judicial_body", lambda v: v[0]),
        "Cargo judicial": ("judicial_role", lambda v: v[0]),
        "Competência": ("competence", lambda v: v[0]),
        "Contato órgão julgador": (
            "judicial_body_contacts",
            lambda v: {
                "phone": v[0] if v else None,
                "email": v[1] if len(v) > 1 else None,
            },
        ),
    }
    normalized = {label.casefold(): value for label, value in values.items()}
    return {
        key: transform(normalized[label.casefold()])
        for label, (key, transform) in mapped.items()
        if label.casefold() in normalized
    }


def parse_parties(html):
    soup = BeautifulSoup(html, "html.parser")
    groups = {
        "active": ("poloAtivo", "Polo ativo"),
        "passive": ("poloPassivo", "Polo passivo"),
        "other_interested": ("outrosInteressados", "Outros interessados"),
    }
    result = {}
    for key, (element_id, heading) in groups.items():
        node = soup.find(id=element_id)
        entries = []
        if node:
            for span in node.find_all("span"):
                text = clean_text(span.get_text(" "))
                if (
                    text
                    and text.casefold() != heading.casefold()
                    and "sr-only" not in (span.get("class") or [])
                    and text not in entries
                ):
                    entries.append(text)
            for item in node.find_all("li"):
                text = clean_text(item.get_text(" "))
                if text and text not in entries:
                    entries.append(text)
        result[key] = entries
    return result


def parse_search_results(html):
    soup = BeautifulSoup(unescape(html), "html.parser")
    table = soup.find(id="fPP:processosTable")
    if not table:
        return {"count": None, "items": [], "table_found": False}
    count_match = re.search(r"(\d+)\s+resultados encontrados", clean_text(table.get_text(" ")), re.I)
    items = []
    for row in table.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        # Most PJes put a leading column before the process number; the TJPI table starts with it.
        offset = next(
            (
                index
                for index in (1, 0)
                if len(cells) >= index + 8 and cnj.NUMBER.fullmatch(clean_text(cells[index].get_text(" ")))
            ),
            None,
        )
        if offset is None:
            continue
        process_number = clean_text(cells[offset].get_text(" "))
        cells = cells[offset - 1 :] if offset else [None, *cells]
        process_link = cells[1].find("a")
        process_id_match = re.search(r"idProcessoSelecionado['\"]?\s*:\s*(\d+)", str(row))
        characteristic = cells[2].find(True, title=True)
        items.append(
            {
                "process_id": process_id_match.group(1) if process_id_match else None,
                "process_number": process_number,
                "priority": clean_text(characteristic.get("title")) if characteristic else None,
                "judicial_body": clean_text(cells[3].get_text(" ")),
                "filed_at": clean_text(cells[4].get_text(" ")),
                "judicial_class": clean_text(cells[5].get_text(" ")),
                "active_party": clean_text(cells[6].get_text(" ")),
                "passive_party": clean_text(cells[7].get_text(" ")),
                "last_movement": clean_text(cells[8].get_text(" ")),
                "selection_control": process_link.get("id") if process_link else None,
            }
        )
    return {"count": int(count_match.group(1)) if count_match else len(items), "items": items, "table_found": True}


def matching_process_id(html, process_number):
    parts = parse_process_number(process_number)
    canonical = "{}-{}.{}.{}.{}.{}".format(*parts)
    results = parse_search_results(html)
    matches = [item for item in results["items"] if item["process_number"] == canonical]
    return (matches[0]["process_id"] if len(matches) == 1 else None), results


def detail_matches_process_number(html, process_number):
    parts = parse_process_number(process_number)
    canonical = "{}-{}.{}.{}.{}.{}".format(*parts)
    return canonical in set(cnj.WORD.findall(html))


def _js_search_action(html, function, label):
    """The one fPP A4J action the page's JS function declares."""
    script = re.search(rf"{function}\s*=\s*function\s*\([^)]*\)\s*\{{(.*?)\}};", html, re.S)
    actions = (
        set(re.findall(r"similarityGroupingId['\"]\s*:\s*['\"](fPP:[^'\"]+)", script.group(1))) if script else set()
    )
    if len(actions) != 1:
        raise RuntimeError(f"Could not uniquely discover the PJe {label} search action")
    return actions.pop()


def recaptcha_search_action(html):
    """Resolve the hidden A4J action invoked by PJe's visible Pesquisar button."""
    return _js_search_action(html, "executarPesquisaReCaptcha", "reCAPTCHA")


def submit_function_search_action(html):
    """The A4J action behind TJPE's Pesquisar button, which only calls the JS function ``submeterPesquisa``.

    The button's own AJAX call is never reached (its onclick returns first), so the id to post is the one the
    function declares. A page that already marks reCAPTCHA as active (``captchaAtivo = true``) is refused: the
    search then waits for a token from the user's browser.
    """
    if re.search(r"captchaAtivo\s*=\s*true", html):
        raise RuntimeError("This PJe asks for reCAPTCHA before searching; open the process in the browser")
    return _js_search_action(html, "submeterPesquisa", "submeterPesquisa")


def extract_documents(block_html, download_pattern, base_url):
    documents = []
    seen = set()
    soup = BeautifulSoup(block_html, "html.parser")
    for anchor in soup.find_all("a"):
        span = anchor.find("span")
        if span is not None and "texto-movimento" in (span.get("class") or []):
            # TJPA links the movement text ("12164 - Proferidas outras decisões") to the CNJ glossary: the number
            # is the movement code, not a document.
            continue
        label = clean_text(span.decode_contents() if span else anchor.get_text(" "))
        match = re.match(r"(\d+)\s*-\s*(.*)", label)
        if not match:
            continue
        doc_id, title = match.groups()
        if doc_id in seen:
            continue
        seen.add(doc_id)
        document = {
            "id": doc_id,
            "title": title.strip(),
            "download_url": urljoin(base_url, f"{download_pattern}{doc_id}") if download_pattern else None,
        }
        action = viewer_action(anchor)
        if action:
            document["viewer_action"] = action
        documents.append(document)
    return documents


VIEWER_ACTION = re.compile(r"divTimeLine:[A-Za-z0-9_:]+")


def viewer_action(anchor):
    """The timeline link's A4J action that shows the document in the process page's viewer, if any.

    Some PJe (TJMT) only serve a document on the download route once it is the one shown in the viewer.
    """
    action = anchor.get("id") or ""
    onclick = anchor.get("onclick") or ""
    if VIEWER_ACTION.fullmatch(action) and re.search(r"A4J\.AJAX\.Submit\(\s*'divTimeLine'", onclick):
        return action
    return None


def parse_timeline(html, download_pattern, base_url):
    soup = BeautifulSoup(html, "html.parser")
    dates = [(node, label) for node in soup.select("div.media.data") if (label := node.select_one(".data-interna"))]
    timeline = []
    for date, date_label in dates:
        movements = []
        for node in date.find_all_next("div"):
            classes = cast(list[str], node.get("class") or [])
            if node is not date and {"media", "data"}.issubset(classes):
                break
            if "media" not in classes or not any(item.startswith("tipo-") for item in classes):
                continue
            type_code = next(item.split("-", 1)[1] for item in classes if item.startswith("tipo-"))
            labels = [clean_text(label.decode_contents()) for label in node.select("span.text-upper.texto-movimento")]
            icon = node.select_one(".media-left .icon-auto")
            origin_code = next(
                (
                    item
                    for item in (cast(list[str], icon.get("class") or []) if icon else [])
                    if item not in {"icon-auto", "tip-right"}
                ),
                None,
            )
            clock = node.select_one(".col-sm-12 small")
            movements.append(
                {
                    "time": clean_text(clock.get_text(" ")) if clock else "",
                    "movement": labels[0] if labels else "",
                    "movement_texts": labels,
                    "documents": extract_documents(str(node), download_pattern, base_url),
                    "entry_type": {"M": "movement", "D": "document"}.get(type_code, type_code),
                    "type_code": type_code,
                    "origin": clean_text(icon.get("title")) if icon and icon.get("title") else None,
                    "origin_code": origin_code,
                }
            )
        timeline.append({"date": clean_text(date_label.get_text(" ")), "movements": movements})
    return timeline


def parse_document_inventory(html, timeline, download_pattern, base_url):
    visible = {
        document["id"]: document
        for day in timeline
        for movement in day.get("movements", [])
        for document in movement.get("documents", [])
    }
    # A second-instance document titled "... - ID de origem N" points to a copy of document N in the first
    # instance, which that instance's portal serves but this one does not.
    origin_ids = {
        found
        for document in visible.values()
        for found in re.findall(r"ID de origem (\d+)", document.get("title") or "")
    }
    match = re.search(r"var\s+listaIdsDocumentos\s*=\s*\[([^\]]*)\]", html)
    ids = (re.findall(r"\d+", match.group(1)) if match else []) + list(visible)
    result = []
    for doc_id in dict.fromkeys(ids):
        item = dict(visible.get(doc_id, {"id": doc_id, "title": None, "download_url": None}))
        if download_pattern:
            item["download_url"] = urljoin(base_url, f"{download_pattern}{doc_id}")
        item["visible_in_timeline"] = doc_id in visible
        if doc_id in origin_ids:
            item["first_instance_copy"] = True
        result.append(item)
    return result


def parse_pagination(html, timeline):
    return {
        "page": 1,
        "mode": "infinite_scroll" if "novaPagina=" in html else "single_page",
        "loaded_days": len(timeline),
        "loaded_movements": sum(len(day.get("movements", [])) for day in timeline),
        "loaded_documents": sum(
            len(movement.get("documents", [])) for day in timeline for movement in day.get("movements", [])
        ),
        "more_pages_possible": "novaPagina=" in html,
    }
