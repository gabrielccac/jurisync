"""Parsers of the ADVBOX BI answers (the management reports and the user panel) and of the Flowter automations screens.

The BI routes answer HTML fragments built for the screen. Only their stable parts are read: the class names of the
blocks and the labels the screen itself prints; nothing is kept as HTML.
"""

import json
import re

from jurisync.connectors.advbox.common_parsers import br_to_iso, decode_cell
from jurisync.core.errors import PortalError

# The four figures of a user's row in the productivity ranking, by the title the screen gives each icon.
PRODUCTIVITY_FIELDS = {
    "Pontuação": "points",
    "Tarefas resolvidas": "resolved",
    "Tarefas atrasadas": "late",
    "Envolvimento nas tarefas": "involvementPct",
}
BI_PHASES = ("prospection", "production", "execution")
PANEL_KEYS = {"pending": "pending", "completed": "completed", "points": "reward"}


def _text(pattern, html):
    """The decoded text of the first match of ``pattern`` (one group), or None."""
    found = re.search(pattern, html)
    return decode_cell(found[1]) or None if found else None


def _integer(text):
    digits = re.sub(r"\D", "", str(text or ""))
    return int(digits) if digits else 0


def _figure(text):
    """A figure the screen prints: money (``R$ 1.234,56``) as a number, a plain count as an integer, else the text."""
    text = decode_cell(text)
    money = re.fullmatch(r"R\$\s*(-?[\d.]+(?:,\d+)?)", text)
    if money:
        return float(money[1].replace(".", "").replace(",", "."))
    return int(text.replace(".", "")) if re.fullmatch(r"\d{1,3}(?:\.\d{3})*|\d+", text) else text


def parse_panel(payload):
    """``{pending, completed, points}`` from the panel counters (``POST /user-performance``)."""
    try:
        data = json.loads(payload) if isinstance(payload, str) else payload
        counters = {name: _text(r'class="total">([^<]*)<', data[key]) for name, key in PANEL_KEYS.items()}
        if None in counters.values():
            raise ValueError("a counter is missing")
        return {name: _integer(value) for name, value in counters.items()}
    except (ValueError, TypeError, KeyError):
        raise PortalError(
            "ADVBOX did not answer the panel counters", next_step="tente de novo mais tarde; relate se persistir."
        ) from None


def parse_productivity(html):
    """The ranking of ``POST /management/productivity``: one entry per user, in the order the screen gives."""
    users = []
    for block in re.split(r'<div class="profile">', str(html))[1:]:
        user: dict[str, object] = {
            "id": _text(r"management-productivity3-(\d+)", block),
            "name": _text(r'<p class="name">([\s\S]*?)</p>', block),
            "occupation": _text(r'<p class="occupation">([\s\S]*?)</p>', block),
        }
        for title, value in re.findall(r'<li title="([^"]*)">[\s\S]*?<p class="value[^"]*">([^<]*)</p>', block):
            if title in PRODUCTIVITY_FIELDS:
                user[PRODUCTIVITY_FIELDS[title]] = _integer(value)
        users.append(user)
    return users


def parse_overdue(html):
    """One page of ``POST /management/overdue-tasks``: the overdue count of each task type (the end is a ``no-row``)."""
    pattern = r'<p class="total">\s*([\d.]+)\s*</p>\s*<p class="task">([\s\S]*?)</p>'
    return [{"task": decode_cell(task), "overdue": _integer(total)} for total, task in re.findall(pattern, str(html))]


def parse_bi_line(html):
    """The bars of one group of a lifetime/expense report (or of ``lifetime-type``): the average time of each phase,
    the whole cycle and the labelled figures (average fees, cost per process...)."""
    html = str(html)
    line = {}
    for phase in BI_PHASES:
        title = re.search(rf'<div class="line {phase}"[^>]*title="([^"]*)"', html)
        # "3 meses e 12 dias em produção - média de 40 processos": the time is what comes before " em ".
        line[phase] = decode_cell(title[1]).split(" em ")[0] if title else None
    cycle = _text(r'<p class="total-months" title="([^"]*)"', html)
    line["cycle"] = cycle.removeprefix("Rotação completa em ") if cycle else None
    line["figures"] = {
        decode_cell(label): _figure(value)
        for label, value in re.findall(r'<p class="total-label" data-title="([^"]*)">([^<]*)</p>', html)
    }
    return line


