"""ADVBOX configuration tables and select options."""

import re
from urllib.parse import urlencode

from jurisync.connectors.advbox.common_parsers import _cell, _group, _number, _rows, br_to_iso, decode_cell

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
