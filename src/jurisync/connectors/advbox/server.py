"""ADVBOX MCP server: customers, lawsuits, activities, files, and guarded task writes."""

import base64
import binascii
import json
import mimetypes
from typing import Annotated, Any, Literal

import anyio.to_thread
from mcp.server.elicitation import AcceptedElicitation
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, ContentBlock, TextContent, Tool
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from jurisync.connectors.advbox import tools_files, tools_records, tools_reports, tools_tasks, tools_templates
from jurisync.connectors.advbox.client import AdvboxClient
from jurisync.connectors.advbox.documents import UPLOAD_EXTENSIONS, AdvboxDocuments, check_upload_names
from jurisync.connectors.advbox.parsers import compact_lawsuit_report
from jurisync.connectors.advbox.session import (
    VERIFICATION_TRIES,
    AdvboxDeviceVerification,
    CodeRefused,
    pending_verification,
)
from jurisync.connectors.advbox.toolkit import (  # noqa: F401 - re-exported: tests and tool modules use these names
    Date,
    DryRun,
    ExpectComments,
    FilterUserIds,
    Hour,
    Id,
    Ids,
    MaxText,
    Money,
    Offset,
    OptionalDate,
    Page,
    PageSize,
    Search,
    UserIds,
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
from jurisync.core import calls, credentials, names, responses, upload_links
from jurisync.core.documents_dir import resolve_saved_document
from jurisync.core.errors import InputError
from jurisync.core.mcp import (
    DESTRUCTIVE,
    READ_ONLY,
    REPLACE,
    WRITE,
    WRITE_IDEMPOTENT,
    JurisyncServer,
    serve,
    tool_error,
    tool_errors,
)
from jurisync.core.tenant_local import TenantLocal
from jurisync.customers import load_env_file
from jurisync.registry import CONNECTORS

# One client (cookie session, CSRF token, rate-limit cooldown) per office; a local install has a single one.
client = TenantLocal(AdvboxClient, close=lambda value: value.close())
# The file tools reach the session through the tenant's current client on every call, so they follow a client that
# was replaced after a credential change instead of keeping the previous account's session.
documents = AdvboxDocuments(client)


class DeviceCode(BaseModel):
    codigo: Annotated[
        str,
        Field(min_length=1, max_length=32, title="Código", description="Código de verificação enviado pelo ADVBOX."),
    ]


def _device_check(error):
    while error is not None and not isinstance(error, AdvboxDeviceVerification):
        error = error.__cause__
    return error


def _can_elicit(context):
    try:
        capabilities = context.session.client_capabilities
    except (AttributeError, ValueError):  # no request behind the context
        return False
    return bool(capabilities and capabilities.elicitation)


async def elicit_device_code(context, sent_to):
    """Ask the user for ADVBOX's device code in the client's own input and send it; the verification result, or None
    when the user declined or the client cannot ask (the agent then uses advbox_verify_device)."""
    if context is None or not _can_elicit(context):
        return None
    session = client.session
    message = (
        f"O ADVBOX pediu a verificação deste dispositivo e enviou um código para {sent_to}. Digite o código recebido."
    )
    for _ in range(VERIFICATION_TRIES):
        try:
            answer = await context.elicit(message, DeviceCode)
        except (MCPError, ValueError):
            return None
        if not isinstance(answer, AcceptedElicitation):
            return None
        with tool_errors("ADVBOX"):
            try:
                return await anyio.to_thread.run_sync(session.verify_device, answer.data.codigo)
            except CodeRefused as refused:
                message = (
                    f"O ADVBOX recusou o código ({refused.left} tentativa(s) restante(s)). "
                    f"Confira o código enviado para {sent_to} e digite de novo."
                )
    return None


def _drop_titles(schema):
    """The schema without the ``title`` pydantic derives from each argument name ("Customerid"): noise that every
    tool would repeat. A property that is itself called ``title`` is kept."""
    if isinstance(schema, dict):
        return {key: _drop_titles(value) for key, value in schema.items() if key != "title" or isinstance(value, dict)}
    if isinstance(schema, list):
        return [_drop_titles(item) for item in schema]
    return schema


def _without_titles(tool):
    return tool.model_copy(update={"input_schema": _drop_titles(tool.input_schema)})


class AdvboxServer(JurisyncServer):
    """When a call stops on ADVBOX's device verification, asks the user for the code (MCP elicitation) and repeats the
    call with the new session. Writes are never repeated: the agent calls them again."""

    async def list_tools(self) -> list[Tool]:
        tools = [_without_titles(tool) for tool in await super().list_tools()]
        connector = CONNECTORS["advbox"]
        if connector.writes_allowed():
            return tools
        return [tool for tool in tools if tool.name not in connector.write_tools]

    async def call_tool(self, name, arguments, context=None):
        name = names.canonical(name)
        with calls.bound():
            return await self._call_with_verification(name, arguments, context)

    async def _call_with_verification(self, name, arguments, context):
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as error:
            check = _device_check(error)
            if check is None or name == "advbox_verify_device" or not await elicit_device_code(context, check.sent_to):
                raise
        if name in CONNECTORS["advbox"].write_tools:
            raise tool_error(
                "ADVBOX",
                InputError(
                    f"ADVBOX verified this device; {name} was not repeated",
                    code="device_verified",
                    retryable=True,
                    next_step="chame a mesma escrita de novo; a verificação já foi feita.",
                ),
            )
        return await super().call_tool(name, arguments, context)


def _text(value):
    return TextContent(type="text", text=value)


MAX_UPLOAD_FILES = 10


class Attachment(BaseModel):
    filename: Annotated[str, Field(min_length=1, max_length=255)]
    contentBase64: Annotated[str, Field(min_length=1)]
    contentType: Annotated[str, Field(max_length=127)] = "application/pdf"


MAX_ATTACHMENTS = 5
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
ATTACHMENT_SUFFIXES = {".pdf", ".png", ".jpg", ".jpeg", ".mp3", ".txt"}
# A customer's cloud takes every type ADVBOX's upload accepts (office documents, images, audio, video, zip, msg).
UPLOAD_SUFFIXES = UPLOAD_EXTENSIONS


def _saved_names(value):
    """The names alone, when the agent passes the upload's whole answer (``{"savedAs": [...]}``), also inside a list."""
    if isinstance(value, dict) and "savedAs" in value:
        return _saved_names(value["savedAs"])
    if isinstance(value, list):
        names = []
        for item in value:
            found = _saved_names(item)
            names.extend(found if isinstance(found, list) else [found])
        return names
    return value


SavedNames = Annotated[list[Annotated[str, Field(min_length=1, max_length=128)]], BeforeValidator(_saved_names)]


def _saved_document(name):
    """The saved file, or an error that says how to send one: the agent often passes a name or path of the user's
    computer, which a hosted server cannot read."""
    try:
        return resolve_saved_document(name)
    except (FileNotFoundError, ValueError):
        raise InputError(
            f"No saved document named {name}",
            next_step=(
                "o servidor não lê o computador do usuário. Gere advbox_upload_link, envie você mesmo o arquivo completo por ele (curl) e "
                "use o nome devolvido em savedAs. Não envie só um trecho."
                if credentials.tenant()
                else "use o nome devolvido em savedAs por uma ferramenta que salvou o arquivo, sem pasta."
            ),
        ) from None


def _saved_files(names, suffixes=ATTACHMENT_SUFFIXES):
    """Read files that another tool saved in the shared documents folder (confined to that folder)."""
    files = []
    for name in names:
        path = _saved_document(name)
        if path.suffix.lower() not in suffixes:
            raise ValueError(f"Attachment {name} is not a supported type ({', '.join(sorted(suffixes))})")
        data = path.read_bytes()
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"Attachment {name} is larger than {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB")
        files.append(
            {
                "filename": path.name,
                "bytes": data,
                "contentType": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            }
        )
    return files


