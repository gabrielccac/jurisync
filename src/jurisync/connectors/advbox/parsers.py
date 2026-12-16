"""Parse ADVBOX HTML pages and DataTables payloads."""

import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from html import unescape
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit
from zoneinfo import ZoneInfo

from jurisync.core import credentials
from jurisync.core.responses import iso

DEFAULT_BASE_URL = "https://app.advbox.com.br"


def base_url():
    """The ADVBOX address for this account: ADVBOX_BASE_URL (the office's own setting when hosted), else the default.

    Read on every call, not at import, so a hosted office never inherits another's (or the server's) address.
    """
    return credentials.env("ADVBOX_BASE_URL").strip() or DEFAULT_BASE_URL


def _group(pattern, text, index=1, flags=0):
    match = re.search(pattern, str(text or ""), flags)
    return match.group(index) if match else None


def decode_cell(value):
    text = re.sub(r"<br\s*/?>", "\n", str(value if value is not None else ""), flags=re.I)
    text = re.sub(r"<i\b[^>]*material-icons[^>]*>[\s\S]*?</i>", " ", text, flags=re.I)  # icon names, not text
    text = re.sub(r"<[^>]*>", " ", text)
    text = unescape(text)  # once: "&amp;lt;" is the text "&lt;", not "<"
    return re.sub(r"\s+", " ", text).strip()


def _data_attribute(html, name):
    return _group(rf'data-{name}="([^"]*)"', html)


OFFICE_TIMEZONE = ZoneInfo("America/Sao_Paulo")


def _brazilian_date(value):
    match = re.search(r"(\d{2})/(\d{2})/(\d{4})", str(value or ""))
    if not match:
        return None
    try:
        return date(int(match[3]), int(match[2]), int(match[1]))
    except ValueError:
        return None


def _today():
    """Today's date where the office works: a task due today is not overdue, whatever the server's clock zone."""
    return datetime.now(OFFICE_TIMEZONE).date()


def _cell(row, index):
    return row[index] if index < len(row) and row[index] is not None else ""


def _flag(html):
    """The important/urgent state of a row: the ``<b>`` counter of its toggle (``data-value`` is the value a click
    would set, always 1). Rows of other users carry no toggle, so their state is unknown (None)."""
    count = _group(r"<b>\s*(\d+)\s*</b>", html)
    return None if count is None else count != "0"


def _viewed(state_html, toggle_html):
    """Read state from the row's hidden state classes (``late viewed``); unknown when the row has no toggle."""
    if "data-field" not in str(toggle_html or ""):
        return None
    classes = _group(r'class="styles hidden">([^<]*)<', state_html) or ""
    return "viewed" in classes.split()


def parse_activity_row(row):
    task = re.search(r'<a[^>]*href="posts/(\d+)/edit"[^>]*title="([^"]*)"[^>]*>([\s\S]*?)</a>', str(_cell(row, 4)))
    customer = re.search(r'<a[^>]*href="customers/(\d+)/edit"[^>]*>([\s\S]*?)</a>', str(_cell(row, 5)))
    responsible = [
        {"id": match[1], "name": match[2]}
        for match in re.finditer(r'<img[^>]*profiles/(\d+)\.\w+[^>]*title="([^"]+)"', str(_cell(row, 8)))
    ]

    def cell_date(html):
        label = decode_cell(html)
        absolute = _group(r'title="([^"]*\d{2}/\d{2}/\d{4}[^"]*)"', html)
        return (decode_cell(absolute) if absolute else label), label

    start, start_label = cell_date(_cell(row, 6))
    deadline, deadline_label = cell_date(_cell(row, 7))
    deadline_date = _brazilian_date(deadline)
    return {
        "postId": _data_attribute(_cell(row, 0), "post") or (task[1] if task else None),
        "activityId": _data_attribute(_cell(row, 0), "id"),
        "lawsuitId": _data_attribute(_cell(row, 0), "lawsuit"),
        "taskTemplateId": _data_attribute(_cell(row, 0), "task"),
        "task": decode_cell(task[3] if task else _cell(row, 4)),
        "detail": task[2] if task else "",
        "important": _flag(_cell(row, 1)),
        "urgent": _flag(_cell(row, 2)),
        "viewed": _viewed(_cell(row, 0), _cell(row, 3)),
        "customer": {"id": customer[1], "name": decode_cell(customer[2])} if customer else None,
        "start": start,
        "startLabel": start_label,
        "deadline": deadline,
        "deadlineLabel": deadline_label,
        "overdue": bool(deadline_date and deadline_date < _today()),
        "responsible": responsible,
    }


def _rows(payload, label):
    data = (payload or {}).get("data") or []
    if isinstance(data, str):
        data = json.loads(data)
    if not isinstance(data, list):
        raise ValueError(f"ADVBOX {label} response did not contain an array")
    return data


def _number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0


