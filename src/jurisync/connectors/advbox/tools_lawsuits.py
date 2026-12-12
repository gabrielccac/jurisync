"""ADVBOX customers, lawsuits, movement history and record updates."""

# Pydantic validates these list defaults into fresh lists for each MCP call.
# ruff: noqa: B006

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from jurisync.connectors.advbox.lawsuit_parsers import compact_lawsuit_report
from jurisync.connectors.advbox.toolkit import (
    Date,
    Id,
    Ids,
    MaxText,
    Offset,
    OptionalDate,
    Page,
    PageSize,
    Search,
    StageId,
    SubStageId,
    WriteDryRun,
    _cut,
    _cut_note,
    _sliced,
    _slim,
    _within_budget,
    advbox_date,
    call,
    write,
)
from jurisync.core import responses
from jurisync.core.errors import InputError
from jurisync.core.mcp import (
    DESTRUCTIVE,
    READ_ONLY,
    REPLACE,
    WRITE,
    WRITE_IDEMPOTENT,
    tool_error,
)

LawsuitCaptured = Literal[
    "all",
    "actived",
    "month",
    "weekly",
    "today",
    "no_update",
    "no_update_30",
    "no_update_45",
    "no_update_90",
    "closures",
]


class CustomerFields(BaseModel):
    """Customer fields (people). Omitted = unchanged; '' clears a text. Dates ISO."""

    model_config = ConfigDict(extra="forbid", json_schema_extra=_slim)
    name: Annotated[str, Field(max_length=120)] | None = None
    identification: Annotated[str, Field(max_length=18, description="CPF or CNPJ, any punctuation.")] | None = None
    personType: Literal["fisica", "juridica"] | None = None
    country: Annotated[str, Field(max_length=60, description="Name as ADVBOX lists it, e.g. 'BRASIL'.")] | None = None
    document: Annotated[str, Field(max_length=40, description="RG.")] | None = None
    birthdate: Annotated[OptionalDate, Field(description="YYYY-MM-DD.")] | None = None
    maritalStatusId: (
        Annotated[
            str,
            Field(
                pattern=r"^\d*$",
                description="1 casado, 2 solteiro, 3 divorciado, 4 separado, 5 viúvo, 6 união estável.",
            ),
        ]
        | None
    ) = None
    occupation: Annotated[str, Field(max_length=100)] | None = None
    gender: Literal["F", "M", ""] | None = None
    nationality: Annotated[str, Field(max_length=100)] | None = None
    cellphone: Annotated[str, Field(max_length=20)] | None = None
    phone: Annotated[str, Field(max_length=20)] | None = None
    email: Annotated[str, Field(max_length=80)] | None = None
    postalCode: Annotated[str, Field(max_length=9)] | None = None
    state: Annotated[str, Field(max_length=60)] | None = None
    city: Annotated[str, Field(max_length=60)] | None = None
    street: Annotated[str, Field(max_length=255)] | None = None
    region: Annotated[str, Field(max_length=60, description="Bairro.")] | None = None
    pis: Annotated[str, Field(max_length=14)] | None = None
    ctps: Annotated[str, Field(max_length=40)] | None = None
    cid: Annotated[str, Field(max_length=20)] | None = None
    mother: Annotated[str, Field(max_length=120)] | None = None
    notes: Annotated[str, Field(max_length=5000)] | None = None
    originId: Annotated[str, Field(pattern=r"^\d+$", description="advbox_get_settings(table='origins').")] | None = None


