"""Request builders for the ADVBOX listings (DataTables queries and form bodies): pure functions, no HTTP."""

import re
from datetime import datetime, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from jurisync.core.errors import InputError

DEFAULT_STEPS = (9, 1, 6, 2, 3, 4, 5, 7)


TABLES = {
    "customers": {
        "columns": ["", "name", "", "city", "created_at"],
        "names": ["selection", "name", "phone", "cityState", "createdAt"],
        "sortable": [False, True, False, True, True],
        "sortColumn": 1,
    },
    "lawsuits": {
        "columns": ["names_order", "type", "process_number", "lawsuits.created_at", "", "date_last_movement"],
        "names": ["parties", "actionType", "processNumber", "createdAt", "lastMovement", "movementDate"],
        "sortable": [True, True, True, True, False, True],
        "sortColumn": 0,
    },
}


ACTIVITY_COLUMNS = ["", "important", "urgent", "", "task", "names_order", "start", "posts.date_deadline", "users.name"]


ACTIVITY_SORTABLE = [False, True, True, False, True, True, True, True, True]


def _js_bool(value):
    return "true" if value else "false"


def _columns(sortable, searchable=None):
    """DataTables' five fields per column, in the screens' order; ``searchable`` None follows ``sortable``."""
    pairs = []
    for index, flag in enumerate(sortable):
        pairs += [
            (f"mDataProp_{index}", str(index)),
            (f"sSearch_{index}", ""),
            (f"bRegex_{index}", "false"),
            (f"bSearchable_{index}", _js_bool(flag if searchable is None else searchable)),
            (f"bSortable_{index}", _js_bool(flag)),
        ]
    return pairs


def positive_integer(value, name, maximum):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ValueError(f"{name} must be between 1 and {maximum}")


# Filters of the customers screen (``form-filter filter-customers``). ``type`` narrows the people listed; the birthday
# types only know today and the current month (there is no month parameter).
CUSTOMER_KINDS = ("customers", "opposite", "active_processes", "inactive_processes", "birthdays", "birthdays_month")


# "Movimentados..." presets of the lawsuits screen (``captured``); the court captures count, not manual movements.
LAWSUIT_CAPTURED = (
    "all", "actived", "month", "weekly", "today", "no_update", "no_update_30", "no_update_45", "no_update_90", "closures"
)  # fmt: skip


CONTINGENCIES = ("PROVÁVEL/CHANCE ALTA", "POSSÍVEL/TALVEZ", "REMOTA/DIFÍCIL")


# Filter field -> how the screen sends it: "text" (one value), "id" (one number), "ids" (repeated ``name[]``) or "flag".
TABLE_FILTERS = {
    "customers": {
        "type": "text",
        "state": "text",
        "city": "text",
        "partner_id": "id",
        "customer_origin_id": "ids",
        "archive": "flag",
    },
    "lawsuits": {
        "captured": "text",
        "customer": "id",
        "customer_type": "text",
        "groups_id": "ids",
        "type_lawsuits_id": "ids",
        "steps_id": "ids",
        "stages_id": "ids",
        "courts_id": "ids",
        "systems_id": "id",
        "partner_id": "id",
        "users_id": "ids",
        "contingency": "text",
        "customer_origin_id": "ids",
        "archive": "flag",
    },
}
FILTER_CHOICES = {
    ("customers", "type"): CUSTOMER_KINDS,
    ("lawsuits", "captured"): LAWSUIT_CAPTURED,
    ("lawsuits", "customer_type"): ("PF", "PJ"),
    ("lawsuits", "contingency"): CONTINGENCIES,
}
# The screen sends one responsible per query: two values make ADVBOX answer 413.
SINGLE_FILTERS = {("lawsuits", "users_id")}


def _filter_pairs(kind, filters):
    """The screen's filter fields of one listing as (name, value) pairs; unknown or malformed filters are refused."""
    known = TABLE_FILTERS[kind]
    unknown = sorted(set(filters) - set(known))
    if unknown:
        raise ValueError(f"unknown {kind} filter(s): {', '.join(unknown)}; known: {', '.join(known)}")
    scalars, lists = {}, []
    for name, how in known.items():
        value = filters.get(name)
        if value in (None, "", [], ()):
            continue
        if how in ("text", "id"):
            if how == "id" and (isinstance(value, bool) or not str(value).isdigit()):
                raise ValueError(f"{name} must be a numeric id")
            choices = FILTER_CHOICES.get((kind, name))
            if choices and value not in choices:
                raise ValueError(f"{name} must be one of {', '.join(choices)}")
            scalars[name] = str(value)
        elif how == "flag":
            if value:
                scalars[name] = "1"
        else:
            items = [value] if isinstance(value, int | str) else list(value)
            if any(isinstance(item, bool) or not str(item).isdigit() for item in items):
                raise ValueError(f"{name} must be numeric ids")
            if (kind, name) in SINGLE_FILTERS and len(items) > 1:
                raise ValueError(f"{name} takes one id per query (ADVBOX refuses several)")
            lists += [(f"{name}[]", str(item)) for item in items]
    return scalars, lists


