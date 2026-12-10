"""Mapped writes, with one-record deletion checks and side effects constrained by the tool contract."""

from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from hmac import compare_digest
from json import dumps
from re import fullmatch
from typing import Any, Literal

from jurisync.connectors.juridiq import parsers
from jurisync.connectors.juridiq.api import JuridiqApi, _record, _segment
from jurisync.connectors.juridiq.reads import (
    PERSON_DOCUMENT,
    WIKI_PAGE,
    iso_date,
    positive_uuid,
    query,
    shape,
    validate_fields,
)
from jurisync.core import credentials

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
    if resource == "person_document":
        body["name"] = short_text(body["name"])
        body["personId"] = positive_uuid(body["personId"])
        _target(api, "/person/{id}", body["personId"])
    if resource == "wiki_page":
        if "title" in body:
            short_text(body["title"])
        if "content" in body and (not isinstance(body["content"], list) or len(dumps(body["content"])) > 50_000):
            raise ValueError("Supply wiki content as a block array of at most 50000 characters.")
        if action == "create":
            body["visibility"] = "private"
            body.setdefault("content", [])
            short_text(body["position"])
            if body.get("parentId") is not None:
                body["parentId"] = positive_uuid(body["parentId"])
                wiki_private(api, body["parentId"])
        elif type(body["version"]) is not int or wiki_private(api, record_id).get("version") != body["version"]:
            raise ValueError("Read the current private wiki page version before editing.")
    if resource == "wiki_favorite":
        short_text(body["position"])
        if action == "create":
            body["pageId"] = positive_uuid(body["pageId"])
            _target(api, "/wiki/pages/{id}", body["pageId"])
    if resource == "calendar_block":
        _calendar_block(body)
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
    *,
    dry_run: bool = False,
    expected: str | None = None,
) -> dict[str, Any]:
    route = MUTATIONS.get(resource)
    if route is None:
        raise ValueError("Unknown write resource. Choose an option in the tool schema.")
    api.require_writes()
    if action == "create":
        validate_fields(payload, route.fields + " " + route.create_only, route.create_required)
    else:
        validate_fields(payload, route.fields + " " + route.update_only, route.update_required)
    if resource in CONFIRMED_CHANGES and action == "update":
        if parent_id or bool(record_id) == (resource in BATCH_ID_IN_PAYLOAD):
            raise ValueError("Supply the explicit target IDs in the fields for this resource.")
        record = positive_uuid(record_id) if record_id else ""
        handler = _batch if resource in BATCH_CHANGES else _wiki_change if resource in WIKI_CHANGES else _finance_change
        return handler(api, resource, record, deepcopy(payload), expected, dry_run)
    if dry_run or expected is not None:
        raise ValueError("dryRun and expect apply to resources that require confirmation.")
    record, parent = _ids(resource, action, route, record_id, parent_id)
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
    if resource in PHASE2_RESULTS:
        value = PHASE2_RESULTS[resource](_record(value))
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
    if resource == "calendar_block":
        value = _record(api.json("/calendar-block"))
        row = next(
            (item for item in value.get("items", []) if item.get("id") == record and item.get("canDelete") is True),
            None,
        )
        if row is None:
            raise ValueError("Juridiq did not confirm permission to remove the calendar block.")
    elif resource == "wiki_page":
        row = _wiki_trash_page(api, record)
        preview = approval(resource, record, row, expected, dry_run)
        if preview is not None:
            return preview
        return {"id": record, **parsers.fields(_record(api.json(route.delete.format(id=record), "DELETE")), "count")}
    elif resource == "wiki_favorite":
        favorites = api.json("/wiki/favorites")
        row = (
            next((item for item in favorites if isinstance(item, dict) and item.get("pageId") == record), None)
            if isinstance(favorites, list)
            else None
        )
        if row is None:
            raise ValueError("The page is not in your favorites.")
    else:
        row = _preview(api, resource, route, record, parent)
    confirm(row, route.expect_field, expected, dry_run)
    if dry_run:
        shown = (
            PHASE2_RESULTS[resource](row)
            if resource in PHASE2_RESULTS
            else parsers.select(row, frozenset({"id", "movementUid", route.expect_field}))
        )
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


