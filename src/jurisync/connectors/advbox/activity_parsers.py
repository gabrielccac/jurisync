"""ADVBOX tasks, publications, workflows and agenda payloads."""

import json
import re
from datetime import datetime
from html import unescape

from jurisync.connectors.advbox.common_parsers import (
    OFFICE_TIMEZONE,
    _attribute,
    _brazilian_date,
    _cell,
    _group,
    _number,
    _rows,
    decode_cell,
    decode_lines,
    strict_date,
)


def _data_attribute(html, name):
    return _group(rf'data-{name}="([^"]*)"', html)


def _today():
    """Today's date where the office works: a task due today is not overdue, whatever the server's clock zone."""
    return datetime.now(OFFICE_TIMEZONE).date()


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
