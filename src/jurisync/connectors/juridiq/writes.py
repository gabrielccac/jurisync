"""Mapped writes, with one-record deletion checks and side effects constrained by the tool contract."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from jurisync.connectors.juridiq import parsers
from jurisync.connectors.juridiq.api import JuridiqApi, _record, _segment
from jurisync.connectors.juridiq.reads import query, validate_fields

PERSON = (
    "name personOrigin email document phone personType maritalStatus zipCode state city neighborhood streetAndNumber "
    "addressComplement clientDiscoverOffice annotation rg nationality profession birthDate isPrivate legalRepresentant "
    "tags linkedPersonIds corretor code customFields"
)
CUSTOM = "name options isRequired"
EVENT = "title date initialHour finalHour responsibleIds lawSuitId personId personIds description location tags allDay isPrivate"
AUDIENCE = (
    "title date initialHour finalHour type audienceParticipants description lawSuitId personIds audienceLink "
    "isPrivate location points audienceType calendarTemplateId tagIds"
)
SUBTASK = "title description status initialDate finalDate responsiblesId priority points"
TIMESHEET = "title status estimatedTimeMinutes hourlyRate personId lawSuitId consultingId"
WORKFLOW = "name description variant trigger triggerData content"
CONSULTING = (
    "personId subject registers lawSuitId isPrivate consultingColumnId taskIds tags responsibleIds customFields"
)
FUNNEL_COLUMN = "name index funnelId color timeLimitDays showBadgeProgress kind"
TRANSACTION = (
    "description value date competenceDate personId billId categoryId lawSuitId partnerId isPaid isRetroactive "
    "annotations partialValue interestValue paymentDate thirdPartyKind excludeFromDre allocations"
)
CATEGORY = "name color icon type nature equityKind parentId"
PARTNER = "name personType oabNumber oabState oabStatus practiceType city state observation commissionType percentage fixedValue"
PAYMENT = "value paymentDate paymentMethod observation"
BILL = "name icon isPrivate openingBalance openingDate active responsibles"


@dataclass(frozen=True)
class Mutation:
    create: str = ""
    update: str = ""
    delete: str = ""
    preview: str = ""
    fields: str = ""
    create_required: str = ""
    create_only: str = ""
    update_only: str = ""
    update_required: str = ""
    expect_field: str = "name"
    delete_key: str = ""
    delete_as_list: bool = False


def crud(
    path: str,
    fields: str,
    required: str,
    *,
    expect: str = "name",
    create_only: str = "",
    update_only: str = "",
    update_required: str = "",
    preview: str | None = None,
    delete_key: str = "",
    delete_as_list: bool = False,
    delete_path: str = "",
) -> Mutation:
    detail = path.rstrip("/") + "/{id}"
    return Mutation(
        path,
        detail,
        delete_path or (path if delete_key else detail),
        detail if preview is None else preview,
        fields,
        required,
        create_only,
        update_only,
        update_required,
        expect,
        delete_key,
        delete_as_list,
    )


MUTATIONS = {
    "person": crud("/person/", PERSON, "name"),
    "person_origin": crud("/person-origin/", "name", "name", preview="/person-origin/"),
    "person_field": crud(
        "/person-custom-fields/",
        CUSTOM + " requiredPersonOriginIds",
        "name type",
        create_only="type",
        preview="/person-custom-fields/",
    ),
    "lawsuit_field": crud(
        "/law-suit-custom-fields/",
        CUSTOM,
        "name type",
        create_only="type",
        preview="/law-suit-custom-fields/",
    ),
    "action_type": crud(
        "/typeAction/", "name actionGroupId", "name actionGroupId", delete_key="id", delete_as_list=True
    ),
    "action_group": crud("/actionGroup/", "name", "name", delete_key="id", delete_as_list=True),
    "risk_level": crud("/degree-of-risk/", "name", "name", delete_key="id", delete_as_list=True),
    "wiki_note": crud(
        "/wiki/notes/",
        "title icon markdown",
        "title markdown",
        expect="title",
        create_only="section parentId",
        update_only="version",
        update_required="version",
    ),
    "wiki_comment": Mutation(
        create="/wiki/notes/{parent}/comments",
        fields="body parentId",
        create_required="body",
    ),
    "event": Mutation(
        update="/event/{id}",
        delete="/event/",
        preview="/event/{id}",
        fields=EVENT,
        update_only="completedAt",
        expect_field="title",
        delete_key="id",
        delete_as_list=True,
    ),
    "audience": crud(
        "/audience/",
        AUDIENCE,
        "title date initialHour finalHour type audienceParticipants",
        expect="title",
        update_only="completedAt",
    ),
    "manual_movement": Mutation(
        create="/lawSuit/movements",
        update="/lawSuit/movements",
        delete="/lawSuit/movements",
        preview="/lawSuit/movements/{parent}",
        fields="content tags instance",
        create_required="content",
        update_required="content",
        expect_field="conteudo",
    ),
    "subtask": crud(
        "/task/subtasks",
        SUBTASK,
        "title status initialDate priority",
        preview="/task/{parent}",
        expect="title",
        delete_key="id",
        delete_as_list=True,
    ),
    "task_comment": crud(
        "/comment/",
        "content",
        "content",
        create_only="parentCommentId",
        preview="/comment/",
        update_required="content",
        expect="content",
    ),
    "task_card": Mutation(
        update="/task/kanban/{id}",
        fields="columnId currentIndex isSameColumnReorder",
        update_required="columnId currentIndex",
    ),
    "board_folder": Mutation(
        "/task-board/create-folder",
        "/task-board/update-folder/{id}",
        "/task-board/delete-folder/{id}",
        "/task-board/show-folder-board-column",
        "name hexColor responsiblesId",
        "name",
        update_only="isArchived",
    ),
    "board": Mutation(
        "/task-board/create-board",
        "/task-board/update-board/{id}",
        "/task-board/delete-board/{id}",
        "/task-board/show-folder-board-column",
        "name hexColor responsiblesId",
        "name folderBoardId responsiblesId",
        create_only="folderBoardId",
        update_only="folderId isArchived",
    ),
    "board_column": Mutation(
        "/task-board/create-column",
        "/task-board/update-column/{id}",
        "/task-board/delete-column/{id}",
        "/task-board/show-folder-board-column",
        "name hexColor isArchived nextColumnId isDoneColumn archivesItemsOnEntry typeSheetStatus",
        "name boardId",
        create_only="boardId",
        update_only="isLastColumn isFirstColumn",
    ),
    "timesheet": crud(
        "/time-sheet/",
        TIMESHEET,
        "module",
        expect="title",
        create_only="id module",
        update_only="cancelReason",
    ),
    "workflow": crud("/workflow/", WORKFLOW, "name trigger content", update_only="tagIds"),
    "consulting": crud(
        "/consulting/",
        CONSULTING,
        "personId subject registers",
        expect="subject",
        delete_key="id",
        update_only="isArchived currentIndex isSameColumnReorder",
    ),
    "consulting_register": crud(
        "/consulting/register",
        "content",
        "content",
        update_required="content",
        expect="content",
        preview="/consulting/{parent}",
        delete_key="id",
    ),
    "funnel": crud("/funnels/", "name", "name", create_only="columns", update_only="index"),
    "consulting_column": crud("/consulting-columns/", FUNNEL_COLUMN, "name"),
    "transaction": crud(
        "/financial/transactions",
        TRANSACTION,
        "description type value date",
        expect="description",
        create_only="type counterBillId installmentCount repetitionType repetitionTransactionType",
        delete_key="ids",
        delete_as_list=True,
    ),
    "transaction_settlement": Mutation(
        update="/financial/launchs/{id}",
        fields="isPaid partialValue paymentDate",
        update_required="isPaid",
    ),
    "payment": crud(
        "/financial/transactions/{parent}/payments",
        PAYMENT,
        "value paymentDate paymentMethod",
        expect="value",
        preview="/financial/transactions/{parent}/payments",
    ),
    "category": crud(
        "/financial/categories",
        CATEGORY,
        "name color icon type",
        update_only="active",
        update_required="name color icon type",
    ),
    "cost_center": crud(
        "/financial/cost-centers",
        "name parentId active",
        "name",
        preview="/financial/cost-centers",
    ),
    "partner": crud("/financial/partners", PARTNER, "name commissionType", update_only="status"),
    "bill": crud("/financial/bills", BILL, "name icon", update_required="name"),
}


def descendant_records(value: Any, child_keys: frozenset[str]) -> Iterable[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for key, item in value.items():
            if key in child_keys:
                yield from descendant_records(item, child_keys)
    elif isinstance(value, list):
        for item in value:
            yield from descendant_records(item, child_keys)


def _ids(resource: str, action: str, route: Mutation, record_id: str | None, parent_id: str | None) -> tuple[str, str]:
    path = {"create": route.create, "update": route.update, "delete": route.delete}[action]
    if not path:
        raise ValueError(f"{action} is unavailable for {resource}.")
    if bool(record_id) != (action != "create"):
        raise ValueError("Supply id for updates and deletes.")
    needs_parent = "{parent}" in path or (
        resource in {"manual_movement", "subtask", "task_comment", "consulting_register"}
        and (action in {"create", "delete"} or resource == "manual_movement")
    )
    if needs_parent != bool(parent_id):
        raise ValueError("Supply parentId for child resources that require it.")
    return (
        _segment(record_id, "id") if record_id else "",
        _segment(parent_id, "parentId") if parent_id else "",
    )


def _apply_defaults(
    api: JuridiqApi, resource: str, action: str, body: dict[str, Any], record_id: str, parent: str
) -> None:
    if resource == "wiki_note" and action == "create":
        body.setdefault("section", "private")
    if resource in {"event", "audience"}:
        body.update(remindClient=False, skipWorkflowTrigger=True)
        if resource == "event":
            body.update(syncJurichat=False, createMeet=False, sendUpdates="none", scope="this")
        elif action == "create":
            body["createSheet"] = False
    if resource == "manual_movement":
        body.update(lawSuitId=parent, sharedWithJurichat=False)
        if action == "update":
            movement = _preview(api, resource, MUTATIONS[resource], record_id, parent)
            body.update(movementUid=record_id, movementId=movement["id"])
            body.setdefault("instance", movement.get("instance"))
            body.setdefault("tags", movement.get("tags") or [])
    if resource == "task_comment" and action == "create":
        user = _record(api.json("/user/me?scope=user")).get("user") or {}
        if not user.get("id"):
            raise ValueError("Juridiq did not identify the current user.")
        body.update(taskId=parent, responsibleId=user["id"])
    if resource == "task_card":
        office = _record(api.get_task(record_id)).get("officeId")
        if not office:
            raise ValueError("Juridiq did not return the office of this task.")
        body["officeId"] = office
        if type(body["currentIndex"]) is not int or body["currentIndex"] < 0:
            raise ValueError("currentIndex must be a nonnegative integer.")
    if resource == "subtask" and action == "create":
        body["taskId"] = parent
    if resource == "consulting_register" and action == "create":
        body["consultingId"] = parent
    if resource == "workflow":
        if action == "update":
            workflow = _preview(api, resource, MUTATIONS[resource], record_id, parent)
            if workflow.get("isActive") is not False:
                raise ValueError("Pause this workflow in Juridiq before editing its definition.")
        body["isActive"] = False
    if resource in {"transaction", "transaction_settlement"} and action == "update":
        body["updateType"] = "only"
    if (
        resource == "transaction"
        and action == "create"
        and body["type"] == "transfer"
        and not body.get("counterBillId")
    ):
        raise ValueError("counterBillId is required for a transfer.")
    if resource == "timesheet" and action == "create":
        required = "title" if body["module"] == "GENERAL" else "id"
        validate_fields(body, TIMESHEET + " id module", required)


def mutate(
    api: JuridiqApi,
    action: Literal["create", "update"],
    resource: str,
    record_id: str | None,
    parent_id: str | None,
    payload: dict[str, Any],
) -> dict[str, Any]:
    route = MUTATIONS.get(resource)
    if route is None:
        raise ValueError("Unknown write resource. Choose an option in the tool schema.")
    record, parent = _ids(resource, action, route, record_id, parent_id)
    api.require_writes()
    if action == "create":
        validate_fields(payload, route.fields + " " + route.create_only, route.create_required)
    else:
        validate_fields(payload, route.fields + " " + route.update_only, route.update_required)
    if not payload:
        raise ValueError("Supply at least one field.")
    body = payload.copy()
    _apply_defaults(api, resource, action, body, record, parent)
    if action == "create":
        value = api._create(route.create.format(parent=parent), body, resource)
    else:
        value = api.json(route.update.format(id=record, parent=parent), "PATCH", body)
    if resource == "timesheet" and value == []:
        raise ValueError("Juridiq did not find the item for this timesheet.")
    if resource == "partner":
        value = parsers.select(value, parsers.PARTNER_FIELDS)
    return value if isinstance(value, dict) else {"result": value}


def _preview(api: JuridiqApi, resource: str, route: Mutation, record: str, parent: str) -> dict[str, Any]:
    path = route.preview.format(id=record, parent=parent)
    if resource == "task_comment":
        value = api.task_comments(parent)
        child_keys = frozenset({"data", "replies"})
    else:
        value = api.json(path)
        child_keys = frozenset({"data", "workflow", "subtasks", "registers", "taskKanbanBoards", "columns", "folders"})
    id_key = "movementUid" if resource == "manual_movement" else "id"
    for row in descendant_records(value, child_keys):
        if row.get(id_key) == record and (resource != "manual_movement" or row.get("origin") == "manual"):
            return row
    if resource.startswith("board"):
        archived = api.json("/task-board/show-archived-folder-board-column")
        for row in descendant_records(archived, child_keys | {"boards"}):
            if row.get("id") == record:
                return row
    raise ValueError("The record was not found in the selected resource.")


def confirm(record: dict[str, Any], field: str, expected: str | None, dry_run: bool) -> None:
    if not dry_run and not expected:
        raise ValueError("Use dryRun to inspect the record, then supply expect with the exact displayed value.")
    if expected is not None and (record.get(field) is None or str(record[field]) != expected):
        raise ValueError(f"The current {field} differs from expect. Preview the record again.")


def delete(
    api: JuridiqApi,
    resource: str,
    record_id: str,
    parent_id: str | None,
    expected: str | None,
    dry_run: bool,
    save_to_id: str | None,
) -> dict[str, Any]:
    route = MUTATIONS[resource]
    record, parent = _ids(resource, "delete", route, record_id, parent_id)
    if not dry_run:
        api.require_writes()
    if not dry_run and not expected:
        raise ValueError("Use dryRun or supply expect.")
    if save_to_id and (resource not in {"board", "board_folder", "board_column"} or record_id == save_to_id):
        raise ValueError("saveToId must identify a different destination of the same board resource.")
    row = _preview(api, resource, route, record, parent)
    confirm(row, route.expect_field, expected, dry_run)
    if dry_run:
        shown = parsers.select(row, frozenset({"id", "movementUid", route.expect_field}))
        return {"dryRun": True, "wouldDelete": shown, "expectField": route.expect_field}
    body = {route.delete_key: [record_id] if route.delete_as_list else record_id} if route.delete_key else None
    path = route.delete.format(id=record, parent=parent)
    if resource == "manual_movement":
        body = {"lawSuitId": parent, "movementUid": record_id}
    elif resource == "event":
        body = {"id": [record_id], "scope": "this"}
    elif resource == "transaction":
        body = {"ids": [record_id], "deleteAll": False}
    elif save_to_id:
        save_key = {"board": "saveBoardId", "board_folder": "saveFolderId", "board_column": "saveColumnId"}[resource]
        path += query({"saveItems": True, save_key: save_to_id})
    return {"id": record_id, "result": api.json(path, "DELETE", body)}
