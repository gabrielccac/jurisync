"""Shared pieces for Python MCP servers: annotations and safe tool errors."""

import argparse
import fnmatch
import importlib
import io
import json
import logging
import os
import re
import secrets
import sys
import time
import warnings
from collections.abc import Callable, Container, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, InputRequiredResult, TextContent, ToolAnnotations
from pydantic import ValidationError
from starlette.applications import Starlette

from jurisync.core import calls, errors, guide, names, responses, service
from jurisync.core.redaction import CPF_PATTERNS

# Annotation presets: every tool takes one of these, never its own ToolAnnotations (docs/padroes.md, section 4).
# They are hints for the client's confirmation prompts; the real guards (write grants, route allowlists) stay here.
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
# Reads the portal and saves a file in the shared folder (or a local run folder); nothing changes in the portal.
SAVES_FILE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
# Opens what may register a pending ciência: the deadline starts and cannot be undone. Every portal, the same rule.
# The hint stays honest about that change in the portal; the server informs (ciencia block) instead of refusing.
MAY_GIVE_CIENCIA = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
)
# Adds something (task, folder, draft, device); repeating adds again unless the tool dedupes (WRITE_IDEMPOTENT).
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)
WRITE_IDEMPOTENT = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True
)
# Changes or removes what exists; REPLACE sets a value, so repeating it changes nothing more.
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True)
REPLACE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True)
PRESETS = (READ_ONLY, SAVES_FILE, MAY_GIVE_CIENCIA, WRITE, WRITE_IDEMPOTENT, DESTRUCTIVE, REPLACE)

log = logging.getLogger(__name__)

# With a customer selected, the shared file provides only these: settings about this computer, never about an office.
# JURISYNC_* are locations, binaries and limits; the *_PATH/_BIN/_CACHE names point at installed programs and
# libraries; DJEN_BRIDGE_* is the server's own route to the CNJ API; the ADVBOX numbers are local limits; DISPLAY is
# the screen a launched browser opens on. Everything else (credentials, write grants such as *_ALLOW_WRITES, *_CERT,
# *_SESSION_ACCOUNT, *_OTP_PROFILE_*, *_LOGIN_URL and base URLs, session files, browser profiles, API keys billed to an
# office) comes from customers/<name>/.env or portals.toml, so turning writes on for one office leaves the others off.
MACHINE_PATTERNS = (
    "JURISYNC_*", "LIBREOFFICE_BIN", "*_CHROME_PATH", "PDFIUM_LIB_PATH", "ORT_DYLIB_PATH", "PDF_INSPECTOR_MODEL_CACHE",
    "DJEN_BRIDGE_*", "PJE_SESSION_DIR", "ADVBOX_TIMEOUT_SECONDS", "ADVBOX_MAX_DOWNLOAD_BYTES",
    "ADVBOX_MAX_PDF_TEXT_CHARS", "DISPLAY", "WAYLAND_DISPLAY",
)  # fmt: skip
NEVER_SHARED = ("JURISYNC_VAULT_KEY",)


def is_machine_name(name: str) -> bool:
    name = name.upper()
    return name not in NEVER_SHARED and any(fnmatch.fnmatchcase(name, pattern) for pattern in MACHINE_PATTERNS)


def env_file_pairs(path: str | Path | None) -> Iterator[tuple[str, str]]:
    """``(name, value)`` of each KEY=VALUE line of an env file, unquoted; nothing when the file does not exist."""
    if path is None:
        return
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        key, value = key.strip(), value.strip()
        closing = value.find(value[:1], 1) if value[:1] in ('"', "'") else -1
        if closing > 0 and (value[closing + 1 :].strip() == "" or value[closing + 1 :].lstrip().startswith("#")):
            value = value[1:closing]
        elif len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        yield key, value


def env_file_customer(path: str | Path) -> str:
    """The office an env file says it belongs to (its ``JURISYNC_CUSTOMER`` line), or ""."""
    return next((value.strip() for key, value in env_file_pairs(path) if key == "JURISYNC_CUSTOMER"), "")


def load_env_lines(path: str | Path, only: Container[str] | None = None, machine_only: bool = False) -> list[str]:
    """Load an env file into the environment (existing variables win); returns the names ``machine_only`` left out."""
    skipped = []
    for key, value in env_file_pairs(path):
        if only is not None and key not in only:
            continue
        if machine_only and not is_machine_name(key):
            # A customer's account comes only from its own file: the shared one may hold another person's.
            skipped.append(key)
            continue
        os.environ.setdefault(key, value)
    if skipped:
        log.info(
            "not read from the shared env file (they belong in customers/<name>/.env): %s", ", ".join(sorted(skipped))
        )
    return skipped