class LawsuitFields(BaseModel):
    """Lawsuit fields. Omitted = unchanged; '' clears a date or the CNJ. Dates ISO; ids from advbox_get_settings."""

    model_config = ConfigDict(extra="forbid", json_schema_extra=_slim)
    responsibleId: Annotated[int, Field(gt=0, description="advbox_list_members.")] | None = None
    groupId: Annotated[int, Field(gt=0, description="Action group; goes with actionTypeId.")] | None = None
    actionTypeId: Annotated[int, Field(gt=0, description="Type of the group (table 'lawsuit_types').")] | None = None
    processNumber: (
        Annotated[
            str, Field(pattern=r"^(\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4})?$", description="Real CNJ, with punctuation.")
        ]
        | None
    ) = None
    protocolNumber: Annotated[str, Field(max_length=60)] | None = None
    originatingProcess: Annotated[str, Field(pattern=r"^(\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4})?$")] | None = None
    folder: Annotated[str, Field(max_length=30)] | None = None
    date: Annotated[OptionalDate, Field(description="Data do requerimento.")] | None = None
    feesExpec: Annotated[str, Field(pattern=r"^(\d{1,12}([.,]\d{1,2})?)?$", description="Valor da causa.")] | None = (
        None
    )
    feesMoney: (
        Annotated[str, Field(pattern=r"^(\d{1,12}([.,]\d{1,2})?)?$", description="Valor dos honorários.")] | None
    ) = None
    feesPercentage: Annotated[str, Field(pattern=r"^\d{0,3}$")] | None = None
    contingency: Literal["PROVÁVEL/CHANCE ALTA", "POSSÍVEL/TALVEZ", "REMOTA/DIFÍCIL", ""] | None = None
    courtId: Annotated[int, Field(gt=0, description="Table 'courts'.")] | None = None
    systemId: Annotated[int, Field(gt=0, description="Table 'systems'.")] | None = None
    notes: Annotated[str, Field(max_length=10000)] | None = None
    closureDate: OptionalDate | None = None
    finalJudgmentDate: OptionalDate | None = None
    archivingDate: OptionalDate | None = None


def _fields(model):
    """The fields a caller set (explicit ``None`` and omitted ones both mean "leave")."""
    return {key: value for key, value in model.model_dump(exclude_unset=True).items() if value is not None}


def _table_answer(result, page, page_size):
    """A server-paged table (customers, lawsuits) as the list envelope, keeping the keys it always had."""
    shown, cut = _within_budget(result["records"])
    total = result["total"]
    more = None if cut or page * page_size >= total else {"page": page + 1}
    extra: dict[str, object] = {"truncated": {"shown": len(shown), "total": len(result["records"])}} if cut else {}
    if cut:
        extra["note"] = f"The page was cut to fit the answer: ask for pageSize {len(shown)} or less."
    return responses.listing(
        shown,
        key="records",
        total=total,
        more=more,
        filteredTotal=result["filteredTotal"],
        totalPages=result["totalPages"],
        page=page,
        pageSize=page_size,
        **extra,
    )


def _task_status(item):
    """``pending`` or ``completed`` for a task of the history; the edited and deleted versions the tab also lists are
    neither (they are the trail of a task that was replaced or removed)."""
    if item["state"] != "current":
        return item["state"]
    return "completed" if item["completed"] else "pending"


