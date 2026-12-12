"""ADVBOX lawsuit forms, reports and movement history."""

import json
import re

from jurisync.connectors.advbox.common_parsers import (
    _attribute,
    _cell,
    _group,
    _number,
    _rows,
    br_to_iso,
    decode_cell,
    decode_lines,
    iso_to_br,
    money_text,
    money_value,
)
from jurisync.connectors.advbox.form_parsers import _selected, _selected_all, _values, build_form_body, parse_form
from jurisync.connectors.advbox.settings_parsers import parse_select_options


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


def build_lawsuit_stage_body(form, stage_id, sub_stage_id):
    """The screen's lawsuit save with only ``steps_id`` and ``stages_id`` replaced."""
    names = {name for name, _ in form["pairs"]}
    if "steps_id" not in names or "stages_id" not in names:
        raise ValueError("ADVBOX lawsuit form has no stage (steps_id) or sub-stage (stages_id) field")
    return build_form_body(form["pairs"], {"steps_id": str(stage_id), "stages_id": str(sub_stage_id or "")})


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


def parse_lawsuit_form_options(html):
    """Courts and electronic systems of the lawsuit form (``GET /lawsuits/create``)."""
    return {"courts": parse_select_options(html, "courts_id"), "systems": parse_select_options(html, "systems_id")}