def run_stdio(server: MCPServer, on_exit: Callable[[], None] | None = None) -> None:
    """Serve over stdio while connector code keeps printing progress lines.

    The SDK diverts fd 1 to stderr while serving, but points it back at the
    protocol pipe on exit. Unbuffered stdout leaves no pending prints to be
    flushed onto the protocol stream at that point.
    """
    from jurisync.core.http import enable_request_logging

    enable_request_logging(structured=True)
    sys.stdout.flush()
    # Deliberately never closed: fd 1 belongs to the process, not to this wrapper.
    sys.stdout = io.TextIOWrapper(open(1, "wb", buffering=0, closefd=False), encoding="utf-8", write_through=True)  # noqa: SIM115
    try:
        server.run("stdio")
    finally:
        if on_exit is not None:
            on_exit()


_ROOTS = "home|tmp|run|var|opt|usr|root|srv|mnt|etc|Users|app|data|proc|dev|private|media|bin|lib|sys"
_QUOTED_PATH = re.compile(r"""(['"])(?:~?/|[A-Za-z]:[\\/])[^'"\n]*\1""")
# An absolute path: a known root, any /two/segments, ~/ or a Windows drive (a space is kept while the path goes on).
_PATH = re.compile(
    rf"(?<![\w.:/\\\]-])(?:~[/\\]|/(?:{_ROOTS})(?![\w-])|/[\w.@+-]+/|[A-Za-z]:[\\/](?:[^\s'\"<>|]| (?=[^\s'\"<>|]*[\\/]))*)"
    r"[^\s'\"<>|]*"
)
_VALUE = r"""(?:"[^"]*"|'[^']*'|[^\s,;&]+)"""
_KEYS = (
    r"password|passwd|senha|pwd|pin|secret|token|ticket|signature|csrf|api[_-]?key|otp|totp|"
    r"PHPSESSID|JSESSIONID|CASTGC|session(?:[_-]?id)?|hash|viewstate|ca"
)
# Applied in order. The names are whole words (or the tail of a snake/dotted name): "Publicaca: 12" is not "ca: 12".
_REDACTIONS = (
    (re.compile(r"\bauthorization\s*[=:]\s*(?:[A-Za-z]+\s+)?\S+", re.I), "[redacted]"),
    (re.compile(r"\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"), "[redacted]"),
    (re.compile(r"https?://\S+", re.I), "[url]"),
    (_QUOTED_PATH, "[path]"),
    (_PATH, "[path]"),
    (re.compile(r"(?<![A-Za-zÀ-ÿ])(?:set-)?cookies?\s*[=:]\s*(?:[^\s;=]+=[^\s;]*;?\s*)+", re.I), "[redacted] "),
    (re.compile(rf"(?<![A-Za-zÀ-ÿ])(?:{_KEYS}|cookie)\s*[=:]\s*{_VALUE}", re.I), "[redacted]"),
    *CPF_PATTERNS[:2],
)


def sanitize_diagnostics(value: object) -> str:
    """Strip URLs, local paths, credentials, session tokens and CPFs before text reaches the calling agent."""
    if value is None:
        return ""
    text = str(value)
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return re.sub(r"\s+", " ", text).strip()[:2000]


def sanitize_result(value: Mapping[str, Any]) -> dict[str, Any]:
    """Sanitize the error and diagnostics fields of a connector result."""
    value = dict(value)
    if isinstance(value.get("error"), str):
        value["error"] = sanitize_diagnostics(value["error"])
    diagnostics = value.get("diagnostics")
    if diagnostics is not None:
        diagnostics = diagnostics if isinstance(diagnostics, list) else [diagnostics]
        value["diagnostics"] = [sanitize_diagnostics(item) for item in diagnostics]
    return value


def require_success(label: str, value: Mapping[str, Any]) -> dict[str, Any]:
    """Turn a connector's success=False result into a sanitized tool error (code ``portal_error`` unless it names one)."""
    value = sanitize_result(value)
    if value.get("success") is False:
        reason = value.get("error") or "; ".join(value.get("diagnostics") or []) or "unknown"
        code = value.get("errorCode") or errors.PortalError.code
        problem = errors.Problem(code, reason, errors.PortalError.next_step, False, errors.AGENT)
        raise ToolError(errors.render(label, problem, sanitize_diagnostics))
    return value