def explicit_ids(value: Any, *, maximum: int = 50) -> list[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= maximum:
        raise ValueError(f"Supply 1 to {maximum} explicit IDs.")
    ids = [positive_uuid(item) for item in value]
    if len(set(ids)) != len(ids):
        raise ValueError("The IDs must be unique.")
    return ids


def approval(resource: str, payload: Any, affected: Any, expected: str | None, dry_run: bool) -> dict[str, Any] | None:
    digest = sha256(
        dumps([credentials.tenant(), resource, payload, affected], sort_keys=True, allow_nan=False).encode()
    ).hexdigest()
    if dry_run:
        return {"dryRun": True, "affected": affected, "expect": digest}
    if not expected or not fullmatch(r"[0-9a-f]{64}", expected) or not compare_digest(digest, expected):
        raise ValueError("Run dryRun and supply its expect value for these exact records and changes.")
    return None


def _target(api: JuridiqApi, path: str, record_id: str) -> dict[str, Any]:
    row = _record(api.json(path.format(id=record_id)))
    if row.get("id") != record_id:
        raise ValueError("Juridiq did not confirm the selected record.")
    return row


def _status(row: dict[str, Any]) -> dict[str, Any]:
    return parsers.fields(row, "id name title processNumber status isArchived updatedAt createdAt")


def _batch(
    api: JuridiqApi, resource: str, record: str, body: dict[str, Any], expected: str | None, dry_run: bool
) -> dict[str, Any]:
    route = MUTATIONS[resource]
    ids = explicit_ids(body["ids"]) if "ids" in body else [record]
    path = route.update.format(id=record)
    method = "PATCH"
    request: dict[str, Any] | list[dict[str, Any]] = body
    if resource in {"person_batch_tags", "person_unify"}:
        if resource == "person_unify":
            if record in ids:
                raise ValueError("The primary person cannot be a duplicate.")
            ids = [record, *ids]
        rows = [_target(api, "/person/{id}", item) for item in ids]
        affected = [_status(row) for row in rows]
        if resource == "person_unify":
            origins = [
                row.get("personOriginId")
                or _record(row.get("personOrigin")).get("id")
                or (row.get("personOrigin") if isinstance(row.get("personOrigin"), str) else None)
                for row in rows
            ]
            if not origins[0] or any(origin != origins[0] for origin in origins):
                raise ValueError("The people must have the same confirmed origin.")
            body = {"primaryPersonId": record, "duplicatePersonIds": ids[1:]}
            method = "POST"
        else:
            body = {"ids": ids, "tags": explicit_ids(body["tags"])}
    elif resource == "lawsuit_unlink":
        linked = _record(api.json(f"/lawSuit/linked/{record}")).get("data", [])
        current = {item["id"]: item for item in linked if isinstance(item, dict) and "id" in item}
        if record in ids or not set(ids) <= current.keys():
            raise ValueError("Every ID must be a linked lawsuit.")
        affected = [_status(current[item]) for item in ids]
        body = {"linkedLawSuitId": ids}
    elif resource in {"lawsuit_batch_archive", "task_batch_archive", "timesheet_cancel"}:
        preview_path = {
            "lawsuit_batch_archive": "/lawSuit/{id}",
            "task_batch_archive": "/task/{id}",
            "timesheet_cancel": "/time-sheet/{id}",
        }[resource]
        rows = [_target(api, preview_path, item) for item in ids]
        affected = [_status(row) for row in rows]
        if resource == "lawsuit_batch_archive":
            if body["status"] not in ("active", "archived"):
                raise ValueError("Use status active or archived.")
            request = [{"id": item, "status": body["status"]} for item in ids]
        elif resource == "task_batch_archive":
            if type(body["isArchived"]) is not bool:
                raise ValueError("isArchived must be boolean.")
            request = [{"id": item, "isArchived": body["isArchived"]} for item in ids]
        else:
            if any(row.get("status") != "PENDING" for row in rows):
                raise ValueError("Every selected timesheet must be pending.")
            body = {**body, "ids": ids}
            if "cancelReason" in body:
                short_text(body["cancelReason"], 500)
    elif resource == "task_reorder_subtasks":
        ordered = explicit_ids(body["subtaskIds"])
        current = subtask_order(api, record)
        if len(current) != len(ordered) or set(current) != set(ordered):
            raise ValueError("Supply every current subtask ID once.")
        affected = {"id": record, "subtaskIds": current}
        body = {"taskId": record, "subtaskIds": ordered}
    else:
        if resource == "movement_handled" and type(body["isHandled"]) is not bool:
            raise ValueError("isHandled must be boolean.")
        page = body.pop("page", 1)
        if type(page) is not int or not 1 <= page <= 10000:
            raise ValueError("Use a positive movements page number.")
        listing = _record(api.json("/movements/" + query({"page": page, "limit": 100}))).get("data", [])
        by_id = {item.get("id"): item for item in listing if isinstance(item, dict)}
        if not set(ids) <= by_id.keys():
            raise ValueError("Juridiq did not confirm the selected IDs on that feed page.")
        affected = [parsers.fields(by_id[item], "id isHandled createdAt kind") for item in ids]
        if resource == "movements_handled":
            body = {"ids": ids}
    request = request if isinstance(request, list) else body
    preview = approval(resource, request, affected, expected, dry_run)
    if preview is not None:
        return preview
    value = _record(api.json(path, method, request))
    if resource == "task_reorder_subtasks":
        return {"id": record, "subtaskIds": subtask_order(api, record)}
    if resource == "lawsuit_unlink":
        return {
            "id": record,
            "linkedLawsuitIds": [
                item["id"]
                for item in _record(api.json(f"/lawSuit/linked/{record}")).get("data", [])
                if isinstance(item, dict) and "id" in item
            ],
        }
    if resource in {"lawsuit_batch_archive", "timesheet_cancel"}:
        confirmed = [_status(_target(api, preview_path, item)) for item in ids]
        return {"affected": confirmed, **parsers.fields(value, "cancelled")}
    return {
        "ids": ids,
        **parsers.fields(
            value, "updated updatedCount cancelled status primaryPersonId duplicates", processedIds=parsers.scalars
        ),
    }


def subtask_order(api: JuridiqApi, record: str) -> list[str]:
    return [positive_uuid(row.get("id")) for row in _target(api, "/task/{id}", record).get("subtasks", [])]


def money(value: Any) -> Decimal:
    if type(value) not in (int, float, str):
        raise ValueError("Supply a positive amount in reais with at most two decimal places.")
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Supply a valid amount in reais.") from None
    if not amount.is_finite() or not 0 < amount <= 1_000_000_000 or amount != amount.quantize(Decimal(".01")):
        raise ValueError("Supply a positive amount in reais with at most two decimal places.")
    return amount


def _finance_change(
    api: JuridiqApi, resource: str, record: str, body: dict[str, Any], expected: str | None, dry_run: bool
) -> dict[str, Any]:
    path = MUTATIONS[resource].update.format(id=record)
    row = _target(api, "/financial/transactions/{id}", record)
    if row.get("isPaid") is not False or row.get("isLocked") or row.get("type") == "transfer":
        raise ValueError("Use an unlocked unpaid income or expense.")
    affected = parsers.fields(row, "id value date type billId categoryId schedulingId updatedAt isPaid")
    if resource == "transaction_split":
        if row.get("schedulingId") or row.get("splitGroupId") or (row.get("totalInstallments") or 1) > 1:
            raise ValueError("Use a standalone transaction.")
        parts = body["parts"]
        if not isinstance(parts, list) or not 2 <= len(parts) <= 25:
            raise ValueError("Supply 2 to 25 parts.")
        total = Decimal(0)
        for part in parts:
            if not isinstance(part, dict):
                raise ValueError("Each part must be an object.")
            validate_fields(part, "amount categoryId thirdPartyKind description excludeFromDre", "amount")
            total += money(part["amount"])
            part["amount"] = float(money(part["amount"]))
            if part.get("categoryId") is not None:
                part["categoryId"] = positive_uuid(part["categoryId"])
            for field in ("description", "thirdPartyKind"):
                if part.get(field) is not None:
                    short_text(part[field], 255)
            if "excludeFromDre" in part and type(part["excludeFromDre"]) is not bool:
                raise ValueError("excludeFromDre must be boolean.")
        if total != money(row.get("value")):
            raise ValueError("The parts must sum to the current transaction value.")
        method = "POST"
    else:
        series = _record(api.json(f"/financial/transactions/{record}/installments"))
        installments = series.get("installments")
        if not row.get("schedulingId") or not isinstance(installments, list) or not 2 <= len(installments) <= 100:
            raise ValueError("A confirmed installment series is required.")
        if (
            series.get("schedulingId") != row["schedulingId"]
            or series.get("paidCount") != 0
            or any(item.get("isPaid") is not False for item in installments)
        ):
            raise ValueError("All installments must belong to the unpaid series.")
        affected = parsers.fields(
            series, "schedulingId totalValue installmentCount", installments=shape("id value date isPaid")
        )
        body["totalValue"] = float(money(body["totalValue"]))
        method = "PATCH"
    preview = approval(resource, body, affected, expected, dry_run)
    if preview is not None:
        return preview
    return parsers.fields(
        _record(api.json(path, method, body)),
        "splitGroupId schedulingId totalValue installmentCount",
        transactions=shape("id value categoryId excludeFromDre"),
        installments=shape("id value date installmentNumber isPaid"),
    )


def short_text(value: Any, maximum: int = 255) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"Supply text between 1 and {maximum} characters.")
    return value


