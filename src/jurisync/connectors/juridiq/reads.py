"""Allowlisted Juridiq reads using the application's bearer session."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlencode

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
    if resource == "task_board":
        value = api.json(path, "POST", {"boardId": record_id, "page": page, "filters": filters})
        if isinstance(value, dict) and isinstance(value.get("columns"), list):
            has_more = any(column.get("pagination", {}).get("hasMore") for column in value["columns"])
            value["totalPages"] = page + int(has_more)
    else:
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
    value = parsers.project(value)
    list_key = route.key
    if resource == "movements" and params.get("grouped") is True and isinstance(value, dict):
        list_key = "groups"
        value.pop("data", None)
    return parsers.read_result(
        value,
        list_key=None if detail else list_key,
        page=page,
        limit=limit,
        offset=offset,
        text_offset=text_offset,
        pagination=pagination,
    )