@contextmanager
def tool_errors(label: str) -> Iterator[None]:
    """Report anticipated failures (``errors.describe``) to the model as sanitized tool errors in one format.

    Anything else propagates: the server answers with the generic ``[unexpected]`` error and the text stays in the log.
    """
    try:
        yield
    except ToolError:
        raise
    except Exception as error:
        problem = errors.describe(error)
        if problem is None:
            raise
        raise ToolError(errors.render(label, problem, sanitize_diagnostics)) from error


def tool_error(label: str, error: BaseException) -> ToolError:
    """The tool error for an anticipated failure detected outside ``tool_errors``: ``raise tool_error("PJe", InputError(...))``."""
    return ToolError(errors.render(label, errors.describe(error) or errors.UNEXPECTED, sanitize_diagnostics))


class JurisyncServer(MCPServer):
    """The MCP server every connector builds in its ``create_server``: each call gets an id (the ``ref`` of its
    errors), a crash reaches the agent as the generic ``[unexpected]`` error with that ref, never its text, and an
    old tool name (``names.ALIASES``) calls the tool under its current one."""

    def __init__(self, name: str, *, fixed_portal: str = "", **options: Any) -> None:
        options.setdefault("version", "1.0.0")
        super().__init__(name, **options)
        self._read_namespace = object()
        self._fixed_portal = fixed_portal

    def _tool_input_schema(self, name):
        return super()._tool_input_schema(names.canonical(name))

    def _announce_rules(self):
        """The rules its tool descriptions only name (core.guide), given once at initialize unless the server was
        built with its own instructions."""
        if self.instructions is None:
            self._lowlevel_server.instructions = guide.rules(self._tool_manager.list_tools()) or None

    def run(self, *args: Any, **options: Any) -> None:
        self._announce_rules()
        return super().run(*args, **options)

    def streamable_http_app(self, *args: Any, **options: Any) -> Starlette:
        self._announce_rules()
        return super().streamable_http_app(*args, **options)

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context | None = None
    ) -> CallToolResult | InputRequiredResult:
        name = names.canonical(name)
        with calls.bound(tool=name, portal=self._fixed_portal or portal_key(arguments)):
            started, code = time.monotonic(), "unexpected"
            meter = service.Usage()
            token = service.usage.set(meter)
            try:
                call = super().call_tool
                tool = self._tool_manager.get_tool(name)
                if tool is not None:
                    check_portal(name, tool.parameters, arguments)
                may_give_ciencia = tool is not None and tool.annotations == MAY_GIVE_CIENCIA

                async def invoke():
                    data = None
                    try:
                        result = await call(name, arguments, context)
                        data = getattr(result, "structured_content", None)
                    finally:
                        if may_give_ciencia or service.gave_ciencia(data):
                            portal = self._fixed_portal or portal_key(data) or portal_key(arguments)
                            if not portal and tool is not None:
                                default = tool.parameters.get("properties", {}).get("portal", {}).get("default")
                                portal = portal_key({"portal": default})
                            if portal:
                                service.reads.invalidate(portal)
                    return compact_text(name, result)

                key, ttl = self._read_policy(name, arguments, tool)
                if key is None:
                    result = await invoke()
                else:
                    result = await service.reads.run(key, ttl, invoke, meter)
                code = (
                    (errors.code_of(error_text(result)) or "tool_error") if getattr(result, "is_error", False) else ""
                )
                return result
            except UnexpectedToolError as error:
                log.error("tool %s failed unexpectedly (ref=%s)", name, calls.current(), exc_info=error.__cause__)
                raise UnexpectedToolError(errors.render(name, errors.UNEXPECTED, sanitize_diagnostics)) from error
            except ToolError as error:
                if isinstance(error.__cause__, ValidationError):
                    refused = rejected_arguments(name, error.__cause__)
                    code = errors.code_of(str(refused)) or "tool_error"
                    raise refused from None
                code = errors.code_of(str(error)) or "tool_error"
                raise
            finally:
                service.usage.reset(token)
                metrics = meter.fields()
                log.info(
                    "tool %s %s portal_requests=%d logins=%d cache_hit=%s source=%s",
                    name,
                    f"failed: {code}" if code else "done",
                    metrics["portal_requests"],
                    metrics["logins"],
                    metrics["cache_hit"],
                    metrics["source"],
                    extra={
                        **metrics,
                        "event": "call",
                        "ok": not code,
                        "error_code": code,
                        "duration_ms": round((time.monotonic() - started) * 1000),
                    },
                )

    def _read_policy(self, name, arguments, tool):
        ttl = service.read_ttl(name)
        if ttl is None:
            return None, None
        if tool is None or tool.annotations != READ_ONLY or tool.context_kwarg is not None or tool.resolved_params:
            return None, None
        try:
            normalized = tool.fn_metadata.validate_arguments(arguments)
        except (TypeError, ValueError, AttributeError):
            # The SDK still validates and renders its own errors on the live path.
            return None, None
        # Vistas have their own absolute TTL. A second TTL here could extend that window.
        if name == "stj_get_counters" and normalized.get("include_open_vistas") is True:
            ttl = 0
        if self._fixed_portal:
            normalized = {**normalized, "portal": self._fixed_portal}
        calls.annotate(portal=portal_key(normalized))
        return service.read_key(self._read_namespace, name, normalized), ttl