def wiki_private(api: JuridiqApi, record_id: str) -> dict[str, Any]:
    row = _target(api, "/wiki/pages/{id}", record_id)
    if row.get("visibility") != "private":
        raise ValueError("Use a private wiki page.")
    return row


def _wiki_tree(api: JuridiqApi, record: str) -> list[dict[str, Any]]:
    rows = api.json("/wiki/pages/tree")
    if not isinstance(rows, list):
        raise ValueError("Juridiq did not return the wiki tree.")
    pending, seen, affected = [record], set(), []
    while pending:
        node_id = pending.pop(0)
        if node_id in seen or len(seen) >= 100:
            raise ValueError("The wiki subtree must contain at most 100 distinct pages.")
        seen.add(node_id)
        row = next((row for row in rows if isinstance(row, dict) and row.get("id") == node_id), {})
        if row.get("visibility") != "private":
            raise ValueError("Use a private wiki subtree.")
        affected.append(parsers.fields(row, WIKI_PAGE))
        pending.extend(item["id"] for item in rows if isinstance(item, dict) and item.get("parentId") == node_id)
    return affected


def _wiki_change(
    api: JuridiqApi, resource: str, record: str, body: dict[str, Any], expected: str | None, dry_run: bool
) -> dict[str, Any]:
    if resource == "wiki_page_restore":
        affected = [_wiki_trash_page(api, record)]
    else:
        affected = _wiki_tree(api, record)
    if resource == "wiki_page_move":
        parent_id = positive_uuid(body["parentId"])
        if parent_id in {item["id"] for item in affected}:
            raise ValueError("The destination cannot belong to the source subtree.")
        affected.append({"destination": parsers.fields(wiki_private(api, parent_id), WIKI_PAGE)})
        body = {"parentId": parent_id, "position": short_text(body["position"])}
    elif resource == "wiki_page_duplicate":
        body = {"target": "private", "position": short_text(body["position"])}
    preview = approval(resource, body, affected, expected, dry_run)
    if preview is not None:
        return preview
    response = api._create(MUTATIONS[resource].update.format(id=record), body, resource)
    return parsers.fields(_record(response), "id count sharedCount")