def table_path(
    kind, *, page=1, pageSize=50, search="", sortColumn=None, sortDir="asc", dateFrom="", dateUntil="", filters=None
):
    positive_integer(page, "page", 2**53 - 1)
    positive_integer(pageSize, "pageSize", 100)
    table = TABLES[kind]
    sort = table["sortColumn"] if sortColumn is None else sortColumn
    if not isinstance(sort, int) or not 0 <= sort < len(table["columns"]):
        raise ValueError("sortColumn out of range")
    if sortDir not in ("asc", "desc"):
        raise ValueError("sortDir must be asc or desc")
    for value in (dateFrom, dateUntil):
        if value and not re.fullmatch(r"\d{2}/\d{2}/\d{4}", value):
            raise ValueError("dateFrom/dateUntil must be DD/MM/YYYY")
    query = {
        "sEcho": "1",
        "iColumns": str(len(table["columns"])),
        "sColumns": ",".join(table["columns"]),
        "iDisplayStart": str((page - 1) * pageSize),
        "iDisplayLength": str(pageSize),
        "sSearch": search,
        "bRegex": "false",
        "iSortCol_0": str(sort),
        "sSortDir_0": sortDir,
        "iSortingCols": "1",
        "search": search,
        "report_url": f"report/{kind}",
    }
    scalars, lists = _filter_pairs(kind, filters or {})
    pairs = list(query.items()) + _columns(table["sortable"])
    if kind == "customers":
        extra = dict.fromkeys(("type", "state", "city", "partner_id", "date_from", "date_until"), "")
    else:
        scalars.setdefault("captured", "all")
        if not any(name == "steps_id[]" for name, _ in lists):
            lists += [("steps_id[]", str(step)) for step in DEFAULT_STEPS]
        extra = dict.fromkeys(
            ("customer", "customer_type", "systems_id", "partner_id", "contingency", "date_from", "date_until"), ""
        )
    extra.update(scalars)
    if dateFrom:
        extra["date_from"] = dateFrom
    if dateUntil:
        extra["date_until"] = dateUntil
    pairs += lists + list(extra.items())
    return f"/content/{kind}?{urlencode(pairs)}"


# The Tarefas screen's "Situação" select: the server ignores any other value and returns the pending tasks.
COMPLETED_VALUES = {"pendentes": "pendentes", "concluidas": "finalizados"}


# "Prioridade" checkboxes of the Tarefas filters.
PRIORITIES = {"normal": 1, "urgente": 2, "importante": 3}


# The date the Tarefas range filters on (``column``): the appointment, the fatal deadline, the creation or the
# completion (only with completed tasks).
ACTIVITY_DATE_COLUMNS = ("start", "date_deadline", "created_at", "completed")


def build_activities_body(
    token,
    *,
    page=1,
    pageSize=50,
    search="",
    completed="pendentes",
    responsibleIds=(),
    dateFrom="",
    dateTo="",
    priorities=(1, 2, 3),
    taskTypeId="",
    stepId="",
    groupIds=(),
    lawsuitTypeIds=(),
    column="start",
):
    """Form body of the Tarefas listing (``POST /content/posts``), as the screen sends it.

    ``taskTypeId`` is a task template id, or ``publications``/``schedule`` for the screen's two built-in types;
    ``stepId`` is a lawsuit stage (Etapa); ``groupIds`` are the lawsuit groups; ``lawsuitTypeIds`` the action types.
    ``column`` is the date the range filters on (``ACTIVITY_DATE_COLUMNS``); ``completed`` filters completed tasks only.
    """
    positive_integer(page, "page", 2**53 - 1)
    positive_integer(pageSize, "pageSize", 100)
    if completed not in COMPLETED_VALUES:
        raise ValueError(f"completed must be one of {', '.join(COMPLETED_VALUES)}")
    if column not in ACTIVITY_DATE_COLUMNS:
        raise ValueError(f"column must be one of {', '.join(ACTIVITY_DATE_COLUMNS)}")
    if column == "completed" and completed != "concluidas":
        raise ValueError("column=completed only exists for completed tasks (completed=concluidas)")
    body = {
        "sEcho": "1",
        "iColumns": str(len(ACTIVITY_COLUMNS)),
        "sColumns": ",".join(ACTIVITY_COLUMNS),
        "iDisplayStart": str((page - 1) * pageSize),
        "iDisplayLength": str(pageSize),
        "sSearch": search,
        "bRegex": "false",
        "iSortCol_0": "1",
        "sSortDir_0": "desc",
        "iSortCol_1": "2",
        "sSortDir_1": "desc",
        "iSortingCols": "2",
        "_token": token,
        "search": search,
        "completed": COMPLETED_VALUES[completed],
        "tasks_id": str(taskTypeId or ""),
        "column": column,
        "start_from": dateFrom,
        "start_until": dateTo,
        "page": "posts",
        "steps_id": str(stepId or ""),
        "sender": "0",
        "future": "1",
        "sOrigin": "posts",
        "report_url": "report/tasks",
    }
    if responsibleIds:
        body["enable_multiple"] = "1"
    pairs = list(body.items()) + _columns(ACTIVITY_SORTABLE, searchable=True)
    pairs += [("multiple_users_id[]", str(user)) for user in responsibleIds]
    pairs += [("priority[]", str(priority)) for priority in priorities]
    pairs += [("groups_id[]", str(group)) for group in groupIds]
    pairs += [("type_lawsuits_id[]", str(kind)) for kind in lawsuitTypeIds]
    return urlencode(pairs)