def normalize_activities(payload, page_size):
    data = _rows(payload, "activities")
    total = _number(payload.get("iTotalDisplayRecords", 0))
    return {
        "total": total,
        "totalPages": -(-total // page_size) or 1,
        "records": [parse_activity_row(row) for row in data],
    }


def parse_publication_row(row):
    """One row of the Intimações (publications) table: customer, date, court, process, responsible, status, links."""
    post = _group(r'href="posts/(\d+)/edit"', _cell(row, 0))
    responsible = re.search(r'<img[^>]*profiles/(\d+)\.\w+[^>]*title="([^"]*)"', str(_cell(row, 4)))
    links = str(_cell(row, 6))
    return {
        "postId": post,
        "customer": {"id": _group(r"customers/(\d+)/edit", links), "name": decode_cell(_cell(row, 0))},
        "lawsuitId": _group(r"lawsuits/(\d+)/edit", links),
        "date": decode_cell(_cell(row, 1)),
        "court": decode_cell(_cell(row, 2)) or None,
        "processNumber": decode_cell(_cell(row, 3)),
        "responsible": {"id": responsible[1], "name": decode_cell(responsible[2])} if responsible else None,
        "status": "concluida" if "conclu" in decode_cell(_cell(row, 5)).lower() else "pendente",
    }


def normalize_publications(payload, page_size, page=1):
    total = _number(payload.get("iTotalDisplayRecords", 0))
    return {
        "total": total,
        "page": page,
        "pageSize": page_size,
        "totalPages": -(-total // page_size) or 1,
        "hasMore": page * page_size < total,
        "records": [parse_publication_row(row) for row in _rows(payload, "publications")],
    }


TASK_FILTER_SELECTS = {
    "taskTypes": "tasks_id",
    "stages": "steps_id",
    "groups": "groups_id",
    "lawsuitTypes": "type_lawsuits_id",
}


def parse_task_filters(html):
    """Options of the Tarefas filter selects as ``{"taskTypes": [{"id", "label"}], "stages", "groups", ...}``."""
    result = {}
    for key, name in TASK_FILTER_SELECTS.items():
        select = _group(rf'<select[^>]*name="{name}(?:\[\])?"[^>]*>([\s\S]*?)</select>', html) or ""
        result[key] = [
            {"id": match[1], "label": decode_cell(match[2])}
            for match in re.finditer(r'<option[^>]*value="([^"]+)"[^>]*>([^<]*)</option>', select)
        ]
    result["situations"] = [{"id": "pendentes", "label": "Pendentes"}, {"id": "concluidas", "label": "Concluídas"}]
    result["priorities"] = [
        {"id": "normal", "label": "Normal"},
        {"id": "urgente", "label": "Urgente"},
        {"id": "importante", "label": "Importante"},
    ]
    return result


def parse_publication_courts(html):
    """Court filter options of the Intimações page: ``[{"id", "code", "label"}]`` (``code`` is the sigla)."""
    select = _group(r'<select[^>]*name="courts_id"[^>]*>([\s\S]*?)</select>', html)
    courts = []
    for match in re.finditer(r'<option[^>]*value="(\d+)"[^>]*>([^<]*)</option>', select or ""):
        label = decode_cell(match[2])
        courts.append({"id": int(match[1]), "code": label.split(" - ", 1)[0].strip().upper(), "label": label})
    return courts


def normalize_table(payload, names):
    data = _rows(payload, "table")
    records = []
    for row in data:
        record: dict[str, str | list[str]] = {name: decode_cell(_cell(row, index)) for index, name in enumerate(names)}
        links = list(
            dict.fromkeys(
                match[1] for cell in row for match in re.finditer(r"""href=["']([^"']+)["']""", str(cell or ""), re.I)
            )
        )
        if links:
            record["links"] = links
            for key, pattern in (("customerId", r"customers/(\d+)/edit"), ("lawsuitId", r"lawsuits/(\d+)/edit")):
                found = next((m[1] for link in links if (m := re.search(pattern, link))), None)
                if found:
                    record[key] = found
        records.append(record)
    # The listing reports the page's row count as iTotalRecords, the page size as iTotalPage and the number of
    # matching rows as iTotalDisplayRecords.
    total = _number(payload.get("iTotalDisplayRecords", 0))
    size = _number(payload.get("iTotalPage", 0)) or len(records) or 1
    return {"total": total, "filteredTotal": total, "totalPages": -(-total // size) or 1, "records": records}


def _table_rows(table_html, headers):
    rows = []
    for tr in re.finditer(r"<tr[^>]*>([\s\S]*?)</tr>", str(table_html)):
        cells = [decode_cell(cell[1]) for cell in re.finditer(r"<td[^>]*>([\s\S]*?)</td>", tr[1])]
        if not cells or len(cells) < len(headers) - 1:
            continue
        rows.append({name: cells[index] if index < len(cells) else "" for index, name in enumerate(headers)})
    return rows


def parse_last_movement_rows(payload):
    """The lawsuits listing as "last movement of each lawsuit": the movement is the ``title`` of the link of the
    movement column (``DD/MM/YYYY - text``); a lawsuit with no movement ("N/A") has none and is left out."""
    records = []
    for row in _rows(payload, "lawsuits"):
        tag = next(
            (found[0] for found in re.finditer(r"<a\b[^>]*>", str(_cell(row, 4))) if "tab=movements" in found[0]), ""
        )
        link = re.search(r"lawsuits/(\d+)/edit", _attribute(tag, "href"))
        movement = re.match(r"\s*(\d{2}/\d{2}/\d{4})\s*-\s*([\s\S]*)", _attribute(tag, "title"))
        if not (link and movement):
            continue
        records.append(
            {
                "lawsuitId": link[1],
                "processNumber": decode_cell(_cell(row, 2)) or None,
                "parties": decode_cell(_cell(row, 0)) or None,
                "actionType": decode_cell(_cell(row, 1)) or None,
                "date": br_to_iso(movement[1]),
                "text": decode_cell(movement[2]),
            }
        )
    return {
        "total": _number(payload.get("iTotalDisplayRecords", 0)),
        "scanned": len(_rows(payload, "lawsuits")),
        "records": records,
    }


def parse_lawsuit_report(html):
    source = str(html)
    text = decode_cell(re.sub(r"<script[\s\S]*?</script>", " ", source, flags=re.I))
    info = {}
    for match in re.finditer(r'<td[^>]*align="right"[^>]*>\s*([^<]+?)\s*</td>\s*<td[^>]*>([\s\S]*?)</td>', source):
        label = decode_cell(match[1])
        if label:
            info[label] = decode_cell(match[2])
    sections = {}
    for match in re.finditer(r"<h3[^>]*>\s*([^<]+?)\s*</h3>\s*<table[^>]*>([\s\S]*?)</table>", source):
        title = decode_cell(match[1])
        headers = [
            header
            for header in (decode_cell(th[1]) for th in re.finditer(r"<th[^>]*>([\s\S]*?)</th>", match[2]))
            if header
        ]
        parts = match[2].split("</thead>")
        body = parts[1] if len(parts) > 1 else match[2]
        if title and headers:
            sections[title] = _table_rows(body, headers)
    office = _group(r"Página de impressão\s+Imprimir\s+([^\d]{3,80}?)(?:\s*\(\d{2}\)|\s+\d{2}\s)", text)
    issued = _group(r"Relatório emitido em\s+([0-9/: ]+)", text)
    group = _group(
        r"Processo\s*Nº\s*[\d.-]+\s*-\s*([A-ZÁÉÍÓÚÂÊÔÃÕÇ/-][A-ZÁÉÍÓÚÂÊÔÃÕÇ /-]*?)(?=\s+[A-Z][a-záéíóúâêôãõç]|\s*$)",
        text,
    )
    return {
        "office": office.strip() if office else None,
        "reportIssuedAt": issued.strip() if issued else None,
        "processNumber": _group(r"Processo\s*Nº\s*([\d.-]+)", text),
        "actionGroup": group.strip() if group else None,
        "info": info,
        "sections": sections,
    }


def _linked_lawsuits(html):
    """The lawsuits each file is linked to (the delete option's ``data-links``), by file id."""
    links = {}
    for tag in re.findall(r"<a\b[^>]*\bdata-links=[^>]*>", html):
        file_id, count = _group(r'data-item="(\d+)"', tag), _group(r'data-links="(\d+)"', tag)
        if file_id and count:
            links[file_id] = int(count)
    return links


def parse_file_tree(html):
    folders, files = [], []
    links = _linked_lawsuits(str(html))
    for chunk in re.split(r"<li\b", str(html))[1:]:
        folder = re.search(r'class="item folder open-folder([^"]*)"[^>]*data-path="([^"]*)"', chunk)
        meta = decode_cell(_group(r'<p class="datetime">([\s\S]*?)</p>', chunk) or "")
        name = _group(r'<p class="name">\s*([^<]*?)\s*</p>', chunk)
        if folder:
            size = _group(r"itens?\s*•\s*([^•]+)$", meta)
            folders.append(
                {
                    "path": unescape(folder[2]),
                    "name": decode_cell(name if name is not None else folder[2]),
                    "itemCount": int(_group(r"(\d+)\s*itens?", meta) or 0),
                    "size": size.strip() if size else "",
                    # The screen hides the upload button inside system folders (e.g. the task files one).
                    "uploadable": "hide-upload" not in folder[1].split(),
                }
            )
            continue
        file = re.search(
            r'<a[^>]*href="((?:files|posts-file)/[^"]+|/?document\?url=files/[^"]+)"[^>]*class="item open-new-page"',
            chunk,
        )
        if file:
            parts = [part.strip() for part in meta.split("•")]
            href = unescape(file[1]).lstrip("/")
            file_id = _group(r'data-type="file"[^>]*data-item="(\d+)"', chunk)
            if href.startswith("document?"):
                # A document written in the editor (.advbox) opens the editor; its file is the one named in ``url``.
                href = quote((parse_qs(urlsplit(href).query).get("url") or [""])[0], safe="/")
                href = f"{href}?f={file_id}" if file_id else href
            url = urljoin(base_url() + "/", href)
            if file_id is None:
                file_id = (parse_qs(urlsplit(url).query).get("f") or [None])[0]
            files.append(
                {
                    "name": decode_cell(name or ""),
                    "fileId": file_id,
                    "sourcePostId": href.split("/")[1] if href.startswith("posts-file/") else None,
                    "url": url,
                    "downloadUrl": f"{url}{'&' if '?' in url else '?'}download=true",
                    "uploadedAt": parts[0] if parts else "",
                    "size": parts[1] if len(parts) > 1 else "",
                    **({"linkedLawsuits": links[file_id]} if file_id in links else {}),
                }
            )
    return {"folders": folders, "files": files}


def parse_uploaded_file(html):
    """The file entry ADVBOX answers an upload into a customer folder with (one ``<li>`` of the file manager, the
    same markup as a listing), or None when the answer does not name a stored file. ADVBOX stores the file under
    its own name (``<stem>_<number>.<ext>``), so the entry's name is not the uploaded one."""
    files = [file for file in parse_file_tree(html)["files"] if file.get("fileId")]
    return files[0] if len(files) == 1 else None


def decode_lines(html):
    """The text of an HTML fragment keeping its line breaks (``<br>`` and block ends), blank lines collapsed."""
    text = re.sub(r"\s+", " ", str(html or ""))  # the source's own line breaks are only white space in HTML
    text = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", text, flags=re.I)
    text = re.sub(r"</t[dh]>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]*>", "", text)
    text = unescape(text)  # once: "&amp;lt;" is the text "&lt;", not "<"
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def parse_activity_details(html):
    """The modal of a task or intimação (``GET /posts/<id>/edit``): ``title`` (the court and the organ of an
    intimação), ``description`` (its text, or the task's comment) and the labelled columns."""
    source = str(html)
    fields = {}
    for match in re.finditer(
        r'<p class="column-label">\s*([^<]+?)\s*</p>\s*<p class="column-description[^"]*">([\s\S]*?)</p>', source
    ):
        label, value = decode_cell(match[1]), decode_cell(match[2])
        if label and value:
            fields[label] = value
    description = re.search(r'<p class="description[^"]*"[^>]*>([\s\S]*?)</p>', source)
    return {
        "title": decode_cell(_group(r'<h1 class="task-title"[^>]*>([\s\S]*?)(?:<span|</h1>)', source) or ""),
        "description": decode_lines(description[1]) if description else "",
        "points": _group(r'<span class="reward">\s*(\d+)\s*pts', source),
        "lawsuitId": _group(r'href="lawsuits/(\d+)/edit', source),
        "processNumber": _group(r'data-copy="([\d.-]{20,25})"', source),
        "fields": fields,
    }


def parse_hidden_inputs(html):
    fields = {}
    for match in re.finditer(r"""<input[^>]+type=["']?hidden["']?[^>]*>""", str(html), re.I):
        tag = match[0]
        name = _group(r"""name=["']([^"']+)["']""", tag, flags=re.I)
        value = _group(r"""value=["']([^"']*)["']""", tag, flags=re.I) or ""
        if name:
            for entity, character in (("&amp;", "&"), ("&quot;", '"'), ("&#39;", "'"), ("&lt;", "<"), ("&gt;", ">")):
                value = value.replace(entity, character)
            fields[name] = value
    return fields


_CODE_INPUT_TYPES = ("text", "number", "tel", "password")


def parse_verification_form(html, page_url):
    """The device-verification form: where it posts, its hidden fields and the input that takes the code.

    The page is read generically (its exact markup is not known): the form with a visible text-like input; among
    several, the one named like code/codigo/token/otp. A checked checkbox (e.g. "trust this device") is sent as a
    browser would.
    """
    seen, choices = [], []
    for form in re.finditer(r"<form\b([^>]*)>([\s\S]*?)</form>", str(html), re.I):
        attributes, inner = form[1], form[2]
        fields, inputs = parse_hidden_inputs(inner), []
        for tag in re.finditer(r"<input\b[^>]*>", inner, re.I):
            tag = tag[0]
            name = _group(r"""name=["']([^"']+)["']""", tag, flags=re.I)
            kind = (_group(r"""type=["']?([\w-]+)""", tag, flags=re.I) or "text").lower()
            if not name:
                continue
            seen.append(name)
            if kind in _CODE_INPUT_TYPES:
                inputs.append(name)
            elif kind == "checkbox" and re.search(r"\schecked\b", tag, re.I):
                fields[name] = unescape(_group(r"""value=["']([^"']*)["']""", tag, flags=re.I) or "on")
        for name in inputs:
            preferred = bool(re.search(r"code|codigo|token|otp", name, re.I))
            choices.append((not preferred, len(choices), name, attributes, fields))
    if not choices:
        names = ", ".join(dict.fromkeys(seen)) or "none"
        raise RuntimeError(f"ADVBOX device verification page has no code field (fields seen: {names})")
    _, _, name, attributes, fields = min(choices)
    action = unescape(_group(r"""action=["']([^"']*)["']""", attributes, flags=re.I) or "")
    method = (_group(r"""method=["']?(\w+)""", attributes, flags=re.I) or "GET").upper()
    return {
        "action": urljoin(page_url, action) if action else page_url,
        "method": method,
        "fields": fields,
        "codeField": name,
    }


def parse_verification_recipient(html):
    """The e-mail the verification page says the code went to, exactly as shown (ADVBOX may mask it), or None."""
    text = re.sub(r"<(script|style)\b[\s\S]*?</\1>", " ", str(html or ""), flags=re.I)
    text = unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", text)))
    return _group(r"(?:envi|c[oó]digo|e-?mail)[^@]{0,160}?([\w.+*•-]+@[\w*•-]+(?:\.[\w*•-]+)+)", text, flags=re.I)


def parse_csrf_token(html):
    return _group(r"""name=["']csrf-token["'][^>]*content=["']([^"']+)["']""", html, flags=re.I) or _group(
        r"""content=["']([^"']+)["'][^>]*name=["']csrf-token["']""", html, flags=re.I
    )


def parse_members(html):
    users = [
        {"id": int(match[1]), "name": match[2].strip()}
        for match in re.finditer(
            r'<option value="(\d+)">([^<]*)</option>', _group(r'name="user"[^>]*>([\s\S]*?)</select>', html) or ""
        )
    ]
    usernames = {}
    mentions = _group(r'data-users="([^"]*)"', html) or _group(r"data-users='([^']*)'", html)
    if mentions:
        try:
            decoded = mentions.replace("&quot;", '"').replace("&#039;", "'").replace("&amp;", "&")
            for entry in json.loads(decoded):
                if isinstance(entry, dict) and isinstance(entry.get("id"), int) and not isinstance(entry["id"], bool):
                    usernames[entry["id"]] = entry.get("username") or ""
        except (ValueError, TypeError):
            pass  # The mentions block is best-effort.
    for user in users:
        user["username"] = usernames.get(user["id"], "")
    groups = []
    squad = _group(r'(name="squad"[\s\S]*?</select>)', html) or ""
    for match in re.finditer(r'<option value="(\d+)" data-members="([^"]*)">([^<]*)</option>', squad):
        groups.append(
            {
                "id": int(match[1]),
                "name": match[3].strip(),
                "memberIds": [int(item) for item in match[2].split(",") if item],
            }
        )
    return {"users": users, "groups": groups}


def parse_workflows(html):
    select = _group(r'name="workflow"[^>]*>([\s\S]*?)</select>', html) or ""
    return [
        {"id": int(match[1]), "name": re.sub(r"&#0?39;", "'", match[2]).strip()}
        for match in re.finditer(r'<option value="(\d+)">([^<]*)</option>', select)
    ]


def parse_workflow_steps(html):
    flat = re.sub(r"\s+", " ", str(html))
    steps = []
    for match in re.finditer(r'data-task="(\d+)" data-user="(\d*)"[^>]*>(.*?)</a>', flat):
        title = re.sub(r"<[^>]+>", "", match[3]).strip()
        title = re.sub(r"^(?:check\s+)?(?:check_box_outline_blank\s+)?\d+\.\s*", "", title).strip()[:120]
        steps.append({"taskId": int(match[1]), "defaultUserId": int(match[2]) if match[2] else None, "title": title})
    return {
        "title": (_group(r'<h1 class="title">([^<]*)', flat) or "").strip(),
        "sequence": int(_group(r"Tarefa <span[^>]*>(\d+)</span> de (\d+)", flat) or 0),
        "total": int(_group(r"Tarefa <span[^>]*>\d+</span> de (\d+)", flat) or 0),
        "steps": steps,
    }


def parse_create_response(response):
    payload = json.loads(response) if isinstance(response, str) else response
    post_id = ((payload or {}).get("kanban") or {}).get("add")
    if not post_id and isinstance(payload, dict) and payload.get("create") is True:
        # ADVBOX saved the task, but gives its ID only for the board of the account: the caller finds it by reading.
        return {"postId": "", "created": True, "raw": payload}
    if not post_id:
        fields = ", ".join(sorted(map(str, payload))) if isinstance(payload, dict) else type(payload).__name__
        flag = f"; create={payload['create']}" if isinstance(payload, dict) and "create" in payload else ""
        raise ValueError(f"ADVBOX task creation returned no post ID (answer fields: {fields or 'none'}{flag})")
    return {"postId": str(post_id), "created": payload.get("create") is True, "raw": payload}


def build_create_body(
    *,
    lawsuitId=None,
    tasksId=None,
    guests=(),
    workflowId="",
    workflowSequence="1",
    workflowLimit="",
    date="",
    hour="",
    deadline="",
    comments="",
    local="",
    important=False,
    urgent=False,
    displaySchedule=False,
    endDate="",
    endHour="",
):
    """The browser's task creation POST. ``endDate``/``endHour`` fill the "Informar término" block, ``important`` and
    ``urgent`` are the screen's checkboxes (kept per user by ADVBOX) and ``displaySchedule`` is "Mostrar na agenda"."""
    if not lawsuitId:
        raise ValueError("lawsuitId is required")
    if not tasksId:
        raise ValueError("tasksId is required")
    if not guests:
        raise ValueError("at least one guest (responsible) is required")
    if endHour and not endDate:
        raise ValueError("endHour needs endDate")
    days = {
        label: strict_date(found, label)
        for label, found in (("date", date), ("deadline", deadline), ("endDate", endDate))
    }
    for label, found in (("hour", hour), ("endHour", endHour)):
        if found and not HOUR_PATTERN.fullmatch(found):
            raise ValueError(f"{label} must be HH:MM")
    if days["endDate"] and days["date"] and days["endDate"] < days["date"]:
        raise ValueError("endDate is before date")
    body = {
        "lawsuits_id": str(lawsuitId),
        "user": "",
        "squad": "",
        "guests[]": [str(guest) for guest in guests],
        "has_partner": "0",
        "tasks_id": str(tasksId),
        "workflow_id": str(workflowId or 0),
        "workflow_sequence": str(workflowSequence),
        "workflow_limit": str(workflowLimit or 0),
        "workflow": "",
        "steps_id": "",
        "date": date,
        "hour": hour,
        "date_deadline": deadline,
        "date_end": endDate,
        "hour_end": endHour,
        "local": local,
        "comments": comments,
        "recurrence": "",
        "repeat_on_week": "all",
        "date_completed": "",
        "create": "1",
        "ai_suggestion": "",
        "create_token": "",
        "editing": "",
        "v2": "1",
    }
    for flag, on in (
        ("toggle_end", bool(endDate)),
        ("important", important),
        ("urgent", urgent),
        ("display_schedule", displaySchedule),
    ):
        if on:
            body[flag] = "1"
    return body


def strict_date(value, label="date"):
    """``DD/MM/YYYY`` as a date; None for an empty value, ValueError for anything else."""
    if not value:
        return None
    try:
        return datetime.strptime(value, "%d/%m/%Y").date()
    except ValueError:
        raise ValueError(f"{label} must be a valid DD/MM/YYYY date") from None


def compact_lawsuit_report(report, *, task_search="", max_tasks=0, max_notices=0, max_text=0):
    """Return a bounded view of a lawsuit report: filter task history by text, cap lists, shorten long texts.

    With every option at its default the report is returned unchanged. Totals before bounding are kept in
    ``compact`` so a caller can tell that the list was cut.
    """
    if not (task_search or max_tasks or max_notices or max_text):
        return report
    sections = dict(report.get("sections") or {})
    summary = {}

    def shorten(record, field):
        if max_text and len(record.get(field, "")) > max_text:
            return {**record, field: record[field][:max_text] + "…"}
        return record

    tasks = sections.get("Histórico de tarefas")
    if tasks is not None:
        needle = task_search.casefold().strip()
        if needle:
            tasks = [t for t in tasks if needle in f"{t.get('Descrição', '')} {t.get('Responsável', '')}".casefold()]
        summary["tasksMatched"] = len(tasks)
        if max_tasks:
            tasks = tasks[:max_tasks]
        sections["Histórico de tarefas"] = [shorten(t, "Descrição") for t in tasks]
        summary["tasksReturned"] = len(sections["Histórico de tarefas"])
    notices = sections.get("Intimações")
    if notices is not None:
        summary["noticesTotal"] = len(notices)
        if max_notices:
            notices = notices[:max_notices]
        sections["Intimações"] = [shorten(n, "Intimação") for n in notices]
        summary["noticesReturned"] = len(sections["Intimações"])
    return {**report, "sections": sections, "compact": summary}


TASK_FORM_FLAGS = (
    "important",
    "urgent",
    "display_date",
    "display_schedule",
    "private",
    "toggle_end",
    "all_day",
    "is_recurring",
)
DATE_PATTERN = re.compile(r"\d{2}/\d{2}/\d{4}")
HOUR_PATTERN = re.compile(r"\d{2}:\d{2}")


def _tag(html, element, name):
    found = re.search(rf"""<{element}\b[^>]*\bname=["']{re.escape(name)}["'][^>]*>""", html, re.I)
    return found[0] if found else ""


def _attribute(tag, name):
    found = re.search(rf"""\b{re.escape(name)}=["']([^"']*)["']""", tag, re.I)
    return unescape(found[1]) if found else ""


def _selected_value(html, name):
    block = re.search(rf"""<select\b[^>]*\bname=["']{re.escape(name)}["'][^>]*>([\s\S]*?)</select>""", html, re.I)
    if not block:
        return ""
    chosen = re.search(r"""<option\b[^>]*value=["']([^"']*)["'][^>]*selected""", block[1], re.I)
    return unescape(chosen[1]) if chosen else ""


def parse_task_form(html):
    """Read the pre-filled task form (``GET /posts/create?id=<id>&edit=true``) into plain values."""
    source = str(html)
    editing = _attribute(_tag(source, "input", "editing"), "value")
    token = _attribute(_tag(source, "input", "create_token"), "value")
    lawsuit = re.search(
        r"""<select\b[^>]*name=["']lawsuits_id["'][^>]*>\s*<option value="(\d+)"[^>]*selected""", source
    )
    user = _tag(source, "select", "user")
    guests = [int(item) for item in re.findall(r"\d+", _attribute(user, "data-guests"))]
    task = _attribute(_tag(source, "select", "tasks_id"), "data-task")
    if not (editing and token and lawsuit and guests and task):
        raise ValueError("ADVBOX edit form was not recognised (missing task, lawsuit, guests or token)")
    comments = re.search(r"""<textarea\b[^>]*name=["']comments["'][^>]*>([\s\S]*?)</textarea>""", source, re.I)

    def value(name):
        return _attribute(_tag(source, "input", name), "value")

    def checked(name):
        return any(
            re.search(r"\bchecked\b", tag, re.I)
            for tag in re.findall(rf"""<input\b[^>]*\bname=["']{re.escape(name)}["'][^>]*>""", source, re.I)
        )

    files = [
        {"name": unescape(item[0]), "code": item[1]}
        for item in re.findall(r'class="delete-file[^"]*"[^>]*data-file="([^"]*)"[^>]*data-item="(\d+)"', source)
    ]
    return {
        "editing": editing,
        "createToken": token,
        "lawsuitId": lawsuit[1],
        "tasksId": task,
        "guests": guests,
        "hasPartner": value("has_partner") or "0",
        "workflowId": value("workflow_id") or "0",
        "workflowSequence": value("workflow_sequence") or "1",
        "workflowLimit": value("workflow_limit") or "0",
        "date": value("date"),
        "hour": value("hour"),
        "deadline": value("date_deadline"),
        "dateEnd": value("date_end"),
        "hourEnd": value("hour_end"),
        "local": value("local"),
        "comments": unescape(comments[1]) if comments else "",
        "recurrence": _selected_value(source, "recurrence"),
        "repeatOnWeek": _selected_value(source, "repeat_on_week") or "all",
        "flags": {name: checked(name) for name in TASK_FORM_FLAGS},
        "files": files,
    }


def build_edit_body(
    form,
    *,
    comments=None,
    append_comments=None,
    date=None,
    hour=None,
    deadline=None,
    guests=None,
    file_codes=(),
    account_id=None,
    flags=None,
):
    """Rebuild the browser's edit POST from the current form values plus the requested changes.

    ``None`` leaves a field as it is; an empty string clears ``hour`` or ``deadline``. ``flags`` is the task's
    current ``important``/``urgent`` of the logged-in user: ADVBOX keeps them per user and the edit form does not show
    them checked, so a body without them would clear both.
    """
    text = form["comments"] if comments is None else comments
    if append_comments:
        text = f"{text.rstrip()}\n\n{append_comments}" if text.strip() else append_comments
    members = list(form["guests"] if guests is None else guests)
    if guests is not None and account_id and account_id not in members:
        members.append(account_id)  # the integration account must stay a guest or the task leaves its listings
    if not members:
        raise ValueError("at least one guest (responsible) is required")
    new_date = form["date"] if date is None else date
    new_hour = form["hour"] if hour is None else hour
    new_deadline = form["deadline"] if deadline is None else deadline
    for label, found, pattern in (
        ("date", new_date, DATE_PATTERN),
        ("deadline", new_deadline, DATE_PATTERN),
        ("hour", new_hour, HOUR_PATTERN),
    ):
        if found and not pattern.fullmatch(found):
            raise ValueError(f"{label} must be DD/MM/YYYY" if pattern is DATE_PATTERN else "hour must be HH:MM")
    if not new_date:
        raise ValueError("date is required")
    body = {
        "lawsuits_id": form["lawsuitId"],
        "user": "",
        "squad": "",
        "guests[]": [str(member) for member in members],
        "has_partner": form["hasPartner"],
        "tasks_id": form["tasksId"],
        "workflow_id": form["workflowId"],
        "workflow_sequence": form["workflowSequence"],
        "workflow_limit": form["workflowLimit"],
        "workflow": "",
        "date": new_date,
        "hour": new_hour,
        "date_deadline": new_deadline,
        "date_end": form["dateEnd"],
        "hour_end": form["hourEnd"],
        "local": form["local"],
        "comments": text,
        "recurrence": form["recurrence"],
        "repeat_on_week": form["repeatOnWeek"],
        "create": "1",
        "ai_suggestion": "",
        "create_token": form["createToken"],
        "editing": form["editing"],
        "v2": "1",
    }
    for flag, on in {**form["flags"], **(flags or {})}.items():
        if on:
            body[flag] = "1"
    if file_codes:
        body["file[]"] = [str(code) for code in file_codes]
    return body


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


def _options(select):
    return [{"id": option["value"], "label": option["text"]} for option in (select or {}).get("options", [])]


def parse_lawsuit_form(html):
    """The lawsuit edit form (``GET /lawsuits/<id>/edit``, class ``lawsuit-data``): the fields the screen's
    "Atualizar dados do processo" sends, the current stage (``steps_id``, the screen's "Fase": Judicial,
    Recursal...) and sub-stage (``stages_id``, the screen's "Etapa" inside it), and the stage options."""
    form = parse_form(html, "lawsuit-data")
    values = {}
    for name, value in form["pairs"]:
        values[name] = value  # PHP keeps the last of repeated names
    found = re.search(r"/lawsuits/(\d+)$", form["action"])
    if not found or form["method"] != "POST" or values.get("_method") != "PUT":
        raise ValueError("ADVBOX lawsuit form was not recognised (action, method or _method changed)")
    if "steps_id" not in form["selects"] or "stages_id" not in form["selects"]:
        raise ValueError("ADVBOX lawsuit form has no stage (steps_id) or sub-stage (stages_id) field")
    steps = [option for option in _options(form["selects"]["steps_id"]) if option["id"]]
    sub_stages = [option for option in _options(form["selects"]["stages_id"]) if option["id"]]
    return {
        "lawsuitId": found[1],
        "action": form["action"],
        "pairs": form["pairs"],
        "stageId": values.get("steps_id") or "",
        "subStageId": values.get("stages_id") or "",
        "stages": steps,
        "subStages": sub_stages,
    }


def parse_sub_stages(payload):
    """``POST /stages/<stageId>`` (the list the screen loads when the stage changes) as ``[{"id", "label",
    "workflowId"}]``; inactive entries are left out. ``workflowId`` is the workflow ADVBOX offers to start when a
    lawsuit enters that sub-stage."""
    data = json.loads(payload) if isinstance(payload, str | bytes) else payload
    if not isinstance(data, list):
        raise ValueError("ADVBOX sub-stage list was not a JSON list")
    return [
        {
            "id": str(entry["id"]),
            "label": str(entry.get("stage") or "").strip(),
            "workflowId": entry.get("workflows_id"),
        }
        for entry in data
        if isinstance(entry, dict) and entry.get("id") is not None and entry.get("is_active", 1) in (1, "1", True)
    ]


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


def build_lawsuit_stage_body(form, stage_id, sub_stage_id):
    """The screen's lawsuit save with only ``steps_id`` and ``stages_id`` replaced."""
    names = {name for name, _ in form["pairs"]}
    if "steps_id" not in names or "stages_id" not in names:
        raise ValueError("ADVBOX lawsuit form has no stage (steps_id) or sub-stage (stages_id) field")
    return build_form_body(form["pairs"], {"steps_id": str(stage_id), "stages_id": str(sub_stage_id or "")})


# -- shared form helpers ------------------------------------------------------------------------------------------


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


def br_to_iso(value):
    """``DD/MM/YYYY`` (the app's date) as ISO; None when empty."""
    return iso(value) if str(value or "").strip() else None


def iso_to_br(value, label="date"):
    """An ISO ``YYYY-MM-DD`` argument as the app's ``DD/MM/YYYY``; an empty value stays empty."""
    if not value:
        return ""
    try:
        return date.fromisoformat(value).strftime("%d/%m/%Y")
    except ValueError:
        raise ValueError(f"{label} must be a valid YYYY-MM-DD date") from None


def money_value(text):
    """A money field of the app (``1.234,56``) as a number; None when empty or unreadable."""
    cleaned = str(text or "").strip().replace(".", "").replace(",", ".")
    try:
        return float(Decimal(cleaned)) if cleaned else None
    except InvalidOperation:
        return None


def money_text(value, label="amount"):
    """A positive amount (``250.5``, ``250,50``) as the app's text (``250,50``, thousands dot kept: ``1.250,50``)."""
    text = str(value if value is not None else "").strip()
    if not re.fullmatch(r"\d{1,12}(?:[.,]\d{1,2})?", text):
        raise ValueError(f"{label} must be a plain number with at most two decimals, e.g. 250.50")
    amount = Decimal(text.replace(",", "."))
    whole, cents = f"{amount:.2f}".split(".")
    return f"{int(whole):,}".replace(",", ".") + "," + cents


# -- customers ----------------------------------------------------------------------------------------------------

# The tool's field name -> the customer form's field.
CUSTOMER_FIELDS = {
    "name": "name",
    "identification": "identification",
    "personType": "type",
    "originId": "customers_origins_id",
    "country": "country",
    "document": "document",
    "birthdate": "birthdate",
    "maritalStatusId": "maritalstatus_id",
    "occupation": "occupation",
    "gender": "gender",
    "nationality": "nationality",
    "cellphone": "cellphone",
    "phone": "phone",
    "email": "email",
    "postalCode": "postalcode",
    "state": "state",
    "city": "city",
    "street": "street",
    "region": "region",
    "pis": "number_pis",
    "ctps": "number_ctps",
    "cid": "number_cid",
    "mother": "mother",
    "notes": "notes",
}
CUSTOMER_LIMITS = {
    "name": 120,
    "document": 40,
    "occupation": 100,
    "nationality": 100,
    "email": 80,
    "state": 60,
    "city": 60,
    "street": 255,
    "region": 60,
    "pis": 14,
    "ctps": 40,
    "cid": 20,
    "mother": 120,
    "country": 60,
}
PERSON_TYPES = {"1": "fisica", "2": "juridica"}


def parse_customer_form(html):
    """The customer form (``GET /customers/<id>/edit`` or ``/customers/create``, class ``customer-data``): the
    fields the screen would save and the customer as plain values."""
    form = parse_form(html, "customer-data")
    values = _values(form)
    found = re.search(r"/customers/(\d+)$", form["action"])
    origin_id, origin = _selected(form, "customers_origins_id")
    marital_id, marital = _selected(form, "maritalstatus_id")
    registered = re.search(r"Cadastrado em\s+(\d{2}/\d{2}/\d{4})(?:\s+(\d{2}:\d{2}))?", str(html))
    country = values.get("country") or (form["selects"].get("country") or {}).get("default") or ""
    registered_at = None
    if registered:
        registered_at = br_to_iso(f"{registered[1]} {registered[2]}" if registered[2] else registered[1])

    def text(name):
        return values.get(name) or None

    representative = {
        "name": text("rep_name"),
        "identification": text("rep_identification"),
        "document": text("rep_document"),
        "birthdate": br_to_iso(values.get("rep_birthdate")),
    }
    return {
        "customerId": found[1] if found else None,
        "pairs": form["pairs"],
        "country": country,
        "origins": [
            {"id": str(option["value"]), "name": option["text"]}
            for option in (form["selects"].get("customers_origins_id") or {}).get("options", [])
            if option["value"]
        ],
        "customer": {
            "name": text("name"),
            "identification": text("identification"),
            "personType": PERSON_TYPES.get(values.get("type", "")),
            "originId": origin_id or None,
            "origin": origin or None,
            "country": country or None,
            "document": text("document"),
            "birthdate": br_to_iso(values.get("birthdate")),
            "maritalStatusId": marital_id or None,
            "maritalStatus": marital or None,
            "occupation": text("occupation"),
            "gender": text("gender"),
            "nationality": text("nationality"),
            "cellphone": text("cellphone"),
            "phone": text("phone"),
            "email": text("email"),
            "postalCode": text("postalcode"),
            "state": text("state"),
            "city": text("city"),
            "street": text("street"),
            "region": text("region"),
            "pis": text("number_pis"),
            "ctps": text("number_ctps"),
            "cid": text("number_cid"),
            "mother": text("mother"),
            "notes": text("notes"),
            "representative": representative if representative["name"] else None,
            "registeredAt": registered_at,
        },
    }


def _phone(value):
    digits = re.sub(r"\D", "", value)
    if len(digits) == 11:
        return f"({digits[:2]}) {digits[2:7]}-{digits[7:]}"
    if len(digits) == 10:
        return f"({digits[:2]}) {digits[2:6]}-{digits[6:]}"
    return value


def _tax_id(value):
    digits = re.sub(r"\D", "", value)
    if len(digits) == 11:
        return f"{digits[:3]}.{digits[3:6]}.{digits[6:9]}-{digits[9:]}"
    if len(digits) == 14:
        return f"{digits[:2]}.{digits[2:5]}.{digits[5:8]}/{digits[8:12]}-{digits[12:]}"
    raise ValueError("identification must be a CPF (11 digits) or a CNPJ (14 digits)")


def customer_overrides(changes):
    """The tool's customer fields (``CUSTOMER_FIELDS``; ``None`` = leave) as the form's, validated and formatted the
    way the screen's masks do."""
    unknown = sorted(set(changes) - set(CUSTOMER_FIELDS))
    if unknown:
        raise ValueError(f"unknown customer field(s): {', '.join(unknown)}")
    overrides = {}
    for key, value in changes.items():
        if value is None:
            continue
        value = str(value).strip()
        if len(value) > CUSTOMER_LIMITS.get(key, 10_000):
            raise ValueError(f"{key} has at most {CUSTOMER_LIMITS[key]} characters")
        if key == "personType":
            if value not in ("fisica", "juridica"):
                raise ValueError("personType must be fisica or juridica")
            value = "1" if value == "fisica" else "2"
        elif key == "gender" and value not in ("", "F", "M"):
            raise ValueError("gender must be F or M")
        elif key in ("originId", "maritalStatusId") and not re.fullmatch(r"\d*", value):
            raise ValueError(f"{key} must be a numeric id")
        elif key == "birthdate":
            value = iso_to_br(value, "birthdate")
        elif key == "identification" and value:
            value = _tax_id(value)
        elif key in ("cellphone", "phone") and value:
            value = _phone(value)
        elif key == "postalCode" and value:
            digits = re.sub(r"\D", "", value)
            if len(digits) != 8:
                raise ValueError("postalCode must have 8 digits")
            value = f"{digits[:5]}-{digits[5:]}"
        elif key == "name" and not value:
            raise ValueError("name cannot be empty")
        overrides[CUSTOMER_FIELDS[key]] = value
    return overrides


def unapplied_fields(overrides, pairs):
    """The form fields of ``overrides`` that a form read back (``pairs``) does not hold, compared ignoring case (ADVBOX
    stores customer text in capitals); fields the form does not echo (the script-filled country) are not judged."""
    values = {}
    for name, value in pairs:
        values[name] = value

    def same(found, wanted):
        found, wanted = str(found).strip(), str(wanted).strip()
        digits = re.sub(r"\D", "", wanted)
        return found.casefold() == wanted.casefold() or (
            bool(digits) and not re.search(r"[A-Za-z]", found + wanted) and re.sub(r"\D", "", found) == digits
        )

    return sorted(name for name, value in overrides.items() if name in values and not same(values[name], value))


def build_customer_body(form, changes):
    """The customer save: every field of the parsed form as the screen holds it (the UI-only ``*-fake`` selects left
    out) with ``changes`` applied. ADVBOX's country select is filled by script, so the country goes along explicitly."""
    overrides = customer_overrides(changes)
    if "country" not in overrides and not any(name == "country" for name, _ in form["pairs"]):
        overrides["country"] = form["country"] or "BRASIL"
    drop = {name for name, _ in form["pairs"] if name.endswith("-fake")}
    return build_form_body(form["pairs"], overrides, drop=drop)


MONTHS = {
    name: number
    for number, name in enumerate(
        ("jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"), 1
    )
}


def short_date(text):
    """The app's short date (``9 dez 2026``) as ISO; None when it is not one."""
    found = re.match(r"(\d{1,2}) (\w{3})\.? (\d{4})", str(text or "").strip().lower())
    if not found or found[2] not in MONTHS:
        return None
    try:
        return date(int(found[3]), MONTHS[found[2]], int(found[1])).isoformat()
    except ValueError:
        return None


def parse_customer_lawsuits(html):
    """The lawsuits of a customer (``GET /search/lawsuits/<customerId>``, rows of the app's own table)."""
    lawsuits = []
    for row in re.finditer(r'<tr class="search-lawsuits">([\s\S]*?)</tr>', str(html)):
        link = re.search(r'href="lawsuits/(\d+)/edit', row[1])
        if not link:
            continue
        cells = [decode_cell(cell[1]) for cell in re.finditer(r"<td[^>]*>([\s\S]*?)</td>", row[1])]
        cells += [""] * (5 - len(cells))
        lawsuits.append(
            {
                "lawsuitId": link[1],
                "actionType": cells[1] or None,
                "parties": cells[2] or None,
                "processNumber": cells[3] or None,
                "date": short_date(cells[4]),
            }
        )
    return lawsuits


# -- lawsuits -----------------------------------------------------------------------------------------------------

# The tool's field name -> the lawsuit form's field (``stageId``/``subStageId`` are changed by their own tool).
LAWSUIT_FIELDS = {
    "responsibleId": "users_id",
    "notes": "notes",
    "groupId": "groups_id",
    "actionTypeId": "type_lawsuits_id",
    "processNumber": "process_number",
    "protocolNumber": "protocol_number",
    "originatingProcess": "originating_process",
    "folder": "folder",
    "date": "date",
    "feesExpec": "fees_expec",
    "feesMoney": "fees_money",
    "feesPercentage": "fees_percentage",
    "contingency": "contingency",
    "courtId": "courts_id",
    "systemId": "systems_id",
    "closureDate": "status_closure",
    "finalJudgmentDate": "exit_production",
    "archivingDate": "exit_execution",
}
LAWSUIT_DATES = ("date", "closureDate", "finalJudgmentDate", "archivingDate")
LAWSUIT_MONEY = ("feesExpec", "feesMoney")
CNJ_PATTERN = re.compile(r"\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4}")


def parse_lawsuit_detail(html):
    """The lawsuit edit form (``GET /lawsuits/<id>/edit``) as plain values; ``None`` for what the form leaves empty."""
    form = parse_form(html, "lawsuit-data")
    values = _values(form)
    found = re.search(r"/lawsuits/(\d+)$", form["action"])

    def text(name):
        return values.get(name) or None

    def chosen(name):
        value, label = _selected(form, name)
        return value or None, label or None

    group_id, group = chosen("groups_id")
    type_id, action_type = chosen("type_lawsuits_id")
    stage_id, stage = chosen("steps_id")
    sub_stage_id, sub_stage = chosen("stages_id")
    user_id, user = chosen("users_id")
    court_id, court = chosen("courts_id")
    system_id, system = chosen("systems_id")
    result = values.get("status_result", "")
    return {
        "lawsuitId": found[1] if found else None,
        "processNumber": text("process_number"),
        "protocolNumber": text("protocol_number"),
        "originatingProcess": text("originating_process"),
        "folder": text("folder"),
        "date": br_to_iso(values.get("date")),
        "feesExpec": money_value(values.get("fees_expec")),
        "feesMoney": money_value(values.get("fees_money")),
        "feesPercentage": text("fees_percentage"),
        "contingency": text("contingency"),
        "notes": text("notes"),
        "groupId": group_id,
        "group": group,
        "actionTypeId": type_id,
        "actionType": action_type,
        "stageId": stage_id,
        "stage": stage,
        "subStageId": sub_stage_id,
        "subStage": sub_stage,
        "responsibleId": user_id,
        "responsible": user,
        "courtId": court_id,
        "court": court,
        "systemId": system_id,
        "system": system,
        "county": text("county"),
        "registeredOn": br_to_iso(values.get("registration")),
        "closureDate": br_to_iso(values.get("status_closure")),
        "finalJudgmentDate": br_to_iso(values.get("exit_production")),
        "archivingDate": br_to_iso(values.get("exit_execution")),
        "result": {"1": "ganho", "0": "perdido"}.get(result),
        "customers": _selected_all(form, "customer_list[]"),
        "contraryParties": _selected_all(form, "contrary_list[]"),
        "partners": _selected_all(form, "account_list[]"),
    }


def lawsuit_overrides(changes):
    """The tool's lawsuit fields (``LAWSUIT_FIELDS``; ``None`` = leave) as the form's, validated."""
    unknown = sorted(set(changes) - set(LAWSUIT_FIELDS))
    if unknown:
        raise ValueError(f"unknown lawsuit field(s): {', '.join(unknown)}")
    overrides = {}
    for key, value in changes.items():
        if value is None:
            continue
        value = str(value).strip()
        if key in LAWSUIT_DATES:
            value = iso_to_br(value, key)
        elif key in LAWSUIT_MONEY:
            value = money_text(value, key) if value else ""
        elif key in ("processNumber", "originatingProcess") and value and not CNJ_PATTERN.fullmatch(value):
            raise ValueError(f"{key} must be a CNJ number with punctuation, e.g. 0000001-00.2026.8.17.0001")
        elif key in ("responsibleId", "groupId", "actionTypeId", "courtId", "systemId") and not re.fullmatch(
            r"\d+", value
        ):
            raise ValueError(f"{key} must be a numeric id")
        elif key == "folder" and len(value) > 30:
            raise ValueError("folder has at most 30 characters")
        elif key == "feesPercentage" and not re.fullmatch(r"\d{0,3}", value):
            raise ValueError("feesPercentage is a whole number up to 3 digits")
        overrides[LAWSUIT_FIELDS[key]] = value
    if ("groups_id" in overrides) != ("type_lawsuits_id" in overrides):
        raise ValueError("groupId and actionTypeId go together: the action types belong to the group")
    return overrides


def build_lawsuit_body(form, changes, extra=None):
    """The lawsuit save (``POST /lawsuits`` or ``PUT /lawsuits/<id>``): every field of the parsed form with
    ``changes`` applied. ``extra`` adds form fields the tool does not name (stage, parties)."""
    return build_form_body(form["pairs"], {**lawsuit_overrides(changes), **(extra or {})})


def parse_created_url(response, pattern):
    """The id ADVBOX names in the ``url`` of a create answer (``lawsuits/<id>/edit``); ValueError when absent."""
    payload = json.loads(response) if isinstance(response, str) else response
    found = re.search(pattern, str((payload or {}).get("url") or "")) if isinstance(payload, dict) else None
    if not found:
        raise ValueError("ADVBOX did not name the created record in its answer")
    return found[1]


def parse_movements(html):
    """The movements of a lawsuit (``POST /filter-movements``): ``[{"movementId", "date", "text", "origin"}]``,
    ``origin`` ``manual`` (typed in ADVBOX, deletable, has an id) or ``court``."""
    movements = []
    for item in re.finditer(r'<li\b[^>]*class="([^"]*\bmovement\b[^"]*)"[^>]*>([\s\S]*?)</li>', str(html)):
        if "no_rows" in item[1].split():  # the placeholder of a lawsuit without movements
            continue
        block = item[2]
        paragraph = re.search(r"<p[^>]*>([\s\S]*?)</p>", block)
        body = paragraph[1] if paragraph else block
        when = re.search(r'<span class="time">([\s\S]*?)</span>', body)
        text = decode_cell(re.sub(r'<span class="time">[\s\S]*?</span>', " ", body))
        found = _group(r"(\d{2})\.(\d{2})\.(\d{4})", when[1], 0) if when else None
        manual = re.search(r'href="movements/(\d+)"', block)
        movements.append(
            {
                "movementId": manual[1] if manual else None,
                "date": br_to_iso(found.replace(".", "/")) if found else None,
                "text": text,
                "origin": "manual" if manual or "movement-title manual" in block else "court",
            }
        )
    return movements


def parse_lawsuit_history(html):
    """The history tab of a lawsuit (``POST /lawsuits/history/<id>``): tasks, stage changes, intimações, financial
    entries and the registration, newest first as the screen lists them."""
    items = []
    for item in re.finditer(r"<li\b([^>]*)>([\s\S]*?)</li>", str(html)):
        classes = (_group(r'class="([^"]*)"', item[1]) or "").split()
        if "no_rows" in classes or "more" in classes:
            continue
        block = item[2]
        kind = next(
            (name for name in ("publication", "transaction", "registered", "stage") if name in classes),
            "task" if "progress" in classes else None,
        )
        if kind is None:
            continue
        title = re.search(r'<div class="post-title">\s*<p[^>]*>([\s\S]*?)</p>', block)
        comments = re.search(r'<div class="post-comments[^"]*">([\s\S]*?)</div>', block)
        times = [
            br_to_iso(" ".join(decode_cell(found[1]).split()))
            for found in re.finditer(r'<p class="post-time"[^>]*>([\s\S]*?)</p>', block)
        ]
        identifier = (
            _group(r'\bid="(\d+)"', item[1]) or _group(r'href="(?:posts|transactions)/(\d+)/edit', block) or None
        )
        entry = {
            "kind": kind,
            "id": identifier,
            "title": decode_cell(title[1]) if title else "",
            "text": decode_lines(comments[1]) if comments else "",
            "date": times[0] if times else None,
            "createdAt": times[-1] if len(times) > 1 else None,
            "users": [decode_cell(user) for user in re.findall(r'<div class="icon" title="([^"]*)"', block)],
        }
        if kind == "task":
            entry["completed"] = "completed" in classes
            entry["state"] = "deleted" if "deleted" in classes else "edited" if "edited" in classes else "current"
        items.append(entry)
    return items


# -- settings (the app's configuration tables) --------------------------------------------------------------------

# table -> /content path, the DataTables columns, the field of each cell (None = not kept) and the id's href.
SETTINGS_TABLES = {
    "origins": ("origins", ["origin", "created_at"], ["name", "createdAt"], "origins"),
    "tasks": ("tasks", ["task", "reward", "last_used", "step", "created_at", ""], ["name", "reward", "lastUsed", "stage", "createdAt"], None),
    "stages": ("stages", ["stage", "board_order", "step", "created_at"], ["name", "order", "stage", "createdAt"], "stages"),
    "lawsuit_types": ("typeLawsuits", ["type", "group", "created_at"], ["name", "group", "createdAt"], "typeLawsuits"),
    "groups": ("groups", ["group", "", "created_at"], ["name", "responsible", "createdAt"], "groups"),
    "users": ("users_list", ["name", "role", "goal", "financial", "edit_tasks", "created_at"], ["name", "role", "goal", None, None, "createdAt"], "users"),
    "partners": ("partners", ["friend", "partners.created_at"], ["name", "createdAt"], "partners"),
    "workflows": ("workflow", ["name", "", "stage", "created_at"], ["name", None, "stage", "createdAt"], "workflows"),
    "squads": ("squads", ["name", "users", "created_at"], ["name", None, "createdAt"], "squads"),
    # Only the query is built here: its rows carry the id in ``data-id`` and are read by ``reports_parsers``.
    "automations": ("automations", ["description", "trigger_type", "is_active", "event", "created_at", ""], [], None),
}  # fmt: skip


def settings_path(table, *, page=1, pageSize=100, search="", archived=False):
    """The DataTables query of one configuration table, as the settings screens send it (the archived rows when
    ``archived``)."""
    if table not in SETTINGS_TABLES:
        raise ValueError(f"table must be one of {', '.join(SETTINGS_TABLES)}")
    path, columns, _, _ = SETTINGS_TABLES[table]
    pairs = [
        ("sEcho", "1"),
        ("iColumns", str(len(columns))),
        ("sColumns", ",".join(columns)),
        ("iDisplayStart", str((page - 1) * pageSize)),
        ("iDisplayLength", str(pageSize)),
    ]
    for index in range(len(columns)):
        pairs += [
            (f"mDataProp_{index}", str(index)),
            (f"sSearch_{index}", ""),
            (f"bRegex_{index}", "false"),
            (f"bSearchable_{index}", "true"),
            (f"bSortable_{index}", "true" if index == 0 else "false"),
        ]
    pairs += [
        ("sSearch", search),
        ("bRegex", "false"),
        ("iSortCol_0", "0"),
        ("sSortDir_0", "asc"),
        ("iSortingCols", "1"),
        ("search", search),
        ("report", "inactive" if archived else "active"),
        ("report_url", f"report/{path}"),
    ]
    return f"/content/{path}?{urlencode(pairs)}"


def parse_settings_table(payload, table):
    """One page of a configuration table as ``{"total", "records": [{"id", ...}]}``; the id is read from the
    ``<table>/<id>/edit`` link of the row (the task types table carries none)."""
    _, _, fields, href = SETTINGS_TABLES[table]
    records = []
    for row in _rows(payload, f"{table} settings"):
        record: dict[str, object] = {"id": None}
        if href:
            record["id"] = next(
                (found[1] for cell in row if (found := re.search(rf'href="{href}/(\d+)/edit', str(cell or "")))), None
            )
        for index, name in enumerate(fields):
            if name:
                value = decode_cell(_cell(row, index))
                if name in ("createdAt", "lastUsed"):
                    record[name] = br_to_iso(_group(r"\d{2}/\d{2}/\d{4}", value, 0))  # the cell also holds buttons
                else:
                    record[name] = value or None
        if "reward" in record:
            record["reward"] = _number(record["reward"]) if record["reward"] is not None else None
        if table == "squads":
            record["members"] = str(_cell(row, 1)).count("user-profile")
        if table == "users":
            # The toggles of the row: financial access has three states (none, medium, high), editing tasks two.
            level = next(
                (name for name in ("high", "medium") if re.search(rf'class="[^"]*\b{name}\b', str(_cell(row, 3)))),
                "none",
            )
            record["financialAccess"] = level
            record["editTasks"] = bool(re.search(r'class="[^"]*\bon\b', str(_cell(row, 4))))
        records.append(record)
    return {"total": _number(payload.get("iTotalDisplayRecords", 0)), "records": records}


def parse_select_options(html, name):
    """``[{"id", "name"}]`` of a form select, without the empty placeholder option."""
    select = re.search(rf'<select\b[^>]*\bname="{re.escape(name)}"[^>]*>([\s\S]*?)</select>', str(html))
    return [
        {"id": found[1], "name": decode_cell(found[2])}
        for found in re.finditer(r'<option\b[^>]*\bvalue="([^"]+)"[^>]*>([^<]*)</option>', select[1] if select else "")
    ]


def parse_financial_options(html):
    """The financial lists of the new-entry form (``GET /transactions/create``): accounts (with ``creditCard`` and
    ``asaas`` flags), cost centers, departments and the expense and revenue categories."""
    source = str(html)
    select = re.search(r'<select\b[^>]*\bname="debit_account"[^>]*>([\s\S]*?)</select>', source)
    accounts = [
        {
            "id": found[1],
            "name": decode_cell(found[2]),
            # An account whose flags the page does not state counts as one that charges: the tool then refuses it.
            "creditCard": _attribute(found[0], "data-creditcard") != "false",
            "asaas": _attribute(found[0], "data-asaas") != "false",
        }
        for found in re.finditer(r'<option\b[^>]*\bvalue="(\d+)"[^>]*>([^<]*)</option>', select[1] if select else "")
    ]
    return {
        "accounts": accounts,
        "costCenters": parse_select_options(source, "cost_centers_id"),
        "departments": parse_select_options(source, "sectors_id"),
        "expenseCategories": parse_select_options(source, "categories_expense"),
        "revenueCategories": parse_select_options(source, "categories_revenue"),
    }


def parse_lawsuit_form_options(html):
    """Courts and electronic systems of the lawsuit form (``GET /lawsuits/create``)."""
    return {"courts": parse_select_options(html, "courts_id"), "systems": parse_select_options(html, "systems_id")}


# -- transactions -------------------------------------------------------------------------------------------------

ENTRY_TYPES = {"expense": "1", "income": "2"}
ENTRY_NAMES = {"1": "expense", "2": "income", "3": "transfer"}


def parse_transaction_form(html):
    """A financial entry (``GET /transactions/<id>/edit``, class ``transaction-data``) as plain values."""
    source = str(html)
    form = parse_form(source, "transaction-data")
    values = _values(form)
    found = re.search(r"/transactions/(\d+)$", form["action"])
    entry = ENTRY_NAMES.get(values.get("type", ""))
    account_id, account = _selected(form, "debit_account")
    cost_id, cost = _selected(form, "cost_centers_id")
    department_id, department = _selected(form, "sectors_id")
    category_id, category = _selected(form, "categories_expense" if entry == "expense" else "categories_revenue")
    customer_id, _ = _selected(form, "customers_id")
    lawsuit_id, _ = _selected(form, "lawsuits_id")
    competence = re.fullmatch(r"(\d{2})/(\d{4})", values.get("competence", ""))
    return {
        "transactionId": found[1] if found else None,
        "entryType": entry,
        "accountId": account_id or None,
        "account": account or None,
        "costCenterId": cost_id or None,
        "costCenter": cost or None,
        "departmentId": department_id or None,
        "department": department or None,
        "categoryId": category_id or None,
        "category": category or None,
        "customerId": customer_id or None,
        "lawsuitId": lawsuit_id or None,
        "description": values.get("description") or None,
        "amount": money_value(values.get("amount")),
        "dateDue": br_to_iso(values.get("date_due")),
        "datePayment": br_to_iso(values.get("date_payment")),
        "competence": f"{competence[2]}-{competence[1]}" if competence else None,
        "internalOnly": values.get("is_internal") == "1",
        "chargeEnabled": values.get("enable_ticket") == "1",
        "registeredBy": _group(r"Registrado por\s+([^<]+?)\s*<", source),
        "pairs": form["pairs"],
    }


def build_transaction_body(
    form,
    options,
    *,
    entry_type,
    account_id,
    cost_center_id,
    category_id,
    amount,
    date_due,
    department_id="",
    customer_id="",
    lawsuit_id="",
    description="",
    date_payment="",
):
    """The new-entry save: the parsed ``/transactions/create`` form with the entry filled in. The charge (boleto or
    card, ``enable_ticket``) is never sent, nor is a transfer, an installment plan or a recurrence."""
    if entry_type not in ENTRY_TYPES:
        raise ValueError("entryType must be expense or income")
    account = next((item for item in options["accounts"] if item["id"] == str(account_id)), None)
    if account is None:
        raise ValueError(f"unknown account id {account_id}; the options are in advbox_get_settings(table='financial')")
    if account["asaas"] or account["creditCard"]:
        raise ValueError(
            f"account {account['name']!r} issues charges or is a credit card; entries on it are not created by this tool"
        )
    categories = options["expenseCategories" if entry_type == "expense" else "revenueCategories"]
    if str(category_id) not in {item["id"] for item in categories}:
        raise ValueError(f"category {category_id} is not an {entry_type} category; see advbox_get_settings")
    if str(cost_center_id) not in {item["id"] for item in options["costCenters"]}:
        raise ValueError(f"unknown cost center id {cost_center_id}; see advbox_get_settings")
    department = str(department_id or "")
    if department and department not in {item["id"] for item in options["departments"]}:
        raise ValueError(f"unknown department id {department}; see advbox_get_settings")
    customer, lawsuit = str(customer_id or ""), str(lawsuit_id or "")
    if lawsuit and not customer:
        raise ValueError("an entry linked to a lawsuit needs the customer (customerId) too")
    due = date.fromisoformat(date_due)
    description = str(description or "").strip()
    if len(description) > 1000:
        raise ValueError("description has at most 1000 characters")
    overrides = {
        "type": ENTRY_TYPES[entry_type],
        "debit_account": str(account_id),
        "cost_centers_id": str(cost_center_id),
        "sectors_id": department,
        "categories_expense": str(category_id) if entry_type == "expense" else "",
        "categories_revenue": str(category_id) if entry_type == "income" else "",
        "customers_id": customer,
        "lawsuits_id": lawsuit,
        "description": description,
        "amount": money_text(amount),
        "date_due": due.strftime("%d/%m/%Y"),
        "competence": due.strftime("%m/%Y"),
        "date_payment": iso_to_br(date_payment or "", "datePayment"),
    }
    if date_payment and date.fromisoformat(date_payment) > datetime.now(OFFICE_TIMEZONE).date():
        raise ValueError("datePayment cannot be in the future")
    if overrides["amount"] == "0,00":
        raise ValueError("amount must be greater than zero")
    return build_form_body(form["pairs"], overrides, drop={"enable_ticket", "billing_type", "is_internal"})


# -- agenda -------------------------------------------------------------------------------------------------------

AGENDA_STATUS = {"pending": "pending", "completed": "completed", "delayed": "overdue"}


def parse_agenda(events):
    """The events of ``GET /fullcalendar`` (tasks and appointments in a date window), without the long ``title``."""
    parsed = []
    for event in events if isinstance(events, list) else []:
        if not isinstance(event, dict):
            continue
        users = [
            {
                "id": str(user.get("id")),
                "name": user.get("name") or "",
                "important": bool((user.get("pivot") or {}).get("important")),
                "urgent": bool((user.get("pivot") or {}).get("urgent")),
                "completedAt": (user.get("pivot") or {}).get("completed"),
            }
            for user in event.get("users") or []
            if isinstance(user, dict)
        ]
        parsed.append(
            {
                "postId": str(event.get("id")),
                "start": event.get("start"),
                "end": event.get("end"),
                "deadline": event.get("date_deadline"),
                "allDay": bool(event.get("allDay")),
                "task": event.get("task") or "",
                "processNumber": event.get("process_number"),
                "protocolNumber": event.get("protocol_number"),
                "actionType": event.get("type"),
                "customers": event.get("names") or None,
                "status": AGENDA_STATUS.get(str(event.get("className")), "pending"),
                "users": users,
            }
        )
    return parsed