def _wiki_trash_page(api: JuridiqApi, record: str) -> dict[str, Any]:
    rows = api.json("/wiki/trash")
    if isinstance(rows, list):
        for row in rows:
            if (
                isinstance(row, dict)
                and row.get("id") == record
                and row.get("visibility") == "private"
                and row.get("canDelete") is True
            ):
                return parsers.fields(row, "id title visibility deletedAt canDelete")
    raise ValueError("Juridiq did not confirm permission for the private trash entry.")


def _calendar_block(body: dict[str, Any]) -> None:
    kind = body["kind"]
    if type(body["allDay"]) is not bool or kind not in {"date", "weekly"}:
        raise ValueError("Supply allDay boolean and kind date or weekly.")
    if kind == "date":
        start = iso_date(body.get("startDate"))
        if "weekdays" in body or ("endDate" in body and iso_date(body["endDate"]) < start):
            raise ValueError("Supply an ordered date range without weekdays.")
    else:
        days = body.get("weekdays")
        if not isinstance(days, list) or not days or any(type(day) is not int or not 0 <= day <= 6 for day in days):
            raise ValueError("Supply weekdays from 0 to 6.")
        if "startDate" in body or "endDate" in body:
            raise ValueError("Use weekdays for a weekly block.")
    if body["allDay"]:
        if "startTime" in body or "endTime" in body:
            raise ValueError("Omit times for an all-day block.")
    else:
        start, end = short_text(body.get("startTime"), 5), short_text(body.get("endTime"), 5)
        if (
            not all(isinstance(value, str) and fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value) for value in (start, end))
            or start >= end
        ):
            raise ValueError("Supply ordered startTime and endTime in HH:mm format.")
    if "reason" in body:
        short_text(body["reason"], 500)
    body["scope"] = "me"


