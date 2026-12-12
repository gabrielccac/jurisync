"""ADVBOX MCP tool registration and device verification."""

from typing import Annotated, Any

import anyio.to_thread
from mcp.server.elicitation import AcceptedElicitation
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import Tool
from pydantic import BaseModel, Field

from jurisync.connectors.advbox import (
    tools_activity,
    tools_cloud,
    tools_files,
    tools_lawsuits,
    tools_records,
    tools_reports,
    tools_settings,
    tools_tasks,
    tools_templates,
)
from jurisync.connectors.advbox.attachments import ATTACHMENT_SUFFIXES as ATTACHMENT_SUFFIXES
from jurisync.connectors.advbox.attachments import MAX_ATTACHMENT_BYTES as MAX_ATTACHMENT_BYTES
from jurisync.connectors.advbox.attachments import MAX_ATTACHMENTS as MAX_ATTACHMENTS
from jurisync.connectors.advbox.attachments import Attachment as Attachment
from jurisync.connectors.advbox.attachments import _saved_files as _saved_files
from jurisync.connectors.advbox.client import AdvboxClient
from jurisync.connectors.advbox.documents import AdvboxDocuments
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
    StageId,
    SubStageId,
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
from jurisync.connectors.advbox.tools_cloud import MAX_UPLOAD_FILES as MAX_UPLOAD_FILES
from jurisync.connectors.advbox.tools_cloud import UPLOAD_SUFFIXES as UPLOAD_SUFFIXES
from jurisync.connectors.advbox.tools_cloud import FolderPath as FolderPath
from jurisync.connectors.advbox.tools_lawsuits import CustomerFields as CustomerFields
from jurisync.connectors.advbox.tools_lawsuits import LawsuitCaptured as LawsuitCaptured
from jurisync.connectors.advbox.tools_lawsuits import LawsuitFields as LawsuitFields
from jurisync.core import calls, names
from jurisync.core.errors import InputError
from jurisync.core.mcp import (
    READ_ONLY,
    WRITE,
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


def create_server(*, hosted: bool = False):
    server = AdvboxServer("advbox")

    @server.tool(
        name="advbox_get_session",
        title="Ensure ADVBOX session",
        description="Authenticate headlessly with the configured trusted device. Read-only.",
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

    # Keep the registration sequence stable for local and hosted tools/list.
    tools_lawsuits.register_reads(server, client)
    tools_settings.register_reads(server, client)
    tools_activity.register_reads(server, client)
    tools_lawsuits.register_partners(server, client)
    tools_activity.register_workflow_and_activity_details(server, client)
    tools_lawsuits.register_report(server, client)
    tools_cloud.register(server, documents, hosted=hosted)
    tools_activity.register_writes(server, client)
    tools_lawsuits.register_writes(server, client)
    tools_settings.register_writes(server, client)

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