def register_reads(server, client):
    @server.tool(
        name="advbox_list_customers",
        title="List ADVBOX customers",
        description="Search and page customers (people). kind narrows: opposite parties, with/without active processes, birthdays of today or of the current month (ADVBOX has no other month). archived lists the archived. Cost: pageSize rows per call. Answer: name, phone, city/state, createdAt, customerId; for CPF, address, e-mail use advbox_get_customer. "
        + responses.ENVELOPE
        + " Read-only.",
        annotations=READ_ONLY,
    )
    def list_customers(
        page: Page = 1,
        pageSize: PageSize = 50,
        search: Annotated[str, Field(max_length=255, description="Name or CPF/CNPJ; empty = no filter.")] = "",
        kind: Literal["customers", "opposite", "active_processes", "inactive_processes", "birthdays", "birthdays_month"]
        | None = None,
        state: Annotated[str, Field(max_length=2, description="UF, e.g. 'SP'.")] = "",
        city: Annotated[str, Field(max_length=60)] = "",
        originIds: Ids = [],
        archived: bool = False,
        dateFrom: Annotated[OptionalDate, Field(description="Registered from; empty = none.")] = "",
        dateUntil: Annotated[OptionalDate, Field(description="Registered until; empty = none.")] = "",
    ) -> dict[str, Any]:
        filters = {
            "type": kind,
            "state": state,
            "city": city,
            "customer_origin_id": originIds or None,
            "archive": archived,
        }
        result = call(
            lambda: client.list_customers(
                page=page,
                pageSize=pageSize,
                search=search,
                dateFrom=advbox_date(dateFrom),
                dateUntil=advbox_date(dateUntil),
                filters=filters,
            )
        )
        return _table_answer(result, page, pageSize)

    @server.tool(
        name="advbox_get_customer",
        title="Get ADVBOX customer",
        description="One customer by id (customerId from advbox_list_customers): registration data, origin, contact, address, representative, and its lawsuits (lawsuitId, action type, number). CPF comes masked. Read-only.",
        annotations=READ_ONLY,
    )
    def get_customer(customerId: Id, includeLawsuits: bool = True) -> dict[str, Any]:
        answer = call(lambda: client.get_customer(customerId, with_lawsuits=includeLawsuits))
        lawsuits = answer["lawsuits"]
        if lawsuits is not None:
            shown = responses.slice_budget(lawsuits, reserve=len(responses.compact(answer["customer"])))
            answer = {**answer, "lawsuits": shown, **_cut_note(shown, lawsuits)}
        return {"success": True, **answer}

    @server.tool(
        name="advbox_list_lawsuits",
        title="List ADVBOX lawsuits",
        description="Search and page lawsuits. Filters (ids from advbox_get_settings): captured (court movements: today, weekly, month, no_update_30/45/90, closures), customerId, groups, lawsuitTypes, stages (Fase), subStages (Etapa), courts, responsible (one id), contingency, archived. Cost: pageSize rows. Answer: parties, actionType, processNumber, createdAt, lastMovement, movementDate, lawsuitId. For one lawsuit's fields use advbox_get_lawsuit. "
        + responses.ENVELOPE
        + " Read-only.",
        annotations=READ_ONLY,
    )
    def list_lawsuits(
        page: Page = 1,
        pageSize: PageSize = 50,
        search: Search = "",
        sortBy: Annotated[
            Literal["parties", "type", "created", "movement"],
            Field(description="'created' recommended."),
        ] = "parties",
        sortDir: Literal["asc", "desc"] = "asc",
        dateFrom: Annotated[
            OptionalDate,
            Field(description="Created from; empty = none."),
        ] = "",
        dateUntil: Annotated[OptionalDate, Field(description="Created until; empty = none.")] = "",
        captured: Annotated[LawsuitCaptured, Field(description="Court-movement preset; 'all' = no filter.")] = "all",
        customerId: Annotated[str, Field(pattern=r"^\d*$")] = "",
        customerType: Literal["PF", "PJ", ""] = "",
        groups: Ids = [],
        lawsuitTypes: Ids = [],
        stages: Ids = [],
        subStages: Ids = [],
        courts: Ids = [],
        responsible: Annotated[int, Field(ge=0, description="One user id (ADVBOX takes one); 0 = anyone.")] = 0,
        contingency: Literal["PROVÁVEL/CHANCE ALTA", "POSSÍVEL/TALVEZ", "REMOTA/DIFÍCIL", ""] = "",
        archived: bool = False,
    ) -> dict[str, Any]:
        sort = {"parties": 0, "type": 1, "created": 3, "movement": 5}[sortBy]
        filters = {
            "captured": captured,
            "customer": customerId,
            "customer_type": customerType,
            "groups_id": groups or None,
            "type_lawsuits_id": lawsuitTypes or None,
            "steps_id": stages or None,
            "stages_id": subStages or None,
            "courts_id": courts or None,
            "users_id": [responsible] if responsible else None,
            "contingency": contingency,
            "archive": archived,
        }
        result = call(
            lambda: client.list_lawsuits(
                page=page,
                pageSize=pageSize,
                search=search,
                sortColumn=sort,
                sortDir=sortDir,
                dateFrom=advbox_date(dateFrom),
                dateUntil=advbox_date(dateUntil),
                filters=filters,
            )
        )
        return _table_answer(result, page, pageSize)

    @server.tool(
        name="advbox_get_lawsuit",
        title="Get ADVBOX lawsuit",
        description="One lawsuit by lawsuitId: number, protocol, folder, action group/type, stage and sub-stage, responsible, court, values, contingency, dates, parties and notes. feesExpec is the valor da causa. Read-only; for tasks and intimações use advbox_get_lawsuit_report or advbox_get_lawsuit_history.",
        annotations=READ_ONLY,
    )
    def get_lawsuit(lawsuitId: Id) -> dict[str, Any]:
        return {"success": True, "lawsuit": call(lambda: client.get_lawsuit(lawsuitId))}

    @server.tool(
        name="advbox_list_movements",
        title="List ADVBOX lawsuit movements",
        description="Movements (andamentos) of one lawsuit, newest first: court movements and the manual ones typed in ADVBOX (movementId, deletable). origin filters. Cost: reads the whole list; offset pages it. Answer: date, text, origin. "
        + responses.ENVELOPE
        + " "
        + responses.DATES
        + " Read-only.",
        annotations=READ_ONLY,
    )
    def list_movements(
        lawsuitId: Id,
        origin: Literal["all", "court", "manual"] = "all",
        offset: Offset = 0,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        maxTextChars: MaxText = 1500,
    ) -> dict[str, Any]:
        movements = call(lambda: client.list_movements(lawsuitId, origin=None if origin == "all" else origin))
        items = [{**item, "text": _cut(item["text"], maxTextChars)} for item in movements]
        return _sliced(items, key="movements", offset=offset, limit=limit, lawsuitId=lawsuitId)

    @server.tool(
        name="advbox_list_last_movements",
        title="List ADVBOX last movements",
        description="The latest movement of each lawsuit, most recent first (where something just happened or nothing for long). captured: today, weekly, month (court movements), no_update_30/45/90 (nothing since), closures. dateFrom/dateTo only cut the page that came back. Cost: pageSize lawsuits. Answer: lawsuitId, processNumber, parties, date, text. "
        + responses.ENVELOPE
        + " Read-only.",
        annotations=READ_ONLY,
    )
    def list_last_movements(
        captured: LawsuitCaptured = "month",
        search: Search = "",
        dateFrom: OptionalDate = "",
        dateTo: OptionalDate = "",
        page: Page = 1,
        pageSize: PageSize = 50,
        maxTextChars: MaxText = 600,
    ) -> dict[str, Any]:
        result = call(
            lambda: client.last_movements(
                captured=captured, dateFrom=dateFrom, dateTo=dateTo, page=page, pageSize=pageSize, search=search
            )
        )
        records = [{**item, "text": _cut(item["text"], maxTextChars)} for item in result["records"]]
        shown = responses.slice_budget(records)
        more = {"page": page + 1} if len(shown) == len(records) and page * pageSize < result["total"] else None
        extra = {"scanned": result["scanned"], "page": page, "pageSize": pageSize, **_cut_note(shown, records)}
        return {"success": True, **responses.listing(shown, key="records", total=result["total"], more=more, **extra)}

    @server.tool(
        name="advbox_get_lawsuit_history",
        title="Get ADVBOX lawsuit history",
        description="History tab of a lawsuit, newest first: tasks (postId, done or pending, responsible), stage changes, intimações with text, financial entries, registration. kinds and status filter; full=true reads all tasks (default the first ~50). Cost: one read, offset pages it. Answer: kind, title, text, date. "
        + responses.ENVELOPE
        + " "
        + responses.DATES
        + " Read-only.",
        annotations=READ_ONLY,
    )
    def get_lawsuit_history(
        lawsuitId: Id,
        kinds: list[Literal["task", "stage", "publication", "transaction", "registered"]] | None = None,
        status: Annotated[Literal["all", "pending", "completed"], Field(description="Tasks only.")] = "all",
        full: bool = False,
        offset: Offset = 0,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        maxTextChars: MaxText = 1500,
    ) -> dict[str, Any]:
        timeline, more_tasks = call(lambda: client.lawsuit_history(lawsuitId, full=full))
        wanted = [
            item
            for item in timeline
            if (not kinds or item["kind"] in kinds)
            and (status == "all" or item["kind"] != "task" or _task_status(item) == status)
        ]
        items = [{**item, "text": _cut(item["text"], maxTextChars)} for item in wanted]
        extra = (
            {"moreTasks": True, "note": "ADVBOX showed only the first tasks; pass full=true to read all."}
            if more_tasks
            else {}
        )
        return _sliced(items, key="items", offset=offset, limit=limit, lawsuitId=lawsuitId, **extra)