def rejected_arguments(name: str, error: ValidationError) -> ToolError:
    """The core's ``invalid_input`` for arguments the tool's schema refuses, naming only the fields. Pydantic's own text
    repeats the values given (a CPF, say), and a missing field repeats every other argument."""
    fields = sorted({".".join(str(part) for part in detail["loc"]) or "argumentos" for detail in error.errors()})
    refused = errors.InputError(
        f"Argumento(s) fora do formato da tool: {', '.join(fields)}.",
        next_step="confira no esquema da tool o formato desses campos e chame de novo.",
    )
    return ToolError(errors.render(name, errors.describe(refused) or errors.UNEXPECTED, sanitize_diagnostics))


def check_portal(name: str, parameters: dict[str, Any], arguments: object) -> None:
    """Refuse, as the core's ``invalid_input`` with the accepted keys and the call's ref, a ``portal`` the tool's
    schema does not offer. Without it the SDK's own validation answers with Pydantic's raw text (the value given
    included), no code, no next step and no ref."""
    field = parameters.get("properties", {}).get("portal")
    if not isinstance(field, dict) or not isinstance(arguments, dict) or "portal" not in arguments:
        return
    accepted = [field["const"]] if "const" in field else field.get("enum")
    if not accepted or (isinstance(arguments["portal"], str) and arguments["portal"] in accepted):
        return
    refused = errors.InputError(
        "O portal pedido não é um dos que esta tool atende neste servidor.",
        next_step=f"chame de novo com portal igual a um destes: {', '.join(map(str, accepted))}.",
    )
    raise ToolError(errors.render(name, errors.describe(refused) or errors.UNEXPECTED, sanitize_diagnostics))


# The shape of a portal key (trf1-1g, tjms-eproc-1g): starts with a letter, so a CPF or a process number never matches.
# The core does not know the portals; the hosted Office, which does, records only keys it knows.
PORTAL_KEY = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")


def portal_key(arguments: object) -> str:
    """The portal a call names, only when it has the shape of a key (any other argument value never reaches a log)."""
    value = (arguments or {}).get("portal") if isinstance(arguments, dict) else None
    return value if isinstance(value, str) and len(value) <= 32 and PORTAL_KEY.fullmatch(value) else ""


def error_text(result: object) -> str:
    content = getattr(result, "content", None) or []
    return content[0].text if content and isinstance(content[0], TextContent) else ""


def compact_text(name: str, result: CallToolResult | InputRequiredResult) -> CallToolResult | InputRequiredResult:
    """Replace the SDK's indented text copy of a structured answer with compact JSON, keeping any other block (the
    ADVBOX downloads add extracted Markdown); log an answer over the budget."""
    structured = getattr(result, "structured_content", None)
    content = list(getattr(result, "content", None) or [])
    if structured is None or not content or not isinstance(content[0], TextContent):
        return result
    try:
        copy = json.loads(content[0].text)
    except ValueError:
        return result
    if copy != structured:
        return result
    content[0] = TextContent(type="text", text=responses.compact(structured))
    size = sum(len(block.text) for block in content if isinstance(block, TextContent))
    if size > responses.BUDGET:
        log.warning("tool %s answered %d characters, over the %d budget", name, size, responses.BUDGET)
    return result.model_copy(update={"content": content})