BATCH_CHANGES = {
    "person_batch_tags": Mutation(update="/person/batch-update", fields="ids tags", update_required="ids tags"),
    "person_unify": Mutation(update="/person/unify-persons", fields="ids", update_required="ids"),
    "lawsuit_batch_archive": Mutation(
        update="/lawSuit/batch-update", fields="ids status", update_required="ids status"
    ),
    "lawsuit_unlink": Mutation(update="/lawSuit/linked/{id}", fields="ids", update_required="ids"),
    "movement_handled": Mutation(
        update="/movements/read-movement/{id}", fields="isHandled page", update_required="isHandled"
    ),
    "movements_handled": Mutation(update="/movements/read-movements-many", fields="ids page", update_required="ids"),
    "task_batch_archive": Mutation(
        update="/task/batch-update", fields="ids isArchived", update_required="ids isArchived"
    ),
    "task_reorder_subtasks": Mutation(
        update="/task/subtasks/reorder", fields="subtaskIds", update_required="subtaskIds"
    ),
    "timesheet_cancel": Mutation(update="/time-sheet/cancel", fields="ids cancelReason", update_required="ids"),
}
WIKI_CHANGES = {
    "wiki_page_move": Mutation(
        update="/wiki/pages/{id}/move", fields="parentId position", update_required="parentId position"
    ),
    "wiki_page_duplicate": Mutation(update="/wiki/pages/{id}/duplicate", fields="position", update_required="position"),
    "wiki_page_trash": Mutation(update="/wiki/pages/{id}/trash"),
    "wiki_page_restore": Mutation(update="/wiki/pages/{id}/restore"),
}
FINANCE_CHANGES = {
    "transaction_split": Mutation(update="/financial/transactions/{id}/split", fields="parts", update_required="parts"),
    "transaction_redistribute": Mutation(
        update="/financial/transactions/{id}/redistribute", fields="totalValue", update_required="totalValue"
    ),
}
CONFIRMED_CHANGES = BATCH_CHANGES | WIKI_CHANGES | FINANCE_CHANGES
BATCH_ID_IN_PAYLOAD = {
    "person_batch_tags",
    "lawsuit_batch_archive",
    "movements_handled",
    "task_batch_archive",
    "timesheet_cancel",
}

MUTATIONS.update(
    CONFIRMED_CHANGES
    | {
        "person_document": Mutation(create="/docs/create", fields="name personId", create_required="name personId"),
        "wiki_page": Mutation(
            create="/wiki/pages",
            update="/wiki/pages/{id}",
            delete="/wiki/pages/{id}",
            fields="title icon content",
            create_only="parentId position",
            create_required="title position",
            update_only="version",
            update_required="version",
            expect_field="title",
        ),
        "wiki_favorite": Mutation(
            create="/wiki/favorites",
            update="/wiki/favorites/{id}",
            delete="/wiki/favorites/{id}",
            fields="position",
            create_only="pageId",
            create_required="pageId position",
            update_required="position",
            expect_field="pageId",
        ),
        "calendar_block": Mutation(
            create="/calendar-block",
            delete="/calendar-block/{id}",
            expect_field="id",
            fields="kind startDate endDate allDay startTime endTime weekdays reason",
            create_required="kind allDay",
        ),
    }
)

PHASE2_RESULTS = {
    "person_document": shape(PERSON_DOCUMENT),
    "wiki_page": shape(WIKI_PAGE),
    "wiki_favorite": shape("pageId position"),
    "calendar_block": shape("id kind startDate endDate startTime endTime allDay canDelete", weekdays=parsers.scalars),
}