# Intimações screen presets (Hoje, últimos 3/7/30 dias). The endpoint ignores `interval`; only the dates filter.
PUBLICATION_PERIODS = {"today": 0, "3d": 3, "7d": 7, "30d": 30}


PUBLICATION_PAGE_SIZE_MAX = 200


# ``date_from`` may not be older than today minus this many days: ADVBOX answers 422 (validation.after_or_equal).
PUBLICATION_WINDOW_DAYS = 31


PUBLICATION_COLUMNS = ["", "start", "", "", "users.name", "completed", ""]


PUBLICATION_SORTABLE = (1, 4, 5)


BRAZIL = ZoneInfo("America/Sao_Paulo")


def office_today():
    """Today's date where the office works (the server's clock zone does not matter)."""
    return datetime.now(BRAZIL).date()


def publication_dates(period=None, dateFrom="", dateTo="", today=None):
    """Resolve a preset or an explicit range into the ``dd/mm/yyyy`` pair the endpoint requires; a start older than
    the 31-day window ADVBOX lists is refused here, before the request."""
    if period and (dateFrom or dateTo):
        raise ValueError("pass either period or dateFrom/dateTo, not both")
    if period:
        if period not in PUBLICATION_PERIODS:
            raise ValueError(f"period must be one of {', '.join(PUBLICATION_PERIODS)}")
        end = today or office_today()
        return (end - timedelta(days=PUBLICATION_PERIODS[period])).strftime("%d/%m/%Y"), end.strftime("%d/%m/%Y")
    if not (dateFrom and dateTo):
        raise ValueError("pass period (today, 3d, 7d, 30d) or both dateFrom and dateTo")
    start, end = (datetime.strptime(value, "%d/%m/%Y") for value in (dateFrom, dateTo))
    if start > end:
        raise ValueError("dateFrom is after dateTo")
    oldest = (today or office_today()) - timedelta(days=PUBLICATION_WINDOW_DAYS)
    if start.date() < oldest:
        raise InputError(
            f"ADVBOX lists intimações only from {PUBLICATION_WINDOW_DAYS} days back ({oldest:%d/%m/%Y}); "
            f"dateFrom {dateFrom} is older",
            next_step=(
                f"use dateFrom a partir de {oldest:%d/%m/%Y}; para intimações mais antigas de um processo, leia a "
                "seção Intimações de advbox_get_lawsuit_report, que não tem essa janela."
            ),
        )
    return dateFrom, dateTo


def build_publications_query(
    token, *, page=1, pageSize=50, dateFrom, dateTo, courtId="", processNumber="", responsibleId=""
):
    """The DataTables query the Intimações screen sends; the column and sort fields are required by the server."""
    positive_integer(page, "page", 2**53 - 1)
    positive_integer(pageSize, "pageSize", PUBLICATION_PAGE_SIZE_MAX)
    columns = len(PUBLICATION_COLUMNS)
    pairs = [
        ("sEcho", "1"),
        ("iColumns", str(columns)),
        ("sColumns", ",".join(PUBLICATION_COLUMNS)),
        ("iDisplayStart", str((page - 1) * pageSize)),
        ("iDisplayLength", str(pageSize)),
    ]
    pairs += _columns([index in PUBLICATION_SORTABLE for index in range(columns)], searchable=True)
    pairs += [
        ("sSearch", ""),
        ("bRegex", "false"),
        ("iSortCol_0", "5"),
        ("sSortDir_0", "asc"),
        ("iSortingCols", "1"),
        ("_token", token),
        ("interval", ""),
        ("user", str(responsibleId)),
        ("date_from", dateFrom),
        ("date_until", dateTo),
        ("customer", ""),
        ("courts_id", str(courtId)),
        ("process_number", processNumber),
        ("report_url", "report/publications"),
    ]
    return urlencode(pairs)


def resolve_court(courts, tribunal):
    """Match a sigla (``TRF5``) to one court option; ambiguous or unknown values list the candidates."""
    wanted = str(tribunal).strip().upper()
    exact = [court for court in courts if court["code"] == wanted]
    if len(exact) == 1:
        return exact[0]
    near = exact or [court for court in courts if wanted in court["label"].upper()]
    if len(near) == 1:
        return near[0]
    options = ", ".join(court["label"] for court in (near or courts)[:12])
    raise ValueError(f"tribunal {tribunal!r} {'is ambiguous' if near else 'was not found'}; options: {options}")