def register_partners(server, client):
    @server.tool(
        name="advbox_list_lawsuit_partners",
        title="List ADVBOX lawsuit partners",
        description="External partners (PARCEIRO) of one lawsuit, also selectable as task responsibles. Read-only.",
        annotations=READ_ONLY,
    )
    def list_lawsuit_partners(lawsuitId: Id) -> dict[str, Any]:
        return {"result": call(lambda: client.list_lawsuit_partners(lawsuitId))}


def register_report(server, client):
    @server.tool(
        name="advbox_get_lawsuit_report",
        title="Get ADVBOX lawsuit report",
        description="Lawsuit report: phase, court, action type, responsible, intimações with full text, task/movement history. To fit output limits use taskSearch (e.g. a DJEN id, to check whether it was handled), maxTasks, maxNotices, maxTextChars; the compact block reports totals before cutting. Read-only.",
        annotations=READ_ONLY,
    )
    def lawsuit_report(
        lawsuitId: Id,
        includeMovements: bool = True,
        includePublications: bool = True,
        includeTasks: bool = True,
        includeTransactions: bool = True,
        taskSearch: Annotated[
            str,
            Field(max_length=255, description="Keep only tasks containing this text."),
        ] = "",
        maxTasks: Annotated[int, Field(ge=0, le=500, description="0 = default cap.")] = 0,
        maxNotices: Annotated[int, Field(ge=0, le=100, description="0 = default cap.")] = 0,
        maxTextChars: Annotated[int, Field(ge=0, le=20000, description="Max chars per text; 0 = no cut.")] = 0,
    ) -> dict[str, Any]:
        return call(
            lambda: compact_lawsuit_report(
                client.lawsuit_report(
                    lawsuitId,
                    movements=includeMovements,
                    publications=includePublications,
                    tasks=includeTasks,
                    transactions=includeTransactions,
                ),
                task_search=taskSearch,
                max_tasks=maxTasks,
                max_notices=maxNotices,
                max_text=maxTextChars,
            )
        )