def _load_attachments(attachments, names, per):
    """Inline base64 attachments plus files saved in the shared documents folder, at most MAX_ATTACHMENTS."""
    if len(attachments) + len(names) > MAX_ATTACHMENTS:
        raise ValueError(f"At most {MAX_ATTACHMENTS} attachments per {per}")
    try:
        files = [
            {
                "filename": item.filename,
                "bytes": base64.b64decode(item.contentBase64, validate=True),
                "contentType": item.contentType,
            }
            for item in attachments
        ]
    except binascii.Error:
        raise tool_error("ADVBOX", InputError("attachment content is not valid base64")) from None
    return files + _saved_files(names)


FolderPath = Annotated[
    str,
    Field(
        max_length=255,
        pattern=r"^[^\\\x00-\x1f]*$",
        description="Customer folder path as advbox_list_files lists it; empty = root.",
    ),
]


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
StageId = Annotated[
    str,
    Field(
        pattern=r"^\d+$",
        description="Stage id (Fase) from advbox_list_task_filters stages, e.g. '3'.",
    ),
]
SubStageId = Annotated[
    str,
    Field(
        pattern=r"^\d*$",
        description="Sub-stage (Etapa) from a dryRun's subStageOptions. Empty: first of a new stage, else current.",
    ),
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


def create_server(*, hosted: bool = False):
    server = AdvboxServer("advbox")

    @server.tool(
        name="advbox_get_session",
        title="Ensure ADVBOX session",
        description="Authenticate headlessly with the configured trusted device and return the e-mail of the ADVBOX account in use. Read-only.",
        annotations=READ_ONLY,
    )
    def ensure_session() -> dict[str, Any]:
        return call(client.ensure_session)

    @server.tool(
        name="advbox_verify_device",
        title="Verify ADVBOX device",
        description="When a call says ADVBOX sent a device code, ask the user and pass it (3 attempts). newDevice=true only if a call says the account has no verified device, or the user says the stored one stopped working, and the user agrees to receive a code; then pass it. Changes the account's trusted devices; no write grant needed.",
        annotations=WRITE,
    )
    async def verify_device(
        code: Annotated[
            str,
            Field(max_length=32, description="Code ADVBOX sent; empty with newDevice=true."),
        ] = "",
        newDevice: Annotated[bool, Field(description="Only with the user's agreement: ADVBOX e-mails a code.")] = False,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        session = client.session
        with tool_errors("ADVBOX"):
            pending = pending_verification()
            if pending is None and not newDevice:
                return {"verified": False, "message": "Nothing to verify: ADVBOX has not asked to verify this device."}
            if pending is None:
                try:
                    return await anyio.to_thread.run_sync(session.start_new_device)
                except AdvboxDeviceVerification as check:
                    return await elicit_device_code(ctx, check.sent_to) or {"verified": False, "message": str(check)}
            if not code.strip():
                result = await elicit_device_code(ctx, pending.sent_to)
                if result is None:
                    raise ValueError(f"Pass the code ADVBOX sent to {pending.sent_to}")
                return result
            return await anyio.to_thread.run_sync(session.verify_device, code)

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
        description="One customer by id (customerId from advbox_list_customers): registration data, origin, contact, address, representative, and its lawsuits (lawsuitId, action type, number). Read-only.",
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

    @server.tool(
        name="advbox_list_agenda",
        title="List ADVBOX agenda",
        description="Agenda: tasks and appointments between start and end (at most 62 days, whole office unless responsible), by appointment date or fatal deadline (column); completed=true lists the done ones. includeOverdue adds the logged-in user's overdue count. Cost: reads the window; offset pages it. Answer: postId, start, deadline, task, processNumber, status (pending/completed/overdue), users with important/urgent. "
        + responses.ENVELOPE
        + " "
        + responses.DATES
        + " Read-only.",
        annotations=READ_ONLY,
    )
    def list_agenda(
        start: Date,
        end: Date,
        responsible: Annotated[int, Field(ge=0, description="One user id (advbox_list_members); 0 = everyone.")] = 0,
        column: Literal["start", "date_deadline"] = "start",
        completed: bool = False,
        includeOverdue: bool = False,
        offset: Offset = 0,
        limit: Annotated[int, Field(ge=1, le=200)] = 100,
    ) -> dict[str, Any]:
        result = call(
            lambda: client.list_agenda(
                start,
                end,
                user=responsible or "",
                column=column,
                completed=completed,
                include_overdue=includeOverdue,
            )
        )
        extra = {"overdueCount": result["overdueCount"]} if "overdueCount" in result else {}
        return _sliced(result["events"], key="events", offset=offset, limit=limit, start=start, end=end, **extra)

    @server.tool(
        name="advbox_get_settings",
        title="Get ADVBOX office settings",
        description="One of the office's lists with ids, for the other tools: origins, task_types, stages (sub-stages/Etapas), lawsuit_types (with group), groups, users, partners, workflows, squads (Times), courts, systems, and financial (accounts with creditCard/asaas flags, cost centers, departments, expense and revenue categories). search filters by name; archived lists the archived (origins, stages, lawsuit_types, groups, workflows, squads). Cost: pageSize rows (financial: whole). "
        + responses.ENVELOPE
        + " Read-only.",
        annotations=READ_ONLY,
    )
    def get_settings(
        table: Literal[
            "origins",
            "task_types",
            "stages",
            "lawsuit_types",
            "groups",
            "users",
            "partners",
            "workflows",
            "squads",
            "courts",
            "systems",
            "financial",
        ],  # fmt: skip
        search: Annotated[str, Field(max_length=60, description="Name contains; empty = all.")] = "",
        page: Page = 1,
        pageSize: Annotated[int, Field(ge=1, le=100)] = 100,
        archived: bool = False,
    ) -> dict[str, Any]:
        result = call(
            lambda: client.get_settings(table, page=page, pageSize=pageSize, search=search, archived=archived)
        )
        if table == "financial":
            return {"success": True, "table": table, **result}
        shown = responses.slice_budget(result["records"])
        more = (
            {"page": page + 1} if len(shown) == len(result["records"]) and page * pageSize < result["total"] else None
        )
        cut = _cut_note(shown, result["records"])
        return {
            "success": True,
            **responses.listing(
                shown, key="records", total=result["total"], more=more, table=table, page=page, pageSize=pageSize, **cut
            ),
        }

    @server.tool(
        name="advbox_get_transaction",
        title="Get ADVBOX financial entry",
        description="One financial entry (lançamento) by id: type, account, cost center, category, customer/lawsuit ids, description, amount, due and payment dates, competence. ADVBOX gives no general listing to this user; a 404 may also mean no financial permission. Read-only.",
        annotations=READ_ONLY,
    )
    def get_transaction(transactionId: Id) -> dict[str, Any]:
        return {"success": True, "transaction": call(lambda: client.get_transaction(transactionId))}

    @server.tool(
        name="advbox_search_tasks",
        title="Search ADVBOX tasks",
        description="Search tasks (Tarefas) by text and/or filters (ids from advbox_list_task_filters). search matches title, comment, customer, process number (CNJ, NB, atoms like 'ABRIR INTIMAÇÃO'). Without responsible, a text search covers every member, a listing without text only you. Completed tasks need dateFrom and dateTo; column picks which date they bound. Filters matching thousands of tasks are refused. Returns compact tasks (important/urgent/viewed only for your own), total and hasMore. Read-only.",
        annotations=READ_ONLY,
    )
    def search_tasks(
        search: Search = "",
        completed: Annotated[
            Literal["pendentes", "concluidas"],
            Field(description="'concluidas' needs dateFrom/dateTo."),
        ] = "pendentes",
        responsible: FilterUserIds = None,
        allResponsibles: Annotated[
            bool | None,
            Field(description="true: every member; false: only you."),
        ] = None,
        dateFrom: Annotated[Date | None, Field(description="Range start, on the date chosen by column.")] = None,
        dateTo: Annotated[Date | None, Field(description="Range end, on the date chosen by column.")] = None,
        column: Annotated[
            Literal["start", "date_deadline", "created_at", "completed"],
            Field(
                description="Date the range filters: appointment, fatal deadline, creation, completion (completed only)."
            ),
        ] = "start",
        taskType: Annotated[
            str,
            Field(
                pattern=r"^(\d+|publications|schedule)?$",
                description="taskTypes id; empty = all.",
            ),
        ] = "",
        stage: Annotated[str, Field(pattern=r"^\d*$", description="Empty = all.")] = "",
        groups: list[Annotated[int, Field(gt=0)]] | None = None,
        lawsuitTypes: list[Annotated[int, Field(gt=0)]] | None = None,
        priorities: list[Literal["normal", "urgente", "importante"]] | None = None,
        page: Page = 1,
        pageSize: PageSize = 25,
        detailChars: Annotated[int, Field(ge=0, le=5000, description="Max chars of each detail; 0 removes it.")] = 400,
    ) -> dict[str, Any]:
        return call(
            lambda: client.search_tasks(
                search,
                completed=completed,
                responsible=responsible,
                allResponsibles=allResponsibles,
                dateFrom=advbox_date(dateFrom) or "",
                dateTo=advbox_date(dateTo) or "",
                taskType=taskType,
                stage=stage,
                groups=groups or (),
                lawsuitTypes=lawsuitTypes or (),
                priorities=priorities or (),
                page=page,
                pageSize=pageSize,
                detailChars=detailChars,
                column=column,
            )
        )

    @server.tool(
        name="advbox_list_task_filters",
        title="List ADVBOX task filter options",
        description="Filter options ({id, label}) for advbox_search_tasks: taskTypes, stages, groups, lawsuitTypes, situations, priorities. Read-only.",
        annotations=READ_ONLY,
    )
    def task_filters() -> dict[str, Any]:
        return call(client.task_filters)

    @server.tool(
        name="advbox_list_publicacoes",
        title="List ADVBOX publications (intimações)",
        description="Intimações received by the office, with postId and status. Give period or dateFrom+dateTo (ADVBOX lists only the last 31 days; older ones: advbox_get_lawsuit_report); page while hasMore. Text: advbox_get_activity(postId). Fails if the account lacks the Intimações module. Read-only.",
        annotations=READ_ONLY,
    )
    def list_publications(
        period: Annotated[
            Literal["today", "3d", "7d", "30d"] | None,
            Field(description="Window ending today; or use dateFrom/dateTo."),
        ] = None,
        dateFrom: Date | None = None,
        dateTo: Date | None = None,
        tribunal: Annotated[str, Field(max_length=40, description="Court acronym, e.g. 'TRF5'; empty = all.")] = "",
        processNumber: Annotated[
            str,
            Field(
                pattern=r"^(\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4})?$",
                description="Exact CNJ with punctuation.",
            ),
        ] = "",
        responsible: Annotated[
            int | None,
            Field(gt=0, description="One user ID from advbox_list_members (a number, not a list)."),
        ] = None,
        page: Page = 1,
        pageSize: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> dict[str, Any]:
        return call(
            lambda: client.list_publications(
                period=period,
                dateFrom=advbox_date(dateFrom) or "",
                dateTo=advbox_date(dateTo) or "",
                tribunal=tribunal,
                processNumber=processNumber,
                responsibleId=responsible or "",
                page=page,
                pageSize=pageSize,
            )
        )

    @server.tool(
        name="advbox_list_members",
        title="List ADVBOX members",
        description="Collaborators and sector groups (with member ids) usable as task responsibles. Read-only.",
        annotations=READ_ONLY,
    )
    def list_members() -> dict[str, Any]:
        return call(client.list_members)

    @server.tool(
        name="advbox_list_lawsuit_partners",
        title="List ADVBOX lawsuit partners",
        description="External partners (PARCEIRO) of one lawsuit, also selectable as task responsibles. Read-only.",
        annotations=READ_ONLY,
    )
    def list_lawsuit_partners(lawsuitId: Id) -> dict[str, Any]:
        return {"result": call(lambda: client.list_lawsuit_partners(lawsuitId))}

    @server.tool(
        name="advbox_list_workflow_tasks",
        title="Get ADVBOX workflow steps",
        description="Ordered steps of a workflow template (task ids, default responsibles) for advbox_create_task. Read-only.",
        annotations=READ_ONLY,
    )
    def workflow_tasks(workflowId: Id) -> dict[str, Any]:
        return call(lambda: client.workflow_steps(workflowId))

    @server.tool(
        name="advbox_get_activity",
        title="Get ADVBOX activity details",
        description="Details of one activity (Atividade) by postId. For an intimação: title (court and organ) and description with the full text. Does not mark it viewed. Read-only.",
        annotations=READ_ONLY,
    )
    def activity_details(postId: Id, maxTextChars: MaxText = 20000) -> dict[str, Any]:
        details = call(lambda: client.activity_details(postId))
        text = details["description"]
        if maxTextChars and len(text) > maxTextChars:
            details = {
                **details,
                "description": text[:maxTextChars],
                "truncated": {"shown": maxTextChars, "total": len(text)},
            }
        return details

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

    @server.tool(
        name="advbox_list_files",
        title="List ADVBOX customer files",
        description="Folders (with zipUrl) and files (with url, fileId, size) of a customer; files are customer-scoped. search finds a file by name in every folder; save one with advbox_download_file. Read-only.",
        annotations=READ_ONLY,
    )
    def list_files(
        customerId: Id,
        folder: Annotated[
            str,
            Field(max_length=255, description="Subfolder path as listed; empty = root."),
        ] = "",
        search: Annotated[str, Field(max_length=100, description="File name text, across all folders.")] = "",
    ) -> dict[str, Any]:
        return call(lambda: documents.list_customer_files(customerId, folder, search))

    @server.tool(
        name="advbox_download_file",
        title="Download ADVBOX file",
        description="Save a file (url) or folder zip (zipUrl) from advbox_list_files as a new local file (never overwrites); PDFs return text.",
        annotations=WRITE,
    )
    def download_file(
        url: Annotated[
            str,
            Field(
                min_length=1,
                max_length=2048,
                description="URL from advbox_list_files.",
            ),
        ],
        filename: Annotated[
            str | None,
            Field(min_length=1, max_length=255, description="Save-as name; default from the URL."),
        ] = None,
    ) -> CallToolResult:
        metadata = call(lambda: documents.download_file(url, filename=filename))
        markdown = metadata.pop("markdown", None)
        structured = {**metadata, "textReturned": bool(markdown)}
        content: list[ContentBlock] = [_text(json.dumps(structured, ensure_ascii=False, indent=2))]
        if markdown:
            content.append(_text(f"Extracted PDF Markdown:\n\n{markdown}"))
        return CallToolResult(content=content, structured_content=structured)

    @server.tool(
        name="advbox_download_folder",
        title="Download and parse ADVBOX folder",
        description="Download and parse up to maxFiles of a customer folder and subfolders: PDF text per file, totals, truncation flag.",
        annotations=WRITE,
    )
    def download_folder(
        customerId: Id,
        folder: Annotated[str, Field(min_length=1, max_length=255, description="Folder path from advbox_list_files.")],
        maxFiles: Annotated[int, Field(ge=1, le=100)] = 50,
        ocr: Annotated[bool, Field(description="OCR scanned PDFs (slower).")] = True,
    ) -> CallToolResult:
        result = call(lambda: documents.download_folder(customerId, folder, max_files=maxFiles, ocr=ocr))
        files = result.pop("files")
        structured = {**result, "filesParsed": sum(1 for file in files if file.get("markdown"))}
        content: list[ContentBlock] = [_text(json.dumps(structured, ensure_ascii=False, indent=2))]
        content += [_text(f"--- {file['name']} ---\n\n{file['markdown']}") for file in files if file.get("markdown")]
        return CallToolResult(content=content, structured_content=structured)

    @server.tool(
        name="advbox_save_folder",
        title="Save an ADVBOX folder into the shared documents folder",
        description="Copy a customer folder (with subfolders), unparsed, into a shared-documents subfolder (e.g. for filing_prepare). Never overwrites (repeated names get a suffix); refused names are adjusted and reported with renamedFrom.",
        annotations=WRITE,
    )
    def save_folder(
        customerId: Id,
        folder: Annotated[str, Field(min_length=1, max_length=255, description="Folder path from advbox_list_files.")],
        into: Annotated[
            str,
            Field(
                pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
                description="Shared-documents subfolder, e.g. the filing runId.",
            ),
        ],
        maxFiles: Annotated[int, Field(ge=1, le=100)] = 50,
    ) -> dict[str, Any]:
        return call(lambda: documents.save_folder(customerId, folder, into, max_files=maxFiles))

    @server.tool(
        name="advbox_create_folder",
        title="Create ADVBOX customer folder",
        description="Create a flat (one level) folder in a customer's files. Idempotent: an existing same-name folder is returned with existing=true. If creation is unconfirmed the error says it MAY exist. Writes are enabled by default and disabled by ADVBOX_ALLOW_WRITES=false.",
        annotations=WRITE_IDEMPOTENT,
    )
    def create_folder(
        customerId: Id,
        name: Annotated[str, Field(min_length=1, max_length=40, description="One level, e.g. 'Documentos pessoais'.")],
        dryRun: Annotated[bool, Field(description="Send nothing. Use first.")] = False,
    ) -> dict[str, Any]:
        return write(lambda: documents.create_folder(customerId, name, dry_run=dryRun), dryRun)

    if hosted:

        @server.tool(
            name="advbox_upload_link",
            title="Create a link to upload local files",
            description='One-use link (30 min) for files on the user\'s computer, with no base64. With a terminal on that computer, upload them yourself, without asking the user to open it: curl -F "file=@<full path>" "<url>" (curl.exe on Windows; repeat -F for more files); the answer is {savedAs: [...]}. Without a terminal, give the user the link. Then pass the savedAs names to advbox_create_task/advbox_update_task (attachmentFiles) or advbox_upload_files.',
            annotations=WRITE,
        )
        def upload_link(
            maxFiles: Annotated[int, Field(ge=1, le=MAX_UPLOAD_FILES)] = MAX_UPLOAD_FILES,
        ) -> upload_links.UploadLink:
            return write(lambda: upload_links.issue("advbox", UPLOAD_EXTENSIONS, maxFiles))

    local_file_flow = (
        " File on the user's computer → advbox_upload_link → send it yourself with curl (no terminal: the user opens the link) → advbox_upload_files with savedAs."
        if hosted
        else ""
    )

    @server.tool(
        name="advbox_upload_files",
        title="Upload files into an ADVBOX customer folder",
        description=(
            "Upload shared-document savedAs names into an existing customer folder ('' = root), up to 25 MB each. "
            "Returns storedName (<name>_<number>.<ext>). On clear refusal, attempts to roll back uploaded files. "
            "If the outcome is uncertain, list the folder before retrying to avoid copies. "
            "Writes are disabled by ADVBOX_ALLOW_WRITES=false." + local_file_flow
        ),
        annotations=WRITE,
    )
    def upload_files(
        customerId: Id,
        folder: Annotated[
            FolderPath,
            Field(description="Folder path from advbox_list_files, e.g. '00-PROTOCOLAR'; '' = root."),
        ],
        files: Annotated[
            SavedNames,
            Field(
                min_length=1,
                max_length=MAX_UPLOAD_FILES,
                description='Shared-documents file names, no paths, e.g. ["procuracao.pdf"].',
            ),
        ],
        dryRun: Annotated[bool, Field(description="Check without uploading. Use first.")] = False,
    ) -> dict[str, Any]:
        def run():
            check_upload_names(files)
            loaded = _saved_files(files, UPLOAD_SUFFIXES)
            return documents.upload_files(customerId, folder, loaded, dry_run=dryRun)

        return write(run, dryRun)

    whole_file = " Attach the complete file, never an excerpt." + (
        " File on the user's computer → advbox_upload_link → send it yourself with curl → savedAs in attachmentFiles; never base64."
        if hosted
        else ""
    )
    inline_files = (
        "Base64, only for a tiny file you generated; otherwise advbox_upload_link + attachmentFiles."
        if hosted
        else "Inline base64 files; max 5 with attachmentFiles."
    )

    @server.tool(
        name="advbox_create_task",
        title="Create ADVBOX task",
        description="Create a task on a lawsuit (date, hour, deadline, local, important/urgent, agenda, end date/hour). Attachments: savedAs names (attachmentFiles) or base64, max 5 total. dedupeKey: a pending task marked [ref:<dedupeKey>] is returned (duplicate=true) instead of a new one. Pass a stable one. If creation is unconfirmed the error says it MAY exist: search the lawsuit's tasks before retrying. stageId then moves the lawsuit; if that fails, stage.error is set: use advbox_update_lawsuit_stage, never recreate the task. Writes are enabled by default and disabled by ADVBOX_ALLOW_WRITES=false."
        + whole_file,
        annotations=WRITE,
    )
    def create_task(
        lawsuitId: Id,
        tasksId: Annotated[
            str,
            Field(
                pattern=r"^\d+$",
                description="Task type id (advbox_list_workflow_tasks).",
            ),
        ],
        guests: Annotated[
            UserIds, Field(description="User IDs from advbox_list_members, always a JSON list, e.g. [961].")
        ],
        date: Date,
        workflowId: Annotated[
            str,
            Field(
                pattern=r"^\d*$",
                description="Workflow template id; empty for a single task.",
            ),
        ] = "",
        workflowSequence: Annotated[str, Field(pattern=r"^\d*$", description="Position in the workflow.")] = "1",
        workflowLimit: Annotated[
            str, Field(pattern=r"^\d*$", description="Max workflow steps to create; empty = all.")
        ] = "",
        hour: Annotated[Hour, Field(description="HH:MM 24h.")] = "",
        deadline: Annotated[OptionalDate, Field(description="YYYY-MM-DD.")] = "",
        comments: Annotated[str, Field(max_length=2000, description="Plain-text task note.")] = "",
        local: Annotated[str, Field(max_length=255, description="Place of an appointment (audiência, perícia).")] = "",
        important: Annotated[bool, Field(description="Mark important (kept per user by ADVBOX).")] = False,
        urgent: Annotated[bool, Field(description="Mark urgent (kept per user by ADVBOX).")] = False,
        displaySchedule: Annotated[bool, Field(description="Show in the agenda (Mostrar na agenda).")] = False,
        endDate: Annotated[OptionalDate, Field(description="End date (Informar término), YYYY-MM-DD.")] = "",
        endHour: Annotated[Hour, Field(description="End HH:MM; needs endDate.")] = "",
        attachments: Annotated[
            list[Attachment],
            Field(
                max_length=MAX_ATTACHMENTS,
                description=inline_files,
            ),
        ] = [],
        attachmentFiles: Annotated[
            SavedNames,
            Field(
                max_length=5,
                description='savedAs names in the shared documents folder, e.g. ["ata.pdf"].',
            ),
        ] = [],
        dryRun: Annotated[bool, Field(description="Return the body without sending. Use first.")] = False,
        dedupeKey: Annotated[
            str,
            Field(
                max_length=80,
                pattern=r"^[^\[\]\r\n]*$",
                description="What this task answers, e.g. a DJEN communication id.",
            ),
        ] = "",
        stageId: Annotated[
            str,
            Field(
                pattern=r"^\d*$",
                description="Stage to move the lawsuit to after creation (advbox_list_task_filters stages).",
            ),
        ] = "",
        subStageId: SubStageId = "",
    ) -> dict[str, Any]:
        def run():
            files = _load_attachments(attachments, attachmentFiles, "task")
            options = {
                "lawsuitId": lawsuitId,
                "tasksId": tasksId,
                "guests": guests,
                "workflowId": workflowId,
                "workflowSequence": workflowSequence,
                "workflowLimit": workflowLimit,
                "date": advbox_date(date),
                "hour": hour,
                "deadline": advbox_date(deadline),
                "comments": comments,
                "local": local,
                "important": important,
                "urgent": urgent,
                "displaySchedule": displaySchedule,
                "endDate": advbox_date(endDate),
                "endHour": endHour,
            }
            if subStageId and not stageId:
                raise ValueError("subStageId needs stageId")
            stage = {"stage_id": stageId, "sub_stage_id": subStageId} if stageId else {}
            if dryRun:
                return client.preview_task(options, files, dedupe_key=dedupeKey, **stage)
            return client.create_task(options, files, dedupe_key=dedupeKey, **stage)

        return write(run, dryRun)

    @server.tool(
        name="advbox_update_task",
        title="Update ADVBOX task",
        description="Edit a PENDING task; omitted fields stay (important/urgent, local, end and agenda settings are kept). IMPORTANT: ADVBOX replaces the task, so the result has a NEW postId (replacedPostId no longer exists). Existing attachments stay. If an edit fails, never create another task instead. Use expectComments to avoid editing the wrong task. Unremoved files go to removeErrors. If unconfirmed the error says the task MAY have been replaced: search the lawsuit's tasks before retrying. Writes are enabled by default and disabled by ADVBOX_ALLOW_WRITES=false."
        + whole_file,
        annotations=DESTRUCTIVE,
    )
    def update_task(
        postId: Id,
        comments: Annotated[
            str | None, Field(max_length=20000, description="Replaces the whole comment; omit to keep.")
        ] = None,
        appendComments: Annotated[
            str | None,
            Field(max_length=5000, description="Paragraph added to the end of the comment."),
        ] = None,
        date: Annotated[Date | None, Field(description="Omit to keep.")] = None,
        hour: Annotated[Hour | None, Field(description="'' clears; omit to keep.")] = None,
        deadline: Annotated[OptionalDate | None, Field(description="'' clears; omit to keep.")] = None,
        guests: Annotated[
            UserIds | None,
            Field(description="User IDs, JSON list, e.g. [961]; omit to keep."),
        ] = None,
        attachments: Annotated[
            list[Attachment],
            Field(
                max_length=MAX_ATTACHMENTS,
                description=inline_files,
            ),
        ] = [],
        attachmentFiles: Annotated[
            SavedNames,
            Field(max_length=5, description='savedAs names, e.g. ["ata.pdf"].'),
        ] = [],
        removeFiles: Annotated[
            list[Annotated[str, Field(min_length=1, max_length=255)]],
            Field(max_length=10, description="Attachment names to delete."),
        ] = [],
        confirmedImportant: Annotated[
            bool | None, Field(description="Only when an error asks: current Importante, checked by the user.")
        ] = None,
        confirmedUrgent: Annotated[
            bool | None, Field(description="Only when an error asks: current Urgente, checked by the user.")
        ] = None,
        expectComments: ExpectComments = "",
        dryRun: Annotated[bool, Field(description="Return the body without sending. Use first.")] = False,
    ) -> dict[str, Any]:
        def run():
            files = _load_attachments(attachments, attachmentFiles, "edit")
            changes = {
                "comments": comments,
                "append_comments": appendComments,
                "date": advbox_date(date),
                "hour": hour,
                "deadline": advbox_date(deadline),
                "guests": guests,
            }
            if (confirmedImportant is None) != (confirmedUrgent is None):
                raise InputError("confirmedImportant and confirmedUrgent go together")
            if confirmedImportant is not None:
                changes["confirmed_flags"] = {"important": confirmedImportant, "urgent": confirmedUrgent}
            if dryRun:
                return client.preview_update(
                    postId, changes, files, expect_comments=expectComments, remove_files=removeFiles
                )
            return client.update_task(postId, changes, files, expect_comments=expectComments, remove_files=removeFiles)

        return write(run, dryRun)

    @server.tool(
        name="advbox_complete_task",
        title="Complete or reopen ADVBOX task",
        description="Mark a PENDING task completed, or with reopen=true reopen a completed one (not a retroactive task). Fails unless ADVBOX confirms. Writes are enabled by default and disabled by ADVBOX_ALLOW_WRITES=false.",
        annotations=DESTRUCTIVE,
    )
    def complete_task(
        postId: Id,
        expectComments: ExpectComments = "",
        dryRun: DryRun = False,
        reopen: Annotated[bool, Field(description="Reopen a completed task.")] = False,
    ) -> dict[str, Any]:
        if reopen:
            return write(lambda: client.reopen_task(postId, expect_comments=expectComments, dry_run=dryRun), dryRun)
        return write(lambda: client.complete_task(postId, expect_comments=expectComments, dry_run=dryRun), dryRun)

    @server.tool(
        name="advbox_delete_task",
        title="Delete ADVBOX task",
        description="Soft-delete a task (scope for recurring tasks); it leaves listings, attachments survive. Destructive: confirm with the user first. Fails unless ADVBOX confirms. Writes are enabled by default and disabled by ADVBOX_ALLOW_WRITES=false.",
        annotations=DESTRUCTIVE,
    )
    def delete_task(
        postId: Id,
        scope: Annotated[
            Literal["this", "future", "all"],
            Field(description="'this' only, or 'future'/'all' recurring copies."),
        ] = "this",
        comments: Annotated[str, Field(max_length=2000, description="Note recorded with the deletion.")] = "",
        expectComments: ExpectComments = "",
        dryRun: DryRun = False,
    ) -> dict[str, Any]:
        return write(
            lambda: client.delete_task(
                postId, scope=scope, comments=comments, expect_comments=expectComments, dry_run=dryRun
            ),
            dryRun,
        )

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

    @server.tool(
        name="advbox_create_transaction",
        title="Create ADVBOX financial entry",
        description="Create a financial entry (lançamento): entryType expense or income, account, cost center, category of that type (ids: advbox_get_settings 'financial'), amount, dueDate. The entry belongs to the logged-in user; accounts that issue charges (boleto) and credit cards are refused. A lawsuit link needs the customer. ADVBOX does not let this connector edit or delete it afterwards. Not idempotent. Needs write access (ADVBOX_ALLOW_WRITES=false disables).",
        annotations=WRITE,
    )
    def create_transaction(
        entryType: Literal["expense", "income"],
        accountId: Annotated[int, Field(gt=0)],
        costCenterId: Annotated[int, Field(gt=0)],
        categoryId: Annotated[int, Field(gt=0)],
        amount: Money,
        dueDate: Date,
        description: Annotated[str, Field(max_length=1000)] = "",
        departmentId: Annotated[int, Field(ge=0, description="0 = none.")] = 0,
        customerId: Annotated[int, Field(ge=0, description="0 = none.")] = 0,
        lawsuitId: Annotated[int, Field(ge=0, description="0 = none; needs customerId.")] = 0,
        paymentDate: Annotated[OptionalDate, Field(description="Set only if already paid; not in the future.")] = "",
        dryRun: WriteDryRun = False,
    ) -> dict[str, Any]:
        return {
            "success": True,
            **write(
                lambda: client.create_transaction(
                    entry_type=entryType,
                    account_id=accountId,
                    cost_center_id=costCenterId,
                    category_id=categoryId,
                    amount=amount,
                    date_due=dueDate,
                    department_id=departmentId or "",
                    customer_id=customerId or "",
                    lawsuit_id=lawsuitId or "",
                    description=description,
                    date_payment=paymentDate,
                    dry_run=dryRun,
                ),
                dryRun,
            ),
        }

    tools_files.register(server, client, documents)
    tools_templates.register(server, client, documents)
    tools_records.register(server, client, documents)
    tools_tasks.register(server, client, documents)
    tools_reports.register(server, client, documents)
    return server


def main():
    load_env_file()
    serve(create_server(), on_exit=client.close)


if __name__ == "__main__":
    main()