def parse_bi(html):
    """A lifetime or expense report (``POST /management/lifetime|expense``): the headline figures per phase, the
    averages of the summary row and one bars entry per action group."""
    html = str(html)
    phases = []
    for block in re.findall(r'<li>\s*<div class="col">\s*<p class="title[^"]*">([\s\S]*?)</li>', html):
        title = re.match(r"([\s\S]*?)</p>", block)
        result = re.search(r'<p class="result">([^<]*)</p>', block)
        if not (title and result):
            continue
        entry = {"label": decode_cell(title[1]), "value": _figure(result[1])}
        unit = re.search(r'<p class="label">([^<]*)</p>', block)
        phases.append({**entry, "unit": decode_cell(unit[1])} if unit else entry)
    averages = [
        {"label": decode_cell(label), "value": _figure(value)}
        for label, value in re.findall(
            r'<div class="col">\s*<p>([^<]*)</p>\s*<i[^>]*summary-help[\s\S]*?<p class="total">([^<]*)</p>', html
        )
    ]
    chunks = re.split(r'<p class="label" title="', html)[1:]
    groups = [{"group": decode_cell(chunk.split('"', 1)[0]), **parse_bi_line(chunk)} for chunk in chunks]
    return {"phases": phases, "averages": averages, "groups": groups}


# -- Flowter automations ------------------------------------------------------------------------------------------


def parse_automations(payload):
    """``(total, rows)`` of the automations table: id, name, trigger type, on/off, what fires it and creation date."""
    rows = []
    for cells in (payload or {}).get("data") or []:
        identifier = re.search(r'data-id="(\d+)"', str(cells[0]))
        rows.append(
            {
                "id": identifier[1] if identifier else None,
                "name": decode_cell(cells[0]) or None,
                "trigger": decode_cell(cells[1]) or None,
                "active": bool(re.search(r'class="[^"]*\bon\b', str(cells[2]))),
                "fires": decode_cell(cells[3]) or None,
                "createdAt": br_to_iso(decode_cell(cells[4])),
            }
        )
    return int((payload or {}).get("iTotalDisplayRecords") or 0), rows


# The events whose card text is safe to show: the others (http, sms) can name an address or a header.
SHOWN_EVENTS = ("task", "interval", "condition")


def _quoted(text):
    return re.sub(r"[“”\"]|&[lr]dquo;", "", text).strip()


def _description(html):
    """``(title, text)`` of an automation card: the bold lead (``Enviar tarefa``) and what follows it."""
    lead = re.search(r"<strong>([\s\S]*?)</strong>([\s\S]*)", html)
    if not lead:
        return decode_cell(html) or None, None
    return decode_cell(lead[1]) or None, _quoted(decode_cell(lead[2])) or None


def parse_automation_editor(html):
    """The editor of an automation (``POST /automations/<id>``, which only opens it): the name, the trigger and the
    events in order. Card texts only: the ``http`` and ``sms`` events are listed, never their address or headers."""
    html = re.sub(r"<!--[\s\S]*?-->", "", str(html))
    name = re.search(r'name="description"[^>]*\bvalue="([^"]*)"', html)
    container = html.split('class="automation-container"', 1)[-1]
    trigger = None
    events = []
    for item in re.split(r'<li class="automation-container-items-item', container)[1:]:
        cards = re.findall(r"<p class=\"automation-item-description[^\"]*\">([\s\S]*?)</p>", item)
        kind = re.search(r'class="automation-item(?:\s+([^"]*))?"', item)
        if not cards or not kind:
            continue  # a connector between two items
        title, text = _description(cards[0])
        if item.startswith(' trigger"'):
            trigger = {"when": title, "target": text}
            continue
        identifier = re.search(r'data-id="(\d+)"', item)
        label = ((kind[1] or "").split() or ["event"])[0]
        shown = label in SHOWN_EVENTS  # an http or sms card may carry an address or a header: only its type is kept
        events.append(
            {
                "id": identifier[1] if identifier else None,
                "kind": label,
                "title": title,
                "text": text if shown else None,
                "detail": decode_cell(cards[1]) if shown and len(cards) > 1 else None,
            }
        )
    return {"name": decode_cell(name[1]) if name else None, "trigger": trigger, "events": events}


def parse_automation_task_form(html):
    """``(delayDays, calendar)`` of a task event (``GET /automations/<eventId>/edit?ev=task``); Nones when absent."""
    html = str(html)
    delay = re.search(r'name="delay_days"[^>]*\bvalue="(\d+)"', html)
    select = re.search(r'<select[^>]*name="calendar_type"[^>]*>([\s\S]*?)</select>', html)
    chosen = re.search(r'<option[^>]*value="([^"]*)"[^>]*selected', select[1]) if select else None
    return (int(delay[1]) if delay else None), (chosen[1] if chosen else None)