LOOPBACK = ("127.0.0.1", "localhost", "[::1]")
HTTP_SECRET_VAR = "JURISYNC_HTTP_SECRET"


def http_settings(host: str = "127.0.0.1", public_host: str | None = None) -> TransportSecuritySettings:
    """Streamable HTTP for local installs: the SDK's DNS-rebinding check accepts only this machine's Host and Origin,
    the address bound with ``--host`` (a LAN address; not 0.0.0.0 or ::, which name no host), and ``public_host`` (the
    tunnel's address) when one is given. A page in the browser that points its own domain at 127.0.0.1 is refused.
    """
    names: list[str] = list(LOOPBACK)
    if host not in ("127.0.0.1", "localhost", "::1", "0.0.0.0", "::", ""):
        names.append(f"[{host}]" if ":" in host else host)
    hosts = [*names, *(f"{name}:*" for name in names)]
    origins = [*(f"http://{name}" for name in names), *(f"http://{name}:*" for name in names)]
    if public_host:
        hosts += [public_host, f"{public_host}:*"]
        origins.append(f"https://{public_host}")
    return TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins)


def http_prefix(host: str, public_host: str | None = None) -> str:
    """The path every URL starts with: empty when only this machine reaches the server, otherwise a secret segment
    (``JURISYNC_HTTP_SECRET`` for a URL that survives restarts, else a new one per start). Whoever lacks it gets 404:
    the tunnel URL alone no longer calls the tools with this machine's credentials.
    """
    if not public_host and host in ("127.0.0.1", "localhost", "::1"):
        return ""
    if not public_host and host in ("0.0.0.0", "::", ""):
        raise SystemExit(f"--host {host} names no address a client could use: give the LAN address or --public-host")
    secret = os.environ.get(HTTP_SECRET_VAR, "").strip()
    if secret and not re.fullmatch(r"[A-Za-z0-9_-]{24,}", secret):
        raise SystemExit(f"{HTTP_SECRET_VAR}: use 24 or more letters, digits, - or _")
    return "/" + (secret or secrets.token_urlsafe(24))


def http_urls(host: str, port: int, public_host: str | None, prefix: str, paths: Iterable[str]) -> list[str]:
    """Where to reach each path, printed at start: the secret is in them, so they go only to this terminal."""
    base = f"https://{public_host}" if public_host else f"http://{host}:{port}"
    return [f"{base}{prefix}{path}" for path in paths]


def serve(server: MCPServer, on_exit: Callable[[], None] | None = None, argv: Sequence[str] | None = None) -> None:
    """Run one server over stdio (default) or, with ``--http``, over streamable HTTP (for ChatGPT connectors)."""
    parser = argparse.ArgumentParser(description="Run this MCP server over stdio, or over HTTP with --http.")
    parser.add_argument("--http", action="store_true", help="serve streamable HTTP at /mcp instead of stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--public-host", help="the tunnel's host name (e.g. abc.trycloudflare.com); adds a secret path")
    args = parser.parse_args(argv)
    if not args.http:
        return run_stdio(server, on_exit=on_exit)
    from jurisync.core.http import enable_request_logging

    enable_request_logging(structured=True)
    path = http_prefix(args.host, args.public_host) + "/mcp"
    for url in http_urls(args.host, args.port, args.public_host, "", [path]):
        print(f"MCP em {url}", file=sys.stderr)
    try:
        server.run(
            "streamable-http",
            host=args.host,
            port=args.port,
            transport_security=http_settings(args.host, args.public_host),
            streamable_http_path=path,
        )
    finally:
        if on_exit is not None:
            on_exit()


# Names that moved a layer up (F6-4) so the core imports no portal or customer module. The old import keeps working
# with a DeprecationWarning for scripts outside the repository; it goes away in a future cycle.
MOVED = {
    "load_env_file": "jurisync.customers",
    "PORTAL_HELP": "jurisync.portals",
    "PORTAL_NOTE": "jurisync.portals",
    "portal_note": "jurisync.portals",
    "with_portal_note": "jurisync.portals",
    "offer_portals": "jurisync.portals",
}


def __getattr__(name: str) -> Any:
    module = MOVED.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    warnings.warn(
        f"jurisync.core.mcp.{name} moved to {module}.{name}; the old name goes away in a future cycle",
        DeprecationWarning,
        stacklevel=2,
    )
    return getattr(importlib.import_module(module), name)
