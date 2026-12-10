"""Allowlisted Juridiq reads using the application's bearer session."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from functools import partial
from math import isfinite
from typing import Any, Literal
from urllib.parse import urlencode
from uuid import UUID

from jurisync.connectors.juridiq import parsers
from jurisync.connectors.juridiq.api import JuridiqApi, _record, _segment, _value
from jurisync.core.contracts import JuridiqRead

type Filters = dict[str, str | bool | int | float | list[str] | None]
type Pagination = Literal["local", "page", "cursor", "none"]
PERSON_FILTERS = (
    "search name document phone email type ownerId tag code isPrivate initialDate finalDate orderBy orderByField"
)
TIME_FILTERS = "title module status isDone userId personId lawSuitId orderBy orderByField startDate endDate"
TRANSACTION_FILTERS = (
    "descriptionSearch clientSearch categoryId type billId personId lawSuitId partnerId periodType startDate endDate "
    "month year periodByDate orderBy orderByField isPaid isDefaulters"
)
CONSULTING_FILTERS = "subject clientId isPrivate isArchived processNumber consultingColumnId tagIds responsibleIds"
SIGNATURE_FILTERS = "status personId responsibleId startDate endDate search"


@dataclass(frozen=True)
class Read:
    path: str
    fields: str = ""
    detail: str = ""
    key: str = "data"
    pagination: Pagination = "local"
    required: str = ""
    fixed: tuple[tuple[str, str], ...] = ()
    page_size: str = "limit"
    rows: Callable[[Any], Any] | None = None
    project: Callable[[Any], Any] | None = None
    post: bool = False
    path_filter: str = ""


RECORD_READS = {
    "people": Read("/person/", PERSON_FILTERS, "/person/{id}", pagination="page"),
    "person_origins": Read("/person-origin/"),
    "person_fields": Read("/person-custom-fields/"),
    "lawsuit_fields": Read("/law-suit-custom-fields/"),
    "task_fields": Read("/task-custom-fields/"),
    "consulting_fields": Read("/consulting-custom-fields/"),
    "action_types": Read("/typeAction/", "name orderBy", "/typeAction/{id}", pagination="page"),
    "action_groups": Read("/actionGroup/", "name orderBy", "/actionGroup/{id}", pagination="page"),
    "risk_levels": Read("/degree-of-risk/", "name orderBy profile", "/degree-of-risk/{id}", pagination="page"),
    "wiki_notes": Read("/wiki/notes/", "parentId section", "/wiki/notes/{id}", pagination="page"),
    "wiki_search": Read("/wiki/notes/search", "q", required="q"),
    "wiki_comments": Read("/wiki/notes/{id}/comments"),
    "audiences": Read(
        "/audience/",
        "title type lawSuit personId start end date audienceTypes statusFilter orderBy orderByField",
        "/audience/{id}",
        pagination="page",
    ),
    "movements": Read(
        "/movements/",
        "isHandled sources kinds start end lawSuitId tagId instance keySearch orderBy grouped",
        pagination="page",
    ),
    "movement_count": Read("/movements/count", pagination="none"),
    "monitoring_queue": Read("/lawSuit/v2/monitoring/queue", "processNumber status"),
    "monitoring_issues": Read("/lawSuit/v2/monitoring/issues", "processNumber status", key="response"),
    "board_tree": Read("/task-board/show-folder-board-column"),
    "archived_board_tree": Read("/task-board/show-archived-folder-board-column", pagination="none"),
    "board_folders": Read("/task-board/list-folders", key="folders"),
    "task_board": Read(
        "/task-board/list-column-with-tasks-by-board",
        "title responsible priority lawSuitId personId start end tag",
        key="columns",
        pagination="page",
    ),
    "subtasks": Read("/task/{id}", key="subtasks"),
    "timesheets": Read(
        "/time-sheet/",
        TIME_FILTERS + " taskId subtaskId audienceId",
        "/time-sheet/{id}",
        pagination="page",
    ),
    "workflows": Read(
        "/workflow/",
        "variant",
        "/workflow/{id}",
        key="workflows",
        rows=lambda value: parsers.select(
            value,
            frozenset(
                [
                    "id",
                    "name",
                    "description",
                    "isActive",
                    "variant",
                    "trigger",
                    "activeInstanceCount",
                    "lastUsedAt",
                    "tags",
                ]
            ),
        ),
    ),
    "workflow_catalog": Read("/workflow/catalog", pagination="none"),
    "workflow_states": Read("/workflow/states", pagination="none"),
    "workflow_state_options": Read(
        "/workflow/states/options",
        "entityType state",
        key="items",
        required="entityType state",
    ),
    "workflow_instances": Read(
        "/workflow/instances",
        "workflowId status variants search triggerEntityType triggerEntityId",
        "/workflow/instances/{id}",
        key="items",
        pagination="cursor",
        rows=lambda value: parsers.select(
            value,
            frozenset(
                [
                    "id",
                    "workflowId",
                    "sequence",
                    "status",
                    "currentStepId",
                    "pendingStepId",
                    "startedAt",
                    "completedAt",
                    "workflow",
                ]
            ),
        ),
    ),
    "workflow_pending": Read("/workflow/pending", key="items"),
    "signatures": Read(
        "/signature/",
        SIGNATURE_FILTERS,
        "/signature/{id}",
        pagination="page",
        rows=parsers.signature,
    ),
    "signature_history": Read(
        "/signature/history/{id}", rows=lambda value: parsers.select(value, parsers.HISTORY_FIELDS)
    ),
    "signature_batches": Read(
        "/signature/batch",
        "status responsibleId startDate endDate search",
        pagination="page",
        page_size="pageSize",
        rows=parsers.signature,
    ),
    "signature_count": Read("/signature/count", "context startDate endDate", pagination="none"),
    "consulting": Read("/consulting/", CONSULTING_FILTERS, "/consulting/{id}", pagination="page"),
    "funnels": Read("/funnels/", "name clientId lawSuitId", "/funnels/{id}"),
    "consulting_columns": Read(
        "/consulting-columns/",
        CONSULTING_FILTERS + " funnelId name",
        "/consulting-columns/{id}",
        fixed=(("isSettings", "true"),),
        key="columns",
    ),
}

FINANCE_READS = {
    "transactions": Read(
        "/financial/transactions",
        TRANSACTION_FILTERS,
        "/financial/transactions/{id}",
        pagination="page",
        rows=lambda value: parsers.select(value, parsers.TRANSACTION_FIELDS),
    ),
    "accounts_payable": Read(
        "/financial/transactions",
        TRANSACTION_FILTERS.replace(" type ", " ").replace(" isPaid ", " "),
        pagination="page",
        fixed=(("type", "outcoming"), ("isPaid", "false")),
        rows=lambda value: parsers.select(value, parsers.TRANSACTION_FIELDS),
    ),
    "balance": Read("/financial/transactions/balance", pagination="none"),
    "payments": Read("/financial/transactions/{id}/payments"),
    "installments": Read("/financial/transactions/{id}/installments", key="installments"),
    "bills": Read("/financial/bills", "name includeInactive orderBy", "/financial/bills/{id}", pagination="page"),
    "categories": Read(
        "/financial/categories", "name type color icon orderBy", "/financial/categories/{id}", pagination="page"
    ),
    "cost_centers": Read("/financial/cost-centers"),
    "partners": Read(
        "/financial/partners",
        "name lawsuitSearch oabStatus practiceType commissionType excludeInactive orderBy",
        "/financial/partners/{id}",
        pagination="page",
        rows=lambda value: parsers.select(value, parsers.PARTNER_FIELDS),
    ),
    "bank_accounts": Read("/financial/bank-accounts"),
    "bank_statement": Read("/financial/bank-accounts/{id}/statements", key="lines", pagination="cursor"),
    "bill_statement": Read("/financial/bills/{id}/statement", "from to", key="movements"),
    "cash_flow": Read("/financial/reports/cash-flow", "from to", pagination="none"),
    "cash_flow_statement": Read(
        "/financial/reports/cash-flow/statement",
        "from to billId forecast",
        pagination="none",
        required="from to",
    ),
    "cash_flow_entries": Read(
        "/financial/reports/cash-flow/statement/entries",
        "from to billId forecast section lineKey",
        key="entries",
        required="from to section lineKey",
    ),
    "dre": Read("/financial/reports/dre", "year month costCenterId", key="lines", required="year month"),
    "aging": Read("/financial/aging", "side", key="buckets", required="side"),
}


def validate_fields(value: dict[str, Any], fields: str, required: str = "") -> None:
    unknown = sorted(set(value) - set(fields.split()))
    if unknown:
        raise ValueError(f"Unsupported fields: {', '.join(unknown)}. Check juridiq_get_record_fields.")
    missing = [name for name in required.split() if value.get(name) in (None, "", [])]
    if missing:
        raise ValueError(f"Required fields: {', '.join(missing)}.")


def query(filters: Filters, repeated: frozenset[str] = frozenset()) -> str:
    pairs = []
    for key, value in filters.items():
        if value is None or value == "":
            continue
        if key in repeated and isinstance(value, list):
            pairs.extend((key, item) for item in value)
        else:
            pairs.append((key, _value(value)))
    return f"?{urlencode(pairs)}" if pairs else ""


def read(
    api: JuridiqApi,
    resource: str,
    route: Read,
    *,
    record_id: str | None,
    filters: Filters,
    page: int,
    limit: int,
    cursor: str | None,
    offset: int,
    text_offset: int,
) -> JuridiqRead:
    detail = bool(record_id and route.detail)
    validate_fields(filters, "" if detail else route.fields, "" if detail else route.required)
    path = route.detail if detail else route.path
    if ("{id}" in path or resource == "task_board") != bool(record_id):
        raise ValueError("Supply id only for a detail or a resource that belongs to a parent record.")
    if record_id:
        path = path.format(id=_segment(record_id, "id"))
    pagination = "none" if detail else route.pagination
    if cursor and pagination != "cursor":
        raise ValueError("cursor applies only to workflow instances and bank statements.")
    if page != 1 and pagination != "page":
        raise ValueError("Use offset or cursor for this resource.")
    params = filters | dict(route.fixed)
    if route.path_filter:
        path = path.replace(
            "{filter}", _segment(read_path_value(resource, params.pop(route.path_filter)), route.path_filter)
        )
    if pagination == "page":
        params |= {"page": page, route.page_size: limit}
    elif pagination == "cursor":
        params |= {"cursor": cursor, "limit": limit}
    if resource == "people" and isinstance(params.get("document"), str):
        digits = "".join(character for character in str(params["document"]) if character.isdecimal())
        if not digits:
            raise ValueError("Supply a document containing digits.")
        params["document"] = digits
    if resource == "aging" and params.get("side") not in ("receivable", "payable"):
        raise ValueError("side must be receivable or payable.")
    if resource == "dre" and (type(params.get("month")) is not int or not 1 <= int(str(params["month"])) <= 12):
        raise ValueError("month must be an integer from 1 to 12.")
    if route.post:
        value = phase2_post(api, resource, path, filters, page, limit)
    elif resource == "office_preferences":
        office = _record(api.json("/user/me?scope=office")).get("office") or {}
        value = api.json(f"/office/{UUID(office.get('id', ''))}")
    elif resource == "person_document":
        person_id = positive_uuid(filters["personId"])
        value = _record(api.json(path))
        if value.get("id") != record_id or value.get("personId") != person_id:
            raise ValueError("Document was not found for the selected person.")
    elif resource == "task_board":
        value = api.json(path, "POST", {"boardId": record_id, "page": page, "filters": filters})
        if isinstance(value, dict) and isinstance(value.get("columns"), list):
            has_more = any(column.get("pagination", {}).get("hasMore") for column in value["columns"])
            value["totalPages"] = page + int(has_more)
    else:
        if resource == "person_documents":
            positive_uuid(filters["personId"])
        value = api.json(path + query(params, frozenset({"sources", "kinds", "variant"})))
    if resource == "subtasks":
        value = {"subtasks": _record(value).get("subtasks", [])}
    if resource == "consulting_columns" and not detail and isinstance(value, dict):
        columns = value.get("columns")
        if isinstance(columns, dict):
            value = {**value, "columns": list(columns.values())}
    if route.rows:
        if isinstance(value, list):
            value = [route.rows(row) for row in value]
        elif isinstance(value, dict) and isinstance(value.get(route.key), list):
            value = {**value, route.key: [route.rows(row) for row in value[route.key]]}
        elif detail and resource not in {"workflows", "workflow_instances"}:
            value = route.rows(value)
    value = parsers.project(route.project(value) if route.project else value)
    list_key = route.key
    if resource == "movements" and params.get("grouped") is True and isinstance(value, dict):
        list_key = "groups"
        value.pop("data", None)
    return parsers.read_result(
        value,
        list_key=None if detail or resource == "person_document" else list_key,
        page=page,
        limit=limit,
        offset=offset,
        text_offset=text_offset,
        pagination=pagination,
    )


def positive_uuid(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("Supply a UUID.")
    return str(UUID(value))


def read_path_value(resource: str, value: Any) -> str:
    if resource == "lawsuit_registration_preview":
        if isinstance(value, str) and re.fullmatch(r"\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4}", value):
            return value
        raise ValueError("Supply processNumber in formatted CNJ form.")
    if resource == "dashboard_chart" and value in (90, "90"):
        return "90"
    if resource == "general_search" and value == "lawsuits":
        return value
    if resource == "calculation_table_composition" and type(value) is int and value > 0:
        return str(value)
    raise ValueError("Supply a supported path filter value.")


INTEREST_FIELDS = {
    "interest_compound": "initialAmount interestRate monthlyContribution months",
    "interest_simple": "initialAmount interestRate monthlyContribution months",
    "interest_fixed_installment": "amount interestRate numberOfInstallments formula",
    "interest_loan": "amount installmentValue numberOfInstallments",
}
DEADLINE_FIELDS = "date days code court state matter deadline processType"


def iso_date(value: Any) -> str:
    if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
        return value
    raise ValueError("Use an ISO date (YYYY-MM-DD).")


def phase2_post(api: JuridiqApi, resource: str, path: str, filters: Filters, page: int, limit: int) -> Any:
    if resource == "generic_table":
        if filters["module"] != "task" or not isinstance(filters["title"], str):
            raise ValueError("Use module=task and a title filter.")
        body: dict[str, Any] = {
            "module": "task",
            "pagination": {"page": page, "limit": limit},
            "filters": {"title": filters["title"]},
        }
        if filters.get("genericTableId"):
            body["genericTableId"] = positive_uuid(filters["genericTableId"])
        value = _record(api.json(path, "POST", body))
        return _record(value.get("pagination")) | {
            "data": value.get("data", []),
            "ordernationColumns": value.get("ordernationColumns"),
        }
    if resource == "legal_deadline":
        iso_date(filters["date"])
        for key in DEADLINE_FIELDS.split()[1:]:
            value = filters[key]
            if type(value) is not int or not 0 <= value <= 10_000:
                raise ValueError(f"{key} must be a nonnegative integer up to 10000.")
        if not filters["days"]:
            raise ValueError("days must be positive.")
    else:
        for key, value in filters.items():
            if key == "formula":
                if value != "PRICE":
                    raise ValueError("Use formula=PRICE.")
            elif key in {"months", "numberOfInstallments"}:
                if type(value) is not int or not 1 <= value <= 600:
                    raise ValueError(f"{key} must be an integer from 1 to 600.")
            elif (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not 0 <= value <= 1_000_000_000
                or not isfinite(value)
            ):
                raise ValueError(f"{key} must be a finite nonnegative number.")
    return api.json(path, "POST", filters)


def shape(names: str = "", **children: Any) -> Callable[[Any], Any]:
    return partial(parsers.fields, names=names, **children)


def envelope(key: str, row: Callable[[Any], Any], **metadata: Any) -> Callable[[Any], Any]:
    def project(value: Any) -> Any:
        if isinstance(value, list):
            return [row(item) for item in value if isinstance(item, dict)]
        value = _record(value)
        if isinstance(value.get(key), list):
            return parsers.fields(
                value,
                "totalResults totalPages totalItems",
                **{
                    key: lambda rows: [row(item) for item in rows if isinstance(item, dict)],
                    **metadata,
                },
            )
        return row(value)

    return project


def blocks(value: Any) -> Any:
    if isinstance(value, list):
        return [blocks(row) for row in value]
    if isinstance(value, dict):
        return parsers.fields(value, "id type text", content=blocks, children=blocks)
    return value if isinstance(value, str) else None


WIKI_FILE_PATH = re.compile(r"offices/([\da-f-]{36})/wiki/([\da-f-]{36})/([^/\\\r\n]+)")


def wiki_attachment_paths(value: Any) -> dict[str, str]:
    if isinstance(value, list):
        return {key: path for item in value for key, path in wiki_attachment_paths(item).items()}
    if isinstance(value, dict):
        return {key: path for item in value.values() for key, path in wiki_attachment_paths(item).items()}
    match = WIKI_FILE_PATH.fullmatch(value) if isinstance(value, str) and len(value) <= 2000 else None
    return {match[2]: value} if match else {}


def wiki_page(value: Any) -> Any:
    if isinstance(value, list):
        return parsers.fields(value, WIKI_PAGE)
    record = _record(value)
    page = parsers.fields(record, WIKI_PAGE, content=blocks)
    if "content" in record:
        page["attachments"] = [
            {"id": key, "name": path.rsplit("/", 1)[-1]}
            for key, path in wiki_attachment_paths(record["content"]).items()
        ]
    return page


def history(value: Any) -> Any:
    item = parsers.fields(value, "id action createdAt entityId entityType")
    changes = _record(value).get("changes")
    if isinstance(changes, dict):
        item["changedFields"] = list(changes)
    return item


def comments(value: Any) -> Any:
    return parsers.fields(value, "id parentId body createdAt editedAt resolvedAt", replies=comments)


def chart(value: Any) -> Any:
    result = parsers.fields(value, "showMetrics")
    if result.get("showMetrics") is True:
        series = shape(labels=parsers.scalars, values=parsers.scalars)
        result.update(parsers.fields(value, "", lawSuitChart=series, signatureChart=series, taskFinishedChart=series))
    return result


RETROSPECTIVE = shape(
    "year clients lawSuits audiences events documents signatures",
    tasks=shape("completed activeDays onTimePercent busiestMonth peakHour", byMonth=parsers.scalars),
    agendaByMonth=parsers.scalars,
    lawSuitAreas=shape("name count"),
    team=shape("members"),
)


def rules(value: Any) -> Any:
    rule = shape("message", onlyAfter=parsers.scalars, notAfter=parsers.scalars, needsBefore=parsers.scalars)
    return {key: rule(item) for key, item in _record(value).items()}


PERSON_DOCUMENT = "id name size createdAt updatedAt"
WIKI_PAGE = "id parentId title icon position visibility version updatedAt"
FILE_SUMMARY = "id nodeId name size createdAt updatedAt"


def single(path: str, names: str = "", **children: Any) -> Read:
    return Read(path, pagination="none", project=shape(names, **children))


def preview_count(value: Any) -> Any:
    return parsers.fields(value, "filledCount")


RECORD_READS.update(
    {
        "retrospective": Read(
            "/metrics/retrospective", "year", required="year", pagination="none", project=RETROSPECTIVE
        ),
        "office_retrospective": Read(
            "/metrics/retrospective/office", "year", required="year", pagination="none", project=RETROSPECTIVE
        ),
        "report_export": Read(
            "/reports",
            "type initialDate finalDate processNumber name title partnerId startDate endDate fields",
            required="type",
            pagination="none",
        ),
        "report_status": Read("/reports/status", "job", required="job", pagination="none"),
        "person_field_usage": Read("/person-custom-fields/{id}/usage", pagination="none", project=preview_count),
        "person_history": Read("/person/{id}/history", pagination="page", project=envelope("data", history)),
        "person_documents": Read(
            "/docs", "personId", required="personId", project=envelope("data", shape(PERSON_DOCUMENT))
        ),
        "person_document": Read(
            "/docs/{id}/findOne",
            "personId",
            required="personId",
            pagination="none",
            project=shape(PERSON_DOCUMENT, data=blocks),
        ),
        "file_roots": Read("/file/folders", project=shape("label nodeId")),
        "drive_folder": Read("/file/nodes/{id}", "rootNodeId kind", required="rootNodeId", pagination="page"),
        "recent_files": Read("/file/recents", project=shape(FILE_SUMMARY, type=shape("extension formatted"))),
        "wiki_pages": Read("/wiki/pages/tree", detail="/wiki/pages/{id}", project=wiki_page),
        "wiki_page_search": Read("/wiki/search", "q", required="q", project=shape("id title icon snippet")),
        "wiki_page_comments": Read("/wiki/pages/{id}/comments", project=comments),
        "wiki_favorites": Read("/wiki/favorites", project=shape("pageId position")),
        "wiki_trash": Read("/wiki/trash", project=shape("id title icon visibility deletedAt canDelete")),
        "lawsuit_field_usage": Read("/law-suit-custom-fields/{id}/usage", pagination="none", project=preview_count),
        "linked_lawsuits": Read(
            "/lawSuit/linked/{id}", project=envelope("data", shape("id processNumber currentInstance"))
        ),
        "lawsuit_registration_preview": Read(
            "/lawSuit/cnj/{filter}",
            "processNumber",
            required="processNumber",
            path_filter="processNumber",
            pagination="none",
            project=shape("id processNumber court currentInstance isCreatedLawSuit existsInApi isSecret"),
        ),
        "publication_lawsuit_prefill": single(
            "/publication/read-movement/{id}/law-suit-prefill",
            "publicationMovementId processNumber lawSuitId court courtBranch existsInApi",
        ),
        "publication_count": single("/publication/count", "count"),
        "publication_monitors": Read(
            "/publication/settings",
            detail="/publication/settings/{id}",
            pagination="page",
            project=envelope("data", shape("id type provider", tribunalScopes=parsers.scalars)),
        ),
        "publication_tribunal_scopes": Read(
            "/publication/tribunal-scopes",
            pagination="none",
            project=lambda v: {k: item for k, item in _record(v).items() if isinstance(item, str)},
        ),
        "publication_linked_records": single(
            "/publication/{id}/linked-records", tasks=shape("id"), events=shape("id"), audiences=shape("id")
        ),
        "calendar_blocks": Read(
            "/calendar-block",
            "users",
            key="items",
            project=envelope(
                "items", shape("id kind startDate endDate startTime endTime allDay canDelete", weekdays=parsers.scalars)
            ),
        ),
        "overdue_task_counts": Read(
            "/event/overdue-count",
            "responsible dateType start end",
            required="dateType start end",
            pagination="none",
            project=shape(data=parsers.numbers),
        ),
        "legal_deadline_options": single(
            "/juridiq-calc/legal-deadlines/options",
            "lastUpdate",
            states=shape("id name"),
            matterTypes=shape("id name"),
            lawSuitTypes=shape("id name"),
            deadlines=shape("id name"),
            courts=shape("id name", courts=shape("id name")),
        ),
        "legal_deadline": Read(
            "/juridiq-calc/legal-deadlines/calculate",
            DEADLINE_FIELDS,
            required=DEADLINE_FIELDS,
            pagination="none",
            post=True,
            project=shape("finalDate"),
        ),
        "consulting_field_usage": Read(
            "/consulting-custom-fields/{id}/usage", pagination="none", project=preview_count
        ),
        "task_workflow_releases": Read(
            "/task/{id}/workflow-releases",
            project=envelope("data", shape("instanceId workflowId workflowName stepId nextStepId nextStepLabel kind")),
        ),
        "task_board_templates": Read(
            "/task-board/templates",
            key="categories",
            project=envelope(
                "categories",
                shape(
                    "id name",
                    templates=shape(
                        "id type name description",
                        boards=shape("name", columns=shape("name hexColor typeSheetStatus isDoneColumn")),
                    ),
                ),
            ),
        ),
        "workflow_templates": Read(
            "/workflow/templates",
            key="groups",
            project=envelope(
                "groups", shape("id label", templates=shape("id name description category level trigger"))
            ),
        ),
        "workflow_step_placement_rules": single("/workflow/step-placement-rules", rules=rules),
        "workflow_requests": Read(
            "/workflow/requests",
            "module instanceId",
            key="items",
            project=envelope("items", shape("id instanceId stepId module status")),
        ),
        "workflow_start_items": Read(
            "/workflow/start-items",
            "module search",
            required="module search",
            key="items",
            project=envelope("items", shape("value label")),
        ),
        "workflow_start_responsibles": Read(
            "/workflow/{id}/start-responsibles", key="items", project=envelope("items", shape("stepId userId"))
        ),
        "workflow_jurichat_status": single("/workflow/jurichat/devices", "connected"),
        "dashboard_home": single(
            "/general/home",
            "unreadPublicationsTotal consultingsTotal",
            indicators=parsers.numbers,
            attention=shape(totals=parsers.numbers),
            pendingSignaturesSummary=parsers.numbers,
            financialTransactions=shape(totals=parsers.numbers),
        ),
        "dashboard_chart": Read(
            "/general/chart/{filter}", "type", required="type", path_filter="type", pagination="none", project=chart
        ),
        "dashboard_schedule": Read(
            "/general/schedule",
            "day",
            required="day",
            key="schedule",
            project=envelope("schedule", shape("id type kind date initialHour finalHour completedAt")),
        ),
        "general_search": Read(
            "/general/search/{filter}",
            "module",
            required="module",
            path_filter="module",
            pagination="page",
            project=envelope("data", shape("id processNumber status")),
        ),
        "generic_table": Read(
            "/generic-tables",
            "module title genericTableId",
            required="module title",
            pagination="page",
            post=True,
            project=envelope(
                "data",
                shape("id title status priority initialDate finalDate"),
                ordernationColumns=lambda v: [
                    c
                    for c in parsers.scalars(v)
                    if c in ("id", "title", "status", "priority", "initialDate", "finalDate")
                ],
            ),
        ),
        "generic_table_templates": Read(
            "/generic-tables/templates",
            pagination="page",
            project=shape(
                tasks=shape("id name title"), persons=shape("id name title"), lawsuits=shape("id name title")
            ),
        ),
        "productivity_metrics": Read(
            "/metrics",
            "startDate endDate periodType dateFilterType userIds status scopeFilter boardId folderId",
            required="startDate endDate periodType dateFilterType",
            pagination="none",
            project=shape(
                data=shape(
                    "avgTaskCompletionTime totalTasks completedTasks pendingTasks overdueTasks",
                    tasksByStatus=shape("status count"),
                    tasksByPriority=shape("priority count"),
                )
            ),
        ),
        "report_presets": Read("/report-presets", "type", project=shape("id name type")),
        "audit_log": Read(
            "/audit-log",
            "entityId entityType action startDate endDate",
            pagination="page",
            project=envelope("data", shape("id entityId entityType action createdAt")),
        ),
        "notification_summary": Read(
            "/notifications/summary", "bell", pagination="none", project=shape("unread", unreadByLink=parsers.numbers)
        ),
        "notifications": Read(
            "/notifications/list",
            "bell unread orderBy",
            fixed=(("grouped", "false"),),
            pagination="page",
            project=envelope("data", shape("id createdAt event isRead"), unreadByLink=parsers.numbers),
        ),
        "integration_status": single(
            "/integrations/status", "api asaas googleCalendar jurichat", claudeMcp=shape("state lastUsedAt")
        ),
        "athena_status": single("/juridiq-ai-assistant/settings", selectedModel=shape("id label")),
        "athena_learning_status": Read(
            "/juridiq-ai-assistant/office-learning/status",
            pagination="none",
            project=lambda v: parsers.fields(_record(v), "learningEnabled hasProfile"),
        ),
        "athena_usage_summary": Read(
            "/juridiq-ai-assistant/usage/summary",
            "from to",
            pagination="none",
            project=shape(totals=shape("messages creditsCharged")),
        ),
        "office_preferences": single(
            "/office",
            "timezone taskAutoComplete archiveBlock movementAlertsMode goalMetricsDay goalMetricsWeek goalMetricsMonth",
        ),
        "office_oabs": Read("/office-oabs", project=shape("id type uf")),
        "alert_settings": single(
            "/alert-settings",
            "inAppMovements inAppPublications inAppTasks receiveAudiences "
            "receiveBirthdays receiveMovements receivePublications receiveTaskComments receiveTasks "
            "receiveWhatsapp soundMovements soundPublications soundTasks updateTransactions",
        ),
        "calculation_indices": Read(
            "/juridiq-calc/calculations/indices",
            key="indices",
            project=envelope("indices", shape("id name slug type coverageStart latestAvailable mergeable")),
        ),
        "calculation_tables": Read(
            "/juridiq-calc/calculations/tables", key="tables", project=envelope("tables", shape("id kind name slug"))
        ),
        "calculation_table_composition": Read(
            "/juridiq-calc/calculations/tables/{filter}/composition",
            "tableId",
            required="tableId",
            path_filter="tableId",
            key="segments",
            project=envelope("segments", shape("from to indexId indexName interest")),
        ),
        "calculation_history": Read(
            "/juridiq-calc/calculations/history",
            "complexity from lawSuitId name personId status to type",
            pagination="page",
            project=envelope("data", shape("id name type status createdAt updatedAt")),
        ),
    }
)

CREDIT = shape(
    "renewal planTotal used available purchasedExtra purchasedExpiresAt nextResetAt bonusAvailable bonusNextExpiresAt unlimited"
)
INTEREST_TOTALS = shape("total totalInterest totalInvested")
FINANCE_READS.update(
    {
        "transaction_import_preview": Read(
            "/financial/transactions/import/preview", "billId content", required="billId content"
        ),
        "dre_layout": Read(
            "/financial/dre-layout",
            key="lines",
            project=envelope(
                "lines",
                shape("id name kind position isBase defaultNature"),
                categories=shape("id name type nature parentId active dreLineId isSystem resolvedLineId isAutomatic"),
            ),
        ),
        "dre_template": Read(
            "/financial/dre-template",
            key="items",
            project=envelope("items", shape("systemKey name type nature parentKey status categoryId")),
        ),
        "partner_options": Read(
            "/financial/partners/options", "name", required="name", project=shape("id name status")
        ),
        "partner_metrics": Read(
            "/metrics/partners",
            "startDate endDate periodType partnerId",
            pagination="none",
            required="startDate endDate periodType",
            project=shape(
                "totalPartners linkedLawsuitsCount commissionPending", commissionPaidByMonth=shape("month label amount")
            ),
        ),
        "credits_summary": single(
            "/credits/summary",
            aiCredits=CREDIT,
            newLawsuitsMonitoringCredits=CREDIT,
            lawsuitsMonitoringCredits=CREDIT,
            calculatorCredits=CREDIT,
            publicationCredits=CREDIT,
            signaturesCredits=CREDIT,
        ),
        "fiscal_status": single("/invoices/fiscal-status", "configured"),
        "interest_compound": Read(
            "/juridiq-calc/interest/compound",
            INTEREST_FIELDS["interest_compound"],
            required=INTEREST_FIELDS["interest_compound"],
            post=True,
            pagination="none",
            project=INTEREST_TOTALS,
        ),
        "interest_simple": Read(
            "/juridiq-calc/interest/simple",
            INTEREST_FIELDS["interest_simple"],
            required=INTEREST_FIELDS["interest_simple"],
            post=True,
            pagination="none",
            project=INTEREST_TOTALS,
        ),
        "interest_fixed_installment": Read(
            "/juridiq-calc/interest/fixed-installment",
            INTEREST_FIELDS["interest_fixed_installment"],
            required=INTEREST_FIELDS["interest_fixed_installment"],
            post=True,
            pagination="none",
            project=shape(
                "formula firstInstallment lastInstallment total totalInterest", installmentValues=shape("index value")
            ),
        ),
        "interest_loan": Read(
            "/juridiq-calc/interest/loan",
            INTEREST_FIELDS["interest_loan"],
            required=INTEREST_FIELDS["interest_loan"],
            post=True,
            pagination="none",
            project=shape("monthlyInterestRateFormatted annualInterestRateFormatted totalPayment"),
        ),
    }
)