def register_writes(server, client):
    @server.tool(
        name="advbox_update_lawsuit_stage",
        title="Change ADVBOX lawsuit stage",
        description="Move a lawsuit to another stage (Fase; ids from advbox_list_task_filters stages) and sub-stage (Etapa); nothing else changes. Unknown ids are refused before sending. Returns previous and new stage: call with previous to undo. Confirmed by re-reading the lawsuit, otherwise fails saying NOT confirmed. dryRun also returns the stage's subStageOptions. Writes are enabled by default and disabled by ADVBOX_ALLOW_WRITES=false.",
        annotations=REPLACE,
    )
    def update_lawsuit_stage(
        lawsuitId: Id,
        stageId: StageId,
        subStageId: SubStageId = "",
        dryRun: Annotated[bool, Field(description="Return the plan without sending. Use first.")] = False,
    ) -> dict[str, Any]:
        return write(lambda: client.update_lawsuit_stage(lawsuitId, stageId, subStageId, dry_run=dryRun), dryRun)

    @server.tool(
        name="advbox_create_customer",
        title="Create ADVBOX customer",
        description="Create a customer (person). name and originId (advbox_get_settings 'origins') are required; fields adds the rest. A CPF/CNPJ that already exists is refused with the existing customerId. Not idempotent: ADVBOX has no key, so search (advbox_list_customers) before creating and after an unconfirmed error. Answer: the new customer. Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=WRITE,
    )
    def create_customer(
        name: Annotated[str, Field(min_length=1, max_length=120)],
        originId: Annotated[str, Field(pattern=r"^\d+$")],
        fields: CustomerFields | None = None,
        dryRun: WriteDryRun = False,
    ) -> dict[str, Any]:
        extra = _fields(fields) if fields else {}
        if "name" in extra or "originId" in extra:
            raise tool_error("ADVBOX", InputError("pass name and originId as arguments, not inside fields"))
        values = {**extra, "name": name, "originId": originId}
        return {"success": True, **write(lambda: client.create_customer(values, dry_run=dryRun), dryRun)}

    @server.tool(
        name="advbox_update_customer",
        title="Update ADVBOX customer",
        description="Change fields of a customer: only the fields passed change ('' clears a text); the whole form is saved like the screen and read back to confirm. Changing identification checks no other customer has it. Use dryRun first. Answer: changed field names and the customer. Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=DESTRUCTIVE,
    )
    def update_customer(customerId: Id, changes: CustomerFields, dryRun: WriteDryRun = False) -> dict[str, Any]:
        values = _fields(changes)
        return {"success": True, **write(lambda: client.update_customer(customerId, values, dry_run=dryRun), dryRun)}

    @server.tool(
        name="advbox_create_lawsuit",
        title="Create ADVBOX lawsuit",
        description="Create a lawsuit for one or more customers (customerIds). Needs groupId + actionTypeId (table 'lawsuit_types'), stageId (Fase) and subStageId (Etapa; one that starts no workflow, else refused). fields adds number (real CNJ; a duplicate is refused), folder, values, responsible. Not idempotent: search the customer's lawsuits after an unconfirmed error. Answer: the new lawsuit read back. Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=WRITE,
    )
    def create_lawsuit(
        customerIds: Annotated[
            list[Annotated[int, Field(gt=0)]],
            Field(min_length=1, max_length=10, description="Customers (advbox_list_customers)."),
        ],
        groupId: Annotated[int, Field(gt=0)],
        actionTypeId: Annotated[int, Field(gt=0)],
        stageId: Annotated[int, Field(gt=0, description="Fase (advbox_list_task_filters stages).")],
        subStageId: Annotated[int, Field(gt=0, description="Etapa of that stage (table 'stages').")],
        fields: LawsuitFields | None = None,
        contraryIds: Annotated[
            list[Annotated[int, Field(gt=0)]], Field(max_length=10, description="Opposing parties.")
        ] = [],
        dryRun: WriteDryRun = False,
    ) -> dict[str, Any]:
        extra = _fields(fields) if fields else {}
        if {"groupId", "actionTypeId"} & extra.keys():
            raise tool_error("ADVBOX", InputError("pass groupId and actionTypeId as arguments, not inside fields"))
        values = {**extra, "groupId": groupId, "actionTypeId": actionTypeId}
        return {
            "success": True,
            **write(
                lambda: client.create_lawsuit(
                    values,
                    customerIds,
                    stage_id=stageId,
                    sub_stage_id=subStageId,
                    contrary_ids=contraryIds,
                    dry_run=dryRun,
                ),
                dryRun,
            ),
        }

    @server.tool(
        name="advbox_update_lawsuit",
        title="Update ADVBOX lawsuit",
        description="Change fields of a lawsuit (only those passed; '' clears a date or the CNJ; groupId and actionTypeId go together) and/or its parties: customerIds (clients) and contraryIds (opposing parties) each replace the whole list, people must be active; omit to keep. Saved like the screen and read back; the partner sharing is never touched. Stage: advbox_update_lawsuit_stage. Use dryRun first. Answer: changed, lawsuit. Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=DESTRUCTIVE,
    )
    def update_lawsuit(
        lawsuitId: Id,
        changes: LawsuitFields | None = None,
        customerIds: Annotated[list[Annotated[int, Field(gt=0)]], Field(min_length=1, max_length=10)] | None = None,
        contraryIds: Annotated[list[Annotated[int, Field(gt=0)]], Field(max_length=10)] | None = None,
        dryRun: WriteDryRun = False,
    ) -> dict[str, Any]:
        values = _fields(changes) if changes else {}
        return {
            "success": True,
            **write(
                lambda: client.update_lawsuit(
                    lawsuitId, values, customer_ids=customerIds, contrary_ids=contraryIds, dry_run=dryRun
                ),
                dryRun,
            ),
        }

    @server.tool(
        name="advbox_create_movement",
        title="Create ADVBOX lawsuit movement",
        description="Register a manual movement (andamento) on a lawsuit: date and text (10 to 2000 characters). The same text on the same day is returned as duplicate=true instead of created. Confirmed by listing the movements again; answer carries its movementId (deletable with advbox_delete_movement). Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=WRITE_IDEMPOTENT,
    )
    def create_movement(
        lawsuitId: Id,
        date: Date,
        text: Annotated[str, Field(min_length=10, max_length=2000)],
        dryRun: WriteDryRun = False,
    ) -> dict[str, Any]:
        return {"success": True, **write(lambda: client.create_movement(lawsuitId, date, text, dry_run=dryRun), dryRun)}

    @server.tool(
        name="advbox_delete_movement",
        title="Delete ADVBOX lawsuit movement",
        description="Delete one MANUAL movement of a lawsuit (movementId from advbox_list_movements; court movements cannot be deleted). Permanent: confirm with the user first. Confirmed by listing again. Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=DESTRUCTIVE,
    )
    def delete_movement(lawsuitId: Id, movementId: Id, dryRun: WriteDryRun = False) -> dict[str, Any]:
        return {"success": True, **write(lambda: client.delete_movement(lawsuitId, movementId, dry_run=dryRun), dryRun)}
