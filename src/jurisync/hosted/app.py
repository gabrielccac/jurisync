"""The hosted HTTP app: OAuth endpoints at the root and the MCP endpoints behind a bearer token.

``/tribunais/mcp`` serves every court system and DJEN (registry ``group``); a management system (ADVBOX, Juridiq) has
its own ``/<name>/mcp``. ``/mcp`` (every connector, deprecated) and ``/<court>/mcp`` stay for older setups.

Per request, ``TenantGate`` resolves the token's tenant, refuses connectors the tenant does not have, and opens a
``credentials.scope`` with that tenant's vault entry. The MCP SDK carries the request's context into the tool call, so
the connector logs in with that office's credentials and the session pool keeps that login apart from other offices.

Each endpoint is an ``Office`` server that delegates to the connector servers: it lists and calls only the tools of the
connectors enabled for the office, with only the portals the office has a login for, and records every call (no
arguments, no results) in the store. The instructions ``/tribunais/mcp`` and ``/mcp`` give at initialize name only the
calling office's systems.
"""

import contextvars
import importlib
import inspect
import logging
import os
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, ExitStack, asynccontextmanager, suppress
from functools import partial
from typing import Any, BinaryIO, cast
from urllib.parse import quote, unquote, urlsplit

import anyio
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser, BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.provider import ProviderTokenVerifier
from mcp.server.auth.routes import (
    AUTHORIZATION_PATH,
    REGISTRATION_PATH,
    build_metadata,
    build_resource_metadata_url,
    cors_middleware,
    create_auth_routes,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import CallToolResult, InputRequiredResult, Tool
from pydantic import AnyHttpUrl, ConfigDict, TypeAdapter
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import BaseRoute, Mount, Route, request_response
from starlette.types import ASGIApp, Receive, Scope, Send

from jurisync import customers, portals, registry
from jurisync.core import artifacts, calls, errors, file_lock, guide, handoff, names, remoteid, upload_links
from jurisync.core.filing import FilingAdapter
from jurisync.core.filing.juntada import JuntadaAdapter
from jurisync.core.mcp import PORTAL_KEY, sanitize_diagnostics
from jurisync.core.redaction import mask_identifiers
from jurisync.core.session_pool import REASONS
from jurisync.hosted import access, document_uploads, limits, protocolo
from jurisync.hosted import handoff as handoff_routes
from jurisync.hosted.access import offered_portals
from jurisync.hosted.filing_uploads import FilingUploads
from jurisync.hosted.initial_drafts import InitialDrafts
from jurisync.hosted.juntada_drafts import JuntadaDrafts
from jurisync.hosted.monitor import Monitor
from jurisync.hosted.oauth import (
    MAX_REGISTRATIONS,
    REDIRECT_HOSTS_VAR,
    SCOPE,
    BrowserBinding,
    Provider,
    RegistrationLimit,
    login_routes,
    redirect_hosts,
)
from jurisync.hosted.store import Store, Tenant
from jurisync.hosted.throttle import IP_MAX_FAILURES, Throttle
from jurisync.hosted.vault import Vault

log = logging.getLogger(__name__)

# Tools that only work on the office's computer (PJe drafts: the run folders and the writes stay local).
LOCAL_ONLY_TOOLS = {name: set(connector.local_only_tools) for name, connector in registry.CONNECTORS.items()}
DEV_FLAG = "JURISYNC_HOSTED_DEV"
# Off by default: a token issued without a resource (RFC 8707) is accepted on every connector the office has. Set to 1
# once the log shows that the clients in use send the resource; a token without one then gets a 401.
REQUIRE_RESOURCE_FLAG = "JURISYNC_REQUIRE_TOKEN_RESOURCE"
METADATA_PATH = "/.well-known/oauth-authorization-server"
# Keep "https://host" as written: OAuth clients compare the issuer as an exact string.
EXACT_URL = TypeAdapter(AnyHttpUrl, config=ConfigDict(url_preserve_empty_path=True))
SYSTEMS = {name: connector.label for name, connector in registry.CONNECTORS.items()}
# The portal field of a listed tool: a plain string. The office's keys are said once, in the instructions, instead of
# an enum repeated in every tool; the call is checked against them (Office._check_portal).
PORTAL_HELP = "Portal key of your office (the server instructions list them)."
# The same keys once per system, after the first tool that takes a portal: for a client that does not show the
# instructions to its model (the tool-choice eval guesses keys and calls courts the office lacks without it).
PORTAL_NOTE = "\nPortals of your office: "
GROUP_LABELS = {registry.COURTS: "Tribunais"}
# (tenant row, user e-mail) of the request, set by TenantGate.
caller: contextvars.ContextVar[tuple[Tenant, str] | None] = contextvars.ContextVar("jurisync_caller", default=None)


class NotEnabled(ToolError):
    """A call this office cannot make here, in the errors format; by default only support can enable it."""

    def __init__(
        self, message: str, *, code: str = "not_enabled", actor: str = errors.OPERATOR, next_step: str | None = None
    ) -> None:
        next_step = next_step or "não repita; peça ao usuário para acionar o suporte do Jurisync, que habilita isto."
        problem = errors.Problem(code, message, next_step, False, actor)
        super().__init__(errors.render("Jurisync", problem, sanitize_diagnostics))


class Busy(ToolError):
    """A call that was not started and may be repeated as it is, in the errors format (``[busy]``, retryable)."""

    def __init__(self, message: str, next_step: str) -> None:
        problem = errors.Problem("busy", message, next_step, True, errors.AGENT)
        super().__init__(errors.render("Jurisync", problem, sanitize_diagnostics))


def stored_message(text: str) -> str:
    """The error text an agent got, as the calls table keeps it: already free of URLs and credentials
    (``sanitize_diagnostics``), now also of process numbers, CPFs and e-mails, and short."""
    return mask_identifiers(sanitize_diagnostics(text))[:500]


def granted(connector: str, tool: str) -> bool:
    """Whether the current office's write policy allows listing and calling this tool; a cloud A3 tool only for an
    office whose Certisign cloud A3 the server signs (``core.remoteid``)."""
    entry = registry.CONNECTORS.get(connector)
    if entry is not None and tool in entry.cloud_a3_tools:
        return remoteid.enabled()
    return entry is None or tool not in entry.write_tools or entry.writes_allowed()


def hosted_load(name: str) -> tuple[MCPServer, Callable[[], None] | None]:
    """``Connector.load`` with every portal wired (``Office`` narrows them per office), and with the writes a connector
    registers only when allowed: each office's grant decides who sees and calls them."""
    connector = registry.get(name)
    parameters = inspect.signature(importlib.import_module(connector.module).create_server).parameters
    options = {}
    if connector.portals() and "keys" in parameters:
        # Built at start, outside any office: its own choice would be the server's (empty) environment.
        options["keys"] = connector.portals()
    if connector.write_grant and "allow_writes" in parameters:
        options["allow_writes"] = True
    if "hosted" in parameters:
        options["hosted"] = True
    server, close = connector.load(**options)
    return server, cast(Callable[[], None] | None, close)


def portal_field(server: MCPServer, name: str) -> dict[str, Any] | None:
    return ((server._tool_input_schema(name) or {}).get("properties") or {}).get("portal")


def offer(tool: Tool, field: Mapping[str, Any] | None, offered: Sequence[str], note: bool = False) -> Tool | None:
    """A copy of ``tool`` whose ``portal`` is a plain string, without the connector's enum of every court; None when
    the tool takes none of the offered portals. With ``note`` its description ends with the offered keys.

    A copy: the tools of the connector server are shared by every office.
    """
    if field is None:
        return tool if offered else None
    choices = [field["const"]] if "const" in field else field.get("enum") or list(offered)
    keys = [key for key in choices if key in offered]
    if not keys:
        return None
    if "const" in field:
        return tool
    shown: dict[str, object] = {"type": "string", "description": PORTAL_HELP}
    if field.get("default") in keys:
        shown["default"] = field["default"]
    schema = {**tool.input_schema, "properties": {**tool.input_schema["properties"], "portal": shown}}
    if "default" not in shown:
        # The connector's default is not this office's: the model has to name one of its portals.
        schema["required"] = [*(name for name in schema.get("required", []) if name != "portal"), "portal"]
    update: dict[str, object] = {"input_schema": schema}
    if note:
        update["description"] = (tool.description or "") + PORTAL_NOTE + ", ".join(offered) + "."
    return tool.model_copy(update=update)


def announced(tool: Tool) -> Tool:
    """``tool`` as listed: without an output schema that says only "an object" (what ``-> dict`` yields), which costs
    every office tokens and tells the client nothing. A schema with properties is kept; the answers do not change."""
    schema = tool.output_schema
    if schema and schema.get("type") == "object" and not schema.get("properties"):
        return tool.model_copy(update={"output_schema": None})
    return tool


class Office(MCPServer):
    """Serves the tools of several connector servers, each call checked against the office and recorded.

    The instructions a client reads at initialize are the calling office's own: the systems of this endpoint it has
    (never one it lacks), its portal keys, and the rules the tool descriptions only name (``core.guide``).
    """

    def __init__(
        self,
        servers: Mapping[str, MCPServer],
        store: Store,
        *,
        label: str | None = None,
        offered: Callable[[str], tuple[str, ...] | None] | None = None,
        running: limits.OfficeCalls | None = None,
        audit_user: Callable[[str, str], str] | None = None,
        **options: Any,
    ) -> None:
        """``offered(connector)`` answers the portals the calling office has: ``offered_portals`` unless the app gives
        one that remembers the answer (``access.OfficeCache``). ``running`` bounds each office's calls in progress;
        the app shares one between its endpoints."""
        super().__init__(**options)
        self.servers = servers
        self.store = store
        self.label = label
        self.offered = offered or (lambda connector: offered_portals(connector))
        self.running = running or limits.OfficeCalls()
        self.audit_user = audit_user
        if label is not None:
            self.middleware.append(self._office_instructions)
        self.owner = {}
        # Connectors with a tool whose portal the caller chooses: their keys go in the instructions.
        self.choosers = set()
        for connector, server in servers.items():
            for tool in server._tool_manager.list_tools():
                if tool.name in self.owner:
                    raise ValueError(f"{tool.name} is served by both {self.owner[tool.name]} and {connector}")
                self.owner[tool.name] = connector
                if "const" not in (portal_field(server, tool.name) or {"const": None}):
                    self.choosers.add(connector)

    def _tool_input_schema(self, name):
        name = names.canonical(name)
        connector = self.owner.get(name)
        return None if connector is None else self.servers[connector]._tool_input_schema(name)

    async def served(self) -> dict[str, tuple[str, ...] | None]:
        """``{connector: its portals offered to the calling office, or None when it has no portals}`` for this
        endpoint's systems the office has: enabled, and with a login for one of its portals when the system has
        portals. Empty when the office is unknown."""
        tenant, _ = caller.get() or ({"connectors": []}, "")
        if tenant.get("mode", "hosted") != "hosted":
            return {}
        found = {}
        for connector in self.servers:
            if connector not in tenant["connectors"]:
                continue
            offered = await limits.in_control(self.offered, connector)
            if offered is None or offered:
                found[connector] = offered
        return found

    async def instructions_for_caller(self) -> str:
        served = await self.served()
        if not served:
            return f"{self.label}. Each tool name starts with its system."

        def label(connector: str) -> str:
            return SYSTEMS.get(connector, connector)

        lines = [
            (
                f"{self.label}: {', '.join(map(label, served))}. Each tool name starts with its system; you see only "
                "the systems and portals your office has."
            )
        ]
        portals = [
            f"{label(name)}: {', '.join(cast(tuple[str, ...], keys))}"
            for name, keys in served.items()
            if name in self.choosers
        ]
        if portals:
            lines.append(
                "Portals of your office (a portal argument takes one of its system's keys; 1g/2g are the degrees): "
                + "; ".join(portals)
                + ". A court that is not here has no login configured: say so instead of calling."
            )
        tools = [tool for name in served for tool in self.servers[name]._tool_manager.list_tools()]
        return "\n".join(filter(None, [*lines, guide.rules(tools)]))

    async def _office_instructions(self, ctx, call_next):
        """Middleware: the initialize (and discover) result carries the office's instructions instead of a fixed
        text, which would name every system this endpoint serves to every office."""
        result = await call_next(ctx)
        if ctx.method in ("initialize", "server/discover") and isinstance(result, dict):
            result = {**result, "instructions": await self.instructions_for_caller()}
        return result

    async def list_tools(self) -> list[Tool]:
        tenant, _ = caller.get() or ({"connectors": []}, "")
        tools = []
        for connector, server in self.servers.items():
            if connector not in tenant["connectors"]:
                continue
            offered, noted = await limits.in_control(self.offered, connector), False
            for tool in await server.list_tools():
                if not granted(connector, tool.name):
                    continue
                if offered is not None:
                    field = portal_field(server, tool.name)
                    note = not noted and field is not None and "const" not in field
                    tool = offer(tool, field, offered, note)
                    noted = noted or (note and tool is not None)
                if tool is not None:
                    tools.append(announced(tool))
        return tools

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        with calls.bound():
            return await self._call_tool(name, arguments, context)

    async def _call_tool(self, name, arguments, context):
        name = names.canonical(name)
        connector = self.owner.get(name)
        if connector is None:
            raise ToolError(f"Unknown tool: {name}")
        tenant, user = caller.get() or ({"id": "", "connectors": []}, "")
        portal = self._portal(connector, name, arguments)
        calls.annotate(tenant=tenant["id"], tool=name, portal=portal)
        started, error, reason, code, message = time.monotonic(), "", "", "", ""
        try:
            if tenant.get("mode") == "local":
                raise NotEnabled(
                    f"This office uses its local Jurisync install ({tenant.get('reason') or 'local'}); "
                    "nothing is served for it here"
                )
            if connector not in tenant["connectors"]:
                raise NotEnabled(f"{name} is a {SYSTEMS.get(connector, connector)} tool, not enabled for this office")
            if not granted(connector, name):
                if name in registry.CONNECTORS[connector].cloud_a3_tools:
                    raise NotEnabled(f"{name}: the server does not sign a cloud A3 certificate for this office")
                raise NotEnabled(
                    f"{name} changes {SYSTEMS.get(connector, connector)}: writes are not enabled for this office"
                )
            offered = await limits.in_control(self.offered, connector)
            if offered is not None:
                self._check_portal(connector, name, arguments, offered)
            async with self._slot(tenant["id"]):
                result = await self.servers[connector].call_tool(name, arguments, context)
            if getattr(result, "is_error", False):
                error = "ToolResult"
                content = getattr(result, "content", None) or []
                message = getattr(content[0], "text", "") if content else ""
                code = errors.code_of(message) or "tool_error"
            return result
        except BaseException as exc:
            cause = exc.__cause__ or exc
            error = type(cause).__name__
            reason = getattr(cause, "reason", None)
            reason = reason if reason in REASONS else ""
            if isinstance(exc, ToolError):
                message = str(exc)
                code = errors.code_of(message)
            raise
        finally:
            duration = round((time.monotonic() - started) * 1000)
            if self.audit_user is not None:
                user = self.audit_user(tenant["id"], user)
            with anyio.CancelScope(shield=True):
                await limits.in_control(
                    self.store.log_call,
                    tenant["id"],
                    user,
                    connector,
                    name,
                    error,
                    duration,
                    portal,
                    reason,
                    code,
                    calls.current(),
                    stored_message(message),
                )

    @asynccontextmanager
    async def _slot(self, tenant):
        """One of the office's places among its calls in progress; a call that gets none says so and was not started."""
        try:
            async with self.running.slot(tenant):
                yield
        except limits.OfficeBusy as busy:
            raise Busy(
                f"{busy.running} calls of this office are already running (limit {busy.limit}); this one was not "
                "started",
                "espere uma das chamadas em andamento terminar e chame de novo; não dispare mais de "
                f"{busy.limit} chamadas ao mesmo tempo para o mesmo escritório.",
            ) from None

    def _portal(self, connector, name, arguments):
        """The portal key a call names (or defaults to) for the call log; anything else is not recorded."""
        field = portal_field(self.servers[connector], name) or {}
        portal = (arguments or {}).get("portal") or field.get("const") or field.get("default")
        spec = registry.CONNECTORS.get(connector)
        keys = spec.portals() if spec else ()
        if portal is None and len(keys) == 1:
            portal = keys[0]
        return cast(str, portal) if portal in keys else ""

    def _check_portal(self, connector, name, arguments, offered):
        label = SYSTEMS.get(connector, connector)
        if not offered:
            raise NotEnabled(f"{name}: no {label} login is configured for this office")
        field = portal_field(self.servers[connector], name)
        if field is None:
            return
        portal = (arguments or {}).get("portal") or field.get("const")
        # The keys this tool takes among the office's: the listed schema no longer carries them as an enum.
        valid = [
            key for key in offered if key in field.get("enum", [field.get("const")] if "const" in field else offered)
        ]
        if portal is None and field.get("default") not in (None, *valid):
            raise NotEnabled(
                f"{name}: give the portal, one of the portals configured for this office: {', '.join(valid)}",
                code="invalid_input",
                actor=errors.AGENT,
                next_step="chame de novo com portal igual a um dos configurados.",
            )
        if portal is not None and portal not in valid:
            shown = portal if isinstance(portal, str) and PORTAL_KEY.fullmatch(portal) else "that portal"
            reason = (
                f"{name} does not take {shown}"
                if portal in offered
                else f"no login is configured for {shown} on this office"
            )
            raise NotEnabled(
                f"{name}: {reason}; valid portal keys here: {', '.join(valid) or 'none'}",
                code="invalid_input",
                actor=errors.AGENT,
                next_step="chame de novo com uma das chaves válidas; se o usuário precisa deste portal, peça ao suporte.",
            )


class TenantGate:
    """``connectors`` are the ones served at this path; None is the combined ``/mcp``. The office needs one of them
    (403 otherwise); ``Office`` then filters per tool."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        connectors: Collection[str] | None,
        store: Store,
        vault: Vault,
        resource: str,
        name: str = "mcp",
        open_tenant: str | None = None,
        require_resource: bool = False,
        offices: access.OfficeCache | None = None,
        upload_issuer: upload_links.Issuer | None = None,
    ) -> None:
        self.app = app
        self.connectors = connectors
        self.name = name
        self.store = store
        self.vault = vault
        self.offices = offices or access.OfficeCache(vault)
        self.resource = resource
        self.open_tenant = open_tenant
        self.require_resource = require_resource
        self.upload_issuer = upload_issuer
        self._logged = set()

    def _note_missing_resource(self, token, tenant_id):
        """Once per client and office: tells the operator whether real clients send the resource."""
        key = (token.client_id, tenant_id)
        if key in self._logged:
            return
        if len(self._logged) >= 1000:
            self._logged.clear()
        self._logged.add(key)
        log.info(
            "token without resource accepted on %s (client %s, office %s); %s=1 would refuse it",
            self.name,
            token.client_id,
            tenant_id,
            REQUIRE_RESOURCE_FLAG,
        )

    def _saver(self, tenant_id):
        """``credentials.save`` for this office: a value a connector renewed (ADVBOX device id) goes to its vault."""

        def save(name, value):
            self.vault.update(tenant_id, name, value)
            self.store.log(tenant_id, "conector", "credencial renovada", name)

        return save

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        user = scope.get("user")
        token = user.access_token if isinstance(user, AuthenticatedUser) else None
        tenant_id = self.open_tenant or ((token.claims or {}).get("tenant") if token else None)
        tenant = await limits.in_control(self.store.tenant, tenant_id) if tenant_id else None
        if tenant is None:
            return await JSONResponse({"error": "invalid_token"}, status_code=401)(scope, receive, send)
        if self.name == registry.PROTOCOLO:
            if not await limits.in_control(protocolo_enabled, tenant):
                return await JSONResponse({"error": "not_found"}, status_code=404)(scope, receive, send)
            tenant = cast(Tenant, {**tenant, "connectors": [*tenant["connectors"], registry.PROTOCOLO]})
        if token:
            audience = (token.resource or "").rstrip("/")
            if audience != self.resource and (audience or self.require_resource):
                return await JSONResponse(
                    {"error": "invalid_token", "error_description": "token issued for another resource"},
                    status_code=401,
                )(scope, receive, send)
            if not audience:
                self._note_missing_resource(token, tenant["id"])
        if self.connectors is not None and not set(self.connectors) & set(tenant["connectors"]):
            return await JSONResponse(
                {
                    "error": "insufficient_scope",
                    "error_description": f"{self.name} is not enabled for this office",
                },
                status_code=403,
            )(scope, receive, send)
        # Off the event loop: the first request after a change reads and decrypts the vault and hashes it for the
        # scope's signature; the others only check that the vault entry and the profile are the ones already read.
        office_scope = await limits.in_control(lambda: self.offices.scope(tenant, saver=self._saver(tenant["id"])))
        user = (token.subject or "") if token else ""
        marker = caller.set((tenant, user))
        user_marker = calls.user.set(user)
        try:
            with office_scope, upload_links.using(self.upload_issuer):
                await self.app(scope, receive, send)
        finally:
            calls.user.reset(user_marker)
            caller.reset(marker)


def transport_security(base_url: str) -> TransportSecuritySettings:
    """Host and Origin values the connectors answer to: the public address, and this machine for the health check.

    A request with no ``Origin`` header (Claude and ChatGPT call from their servers) passes; a browser page on another
    site sends its own origin and is refused.
    """
    parts = urlsplit(base_url)
    local = ("127.0.0.1", "localhost", "[::1]")
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[parts.netloc, f"{parts.hostname}:*", *local, *(f"{host}:*" for host in local)],
        allowed_origins=[
            f"{parts.scheme}://{parts.netloc}",
            *(f"http://{host}" for host in local),
            *(f"http://{host}:*" for host in local),
        ],
    )


async def healthz(_request: Request) -> JSONResponse:
    """For the proxy and the smoke test: the process answers. No sign-in, nothing about the offices."""
    return JSONResponse({"ok": True})


class ArtifactDownload(StreamingResponse):
    def __init__(self, artifact: artifacts.Artifact, payload: BinaryIO) -> None:
        self.payload = payload
        super().__init__(
            iter(lambda: payload.read(artifacts.CHUNK_SIZE), b""),
            media_type=artifact.mime_type,
            headers={
                "Content-Length": str(artifact.size),
                "Content-Disposition": f"attachment; filename*=UTF-8''{quote(artifact.name, safe='')}",
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with self.payload:
            if scope["method"] == "HEAD":
                await Response(headers=self.headers)(scope, receive, send)
            else:
                await super().__call__(scope, receive, send)


OFFICE_UPLOAD_SLOTS = 2
GLOBAL_UPLOAD_SLOTS = 8
UPLOAD_SLOT_TIMEOUT = 2
UPLOAD_BODY_TIMEOUT = 60


async def upload_artifact(request: Request, files: artifacts.ArtifactStore, tenant: str) -> JSONResponse:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != artifacts.PDF:
        return JSONResponse({"error": "expected_application_pdf"}, status_code=415)
    cleanup = ExitStack()
    try:
        upload = await anyio.to_thread.run_sync(cleanup.enter_context, files.stage(tenant))
        with anyio.move_on_after(UPLOAD_BODY_TIMEOUT) as deadline:
            async for chunk in request.stream():
                if chunk:
                    await anyio.to_thread.run_sync(upload.write, chunk)
        if deadline.cancel_called:
            return JSONResponse({"error": "upload_timeout"}, status_code=408)
        filename = unquote(request.headers.get("x-filename", ""))
        artifact = await anyio.to_thread.run_sync(files.commit, upload, filename)
    finally:
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(cleanup.close)
    return JSONResponse(artifact.metadata(), status_code=201, headers={"Cache-Control": "no-store"})


def upload_slots() -> Callable[[str], AbstractAsyncContextManager[None]]:
    global_slots = anyio.CapacityLimiter(GLOBAL_UPLOAD_SLOTS)
    office_slots: dict[str, anyio.CapacityLimiter] = {}
    office_requests: Counter[str] = Counter()

    @asynccontextmanager
    async def slot(tenant_id: str) -> AsyncIterator[None]:
        if tenant_id not in office_slots:
            office_slots[tenant_id] = anyio.CapacityLimiter(OFFICE_UPLOAD_SLOTS)
        office_requests[tenant_id] += 1
        try:
            async with AsyncExitStack() as slots:
                with anyio.move_on_after(UPLOAD_SLOT_TIMEOUT) as deadline:
                    await slots.enter_async_context(office_slots[tenant_id])
                    await slots.enter_async_context(global_slots)
                if deadline.cancel_called:
                    raise limits.UploadBusy
                yield
        finally:
            office_requests[tenant_id] -= 1
            if office_requests[tenant_id] == 0:
                del office_requests[tenant_id], office_slots[tenant_id]

    return slot


def artifact_routes(
    base_url: str,
    store: Store,
    files: artifacts.ArtifactStore,
    audiences: Mapping[str, Collection[str] | None],
    require_resource: bool,
    slot: Callable[[str], AbstractAsyncContextManager[None]],
) -> list[Route]:
    async def dispatch(request):
        user = request.user
        assert isinstance(user, AuthenticatedUser)
        token = user.access_token
        audience = (token.resource or "").rstrip("/")
        tenant_id = (token.claims or {}).get("tenant")
        if not tenant_id or (audience not in audiences if audience else require_resource):
            return JSONResponse({"error": "invalid_token"}, status_code=401)
        tenant = await limits.in_control(store.tenant, tenant_id)
        if tenant is None:
            return JSONResponse({"error": "invalid_token"}, status_code=401)
        served = audiences.get(audience)
        if served == (registry.PROTOCOLO,):
            if not await limits.in_control(protocolo_enabled, tenant):
                return JSONResponse({"error": "insufficient_scope"}, status_code=403)
            served = None
        if tenant["mode"] != "hosted" or (served is not None and not set(served) & set(tenant["connectors"])):
            return JSONResponse({"error": "insufficient_scope"}, status_code=403)
        try:
            if request.method == "POST":
                async with slot(tenant_id):
                    return await upload_artifact(request, files, tenant_id)
            artifact, payload = await anyio.to_thread.run_sync(files.get, tenant_id, request.path_params["artifact_id"])
            return ArtifactDownload(artifact, payload)
        except limits.UploadBusy:
            return JSONResponse({"error": "upload_busy"}, status_code=429, headers={"Retry-After": "2"})
        except artifacts.PDFValidationFailed:
            return JSONResponse({"error": "pdf_validation_failed"}, status_code=422)
        except (artifacts.InvalidPDF, ClientDisconnect):
            return JSONResponse({"error": "invalid_pdf"}, status_code=400)
        except artifacts.FileTooLarge:
            return JSONResponse({"error": "file_too_large"}, status_code=413)
        except artifacts.QuotaExceeded:
            return JSONResponse({"error": "storage_quota_exceeded"}, status_code=507)
        except FileNotFoundError:
            return JSONResponse({"error": "artifact_not_found"}, status_code=404)
        except file_lock.LockBusy:
            return JSONResponse({"error": "artifact_storage_busy"}, status_code=503)
        except OSError:
            return JSONResponse({"error": "artifact_storage_unavailable"}, status_code=503)

    metadata = build_resource_metadata_url(AnyHttpUrl(f"{base_url}/mcp"))
    protected = RequireAuthMiddleware(request_response(dispatch), [SCOPE], metadata)
    return [
        Route(artifacts.URL_PATH, endpoint=protected, methods=["POST"]),
        Route(f"{artifacts.URL_PATH}/{{artifact_id}}", endpoint=protected, methods=["GET"]),
    ]


async def expire_artifacts(files: artifacts.ArtifactStore) -> None:
    while True:
        try:
            await anyio.to_thread.run_sync(files.sweep)
        except OSError:
            log.warning("Could not clean up expired artifacts")
        await anyio.sleep(60)


def handoff_audit(store: Store, tenant: str, portal: str, draft: str, outcome: str) -> None:
    """A draft handoff in the office's audit (``jurisync-hosted history``): portal, draft and outcome, no value."""
    log.info("draft handoff %s (office %s, portal %s)", outcome, tenant, portal)
    store.log(tenant, "handoff", f"rascunho no navegador: {outcome}", f"{portal} rascunho {draft}")


def handoff_served(store: Store, grant: handoff.Grant) -> bool:
    """Whether the code's office is still a hosted office here with its portal's system."""
    tenant = store.tenant(grant.tenant)
    return (
        tenant is not None and tenant["mode"] == "hosted" and portals.get(grant.portal).system in tenant["connectors"]
    )


def flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def protocolo_enabled(tenant: Tenant) -> bool:
    return tenant["mode"] == "hosted" and customers.hosted_protocolo(tenant["customer"])


def build_app(
    base_url: str,
    store: Store,
    vault: Vault,
    connectors: Iterable[str] = ("pje",),
    *,
    load: Callable[[str], tuple[MCPServer, Callable[[], None] | None]] | None = None,
    open_tenant: str | None = None,
    filing_adapters: Mapping[str, FilingAdapter] | None = None,
    juntada_adapters: Mapping[str, JuntadaAdapter] | None = None,
) -> tuple[Starlette, list[Callable[[], None]]]:
    """Return ``(app, close callbacks)``. ``load(name)`` returns ``(MCPServer, close)``; defaults to ``hosted_load``,
    which knows only the registry's connectors: each reads its accounts from the office's credential scope. Anything
    else (filing) reads the server's own environment and is refused there as unknown.

    ``open_tenant`` is for a short test only: the connectors answer without a token and act for that tenant, so anyone
    who knows the URL uses its portal credentials.
    """
    if open_tenant is not None and store.tenant(open_tenant) is None:
        raise ValueError(f"Unknown tenant {open_tenant}")
    if open_tenant is not None and os.environ.get(DEV_FLAG) != "1":
        raise ValueError(f"Serving without sign-in is for development only: set {DEV_FLAG}=1")
    if load is None:
        load = hosted_load
    base_url = base_url.rstrip("/")
    upload_issuer = partial(document_uploads.issue, base_url, store)
    issuer = EXACT_URL.validate_python(base_url)
    provider = Provider(
        store, base_url, issuer=str(issuer), allowed_hosts=redirect_hosts(os.environ.get(REDIRECT_HOSTS_VAR))
    )
    verifier = ProviderTokenVerifier(provider)
    registration, revocation = (
        ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
        RevocationOptions(enabled=True),
    )
    # The SDK's metadata plus RFC 9207: the redirect back to the client carries ``iss``.
    server_metadata = build_metadata(issuer, None, registration, revocation)
    server_metadata.authorization_response_iss_parameter_supported = True
    registrations = Throttle(max_failures=MAX_REGISTRATIONS)

    def replaced(route):
        if route.path == AUTHORIZATION_PATH:
            # Same endpoint, plus the cookie that ties the sign-in to this browser.
            return Route(AUTHORIZATION_PATH, endpoint=BrowserBinding(route.app, provider), methods=["GET", "POST"])
        if route.path == REGISTRATION_PATH:
            # Same endpoint, behind a limit per address.
            endpoint = RegistrationLimit(route.app, registrations)
            return Route(REGISTRATION_PATH, endpoint=endpoint, methods=["POST", "OPTIONS"])
        if route.path == METADATA_PATH:
            endpoint = cors_middleware(MetadataHandler(server_metadata).handle, ["GET", "OPTIONS"])
            return Route(METADATA_PATH, endpoint=endpoint, methods=["GET", "OPTIONS"])
        return route

    auth_routes = [
        replaced(route)
        for route in create_auth_routes(
            provider=provider,
            issuer_url=issuer,
            client_registration_options=registration,
            revocation_options=revocation,
        )
    ]
    if {AUTHORIZATION_PATH, METADATA_PATH, REGISTRATION_PATH} - {route.path for route in auth_routes}:
        raise RuntimeError(
            "The MCP SDK no longer serves /authorize, /register or the metadata where the sign-in expects them"
        )
    routes: list[BaseRoute] = [*auth_routes]
    routes += login_routes(provider, Throttle(), Throttle(max_failures=IP_MAX_FAILURES))
    routes.append(Route("/healthz", endpoint=healthz, methods=["GET"]))
    servers, closers = {}, []
    for name in connectors:
        server, close = load(name)
        for tool in LOCAL_ONLY_TOOLS.get(name, ()):
            with suppress(ToolError):  # already removed by an earlier app in this process
                server.remove_tool(tool)
        servers[name] = server
        if close:
            closers.append(close)
    kept = access.OfficeCache(vault)

    def offered(connector):
        return kept.offered(connector, offered_portals)

    monitor = Monitor(store, vault, servers, base_url, offered, offices=kept)
    running = limits.OfficeCalls()
    routes += monitor.routes()
    # path name -> (Office, connectors it serves; None: all). Tool names already carry their connector, and Office
    # refuses a name served twice.
    offices: dict[str, tuple[Office, tuple[str, ...] | None]] = {
        name: (
            Office(
                {name: server},
                store,
                label=f"Jurisync {SYSTEMS.get(name, name)}",
                offered=offered,
                running=running,
                name=server.name,
                version=server.version,
            ),
            (name,),
        )
        for name, server in servers.items()
    }
    for group, members in registry.GROUPS.items():
        members = tuple(name for name in members if name in servers)
        if not members:
            continue
        office = Office(
            {name: servers[name] for name in members},
            store,
            label=f"Jurisync {GROUP_LABELS.get(group, group)}",
            offered=offered,
            running=running,
            name=f"jurisync-{group}",
            version="1.0.0",
        )
        offices[group] = (office, members)
    # Deprecated: every connector at one URL, kept for the offices that added it before /tribunais/mcp.
    offices[""] = (
        Office(servers, store, label="Jurisync", offered=offered, running=running, name="jurisync", version="1.0.0"),
        None,
    )
    files = artifacts.ArtifactStore()
    slot = upload_slots()
    initial = None
    juntada = None
    if open_tenant is None:
        initial = InitialDrafts(store, vault, files, caller, kept)
        juntada = JuntadaDrafts(initial, juntada_adapters)
        uploads = FilingUploads(base_url, store, files)
        server, approval = protocolo.create_server(
            store,
            vault,
            files,
            caller,
            provider,
            offices=kept,
            initial=initial,
            uploads=uploads,
            adapters=filing_adapters,
            juntada=juntada,
        )
        routes.append(approval)
        routes.append(uploads.route(slot, UPLOAD_BODY_TIMEOUT))
        office = Office(
            {registry.PROTOCOLO: server},
            store,
            running=running,
            offered=lambda _connector: None,
            audit_user=lambda tenant, subject: protocolo.user_ref(vault, tenant, subject),
            name=server.name,
            version=server.version,
            instructions=server.instructions,
        )
        offices[registry.PROTOCOLO] = (office, (registry.PROTOCOLO,))
    apps = {}
    audiences = {}
    security = transport_security(base_url)
    require_resource = flag(REQUIRE_RESOURCE_FLAG)
    for name, (office, served) in offices.items():
        path = f"/{name}/mcp" if name else "/mcp"
        resource = base_url + path
        audiences[resource] = served
        routes += create_protected_resource_routes(
            resource_url=AnyHttpUrl(resource),
            authorization_servers=[issuer],
            scopes_supported=[SCOPE],
            resource_name=f"Jurisync {GROUP_LABELS.get(name) or SYSTEMS.get(name, name)}" if name else "Jurisync",
        )
        sub = office.streamable_http_app(streamable_http_path="/mcp", transport_security=security)
        apps[path] = sub
        gate = TenantGate(
            sub,
            connectors=served,
            name=name or "mcp",
            store=store,
            vault=vault,
            resource=resource,
            open_tenant=open_tenant,
            require_resource=require_resource or name == registry.PROTOCOLO,
            offices=kept,
            upload_issuer=upload_issuer,
        )
        metadata = build_resource_metadata_url(AnyHttpUrl(resource))
        endpoint = gate if open_tenant else RequireAuthMiddleware(gate, [SCOPE], metadata)
        routes.append(Mount(f"/{name}", app=endpoint) if name else Route("/mcp", endpoint=endpoint))

    routes += artifact_routes(base_url, store, files, audiences, require_resource, slot)
    routes += document_uploads.routes(store, slot, UPLOAD_BODY_TIMEOUT)
    exchange = (
        handoff.Handoffs(base_url, audit=lambda *event: handoff_audit(store, *event))
        if base_url.startswith("https://")
        else None
    )
    handoff.activate(exchange)  # the tools of this process issue codes this app's /handoff/{code} takes
    routes += handoff_routes.routes(exchange, lambda grant: handoff_served(store, grant))

    @asynccontextmanager
    async def lifespan(_app):
        limits.size_tool_threads()
        async with AsyncExitStack() as stack:
            for sub in apps.values():
                await stack.enter_async_context(sub.router.lifespan_context(sub))
            await stack.enter_async_context(monitor.running())
            if initial is not None and juntada is not None:
                await limits.in_control(initial.start, juntada.preparations)
            try:
                async with anyio.create_task_group() as background:
                    background.start_soon(expire_artifacts, files)
                    try:
                        yield
                    finally:
                        background.cancel_scope.cancel()
            finally:
                if initial is not None:
                    await limits.in_control(initial.stop)

    middleware = [
        Middleware(AuthenticationMiddleware, backend=BearerAuthBackend(verifier)),
        Middleware(AuthContextMiddleware),
    ]
    app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
    app.state.monitor = monitor
    app.state.artifacts = files
    return app, closers
