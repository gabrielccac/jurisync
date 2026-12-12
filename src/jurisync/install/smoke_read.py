"""``jurisync-smoke --read``: after an ok login, a few tools that only read, on that same session.

Each system has a fixed plan (``PLANS``): counters and lists, then the cover and movements of a process the list
itself gave. A step runs only when its tool is annotated ``READ_ONLY`` (docs/padroes.md, section 4: it opens
nothing that registers ciência), so no intimação, ato or document is ever opened; an answer whose ``ciencia`` block
says ``dada`` stops the portal's reads and fails them. The calls go through the connector's MCP server in memory, as
an agent's would, on the session the smoke login made (``SessionPool.kept``): no second login and no second
authenticator code.

A read keeps only codes, counts and times: the tool, its result, the error code, how many items each list of the
answer had and the ciência states. Never a process number, a name or a text: the number the list gave is passed to
the next step and dropped.
"""

import asyncio
import json
import re
import time
from dataclasses import dataclass, field

from jurisync import registry
from jurisync.core import ciencia, errors, intimacao
from jurisync.core.mcp import error_text
from jurisync.core.session_pool import REASONS

LIST_PAGES = {"maxPages": 1}


@dataclass(frozen=True)
class Step:
    tool: str
    arguments: dict = field(default_factory=dict)
    number: str = ""  # the argument that takes a process number the plan's lists gave; empty: none
    instance: str = ""  # the argument that takes the instância the list gave with that number; empty: none


PLANS = {
    "pje": (
        Step("pje_get_counters"),
        # The inbox, one page: the acervo list reads every jurisdiction (minutes per portal, times ~35 portals).
        Step("pje_list_intimacoes", LIST_PAGES),
        Step("pje_get_process", {"scope": "page", "maxPages": 1}, number="processNumber"),
    ),
    "eproc": (Step("eproc_get_counters"), Step("eproc_list_processes", LIST_PAGES)),  # its process opens documents
    "esaj": (
        Step("esaj_list_intimacoes"),
        Step("esaj_list_processes", LIST_PAGES),
        Step("esaj_get_process", number="processNumber", instance="instancia"),
    ),
    # No maxPages: a portal without the Mesa do advogado refuses it (projudi.server desk_only).
    "projudi": (Step("projudi_list_intimacoes"), Step("projudi_list_processes")),
    "stj": (
        Step("stj_get_counters"),
        Step("stj_list_processes", {"page_size": 5}),
        Step("stj_get_process", {"include_documents": False}, number="process"),
    ),
    "tucujuris": (Step("tucujuris_list_intimacoes"), Step("tucujuris_list_processes")),
    "jpe": (
        Step("jpe_get_counters"),
        Step("jpe_list_processes"),
        Step("jpe_get_process", {"include_documents": False}, number="process_number"),
    ),
    "tjnet": (Step("tjnet_get_panel"),),
}
# The only answer keys a read keeps a count of: the length of a list, a number, or a group of numbers summed. Any
# other key (a process number, an id, a name the portal chose) is dropped, whatever its value.
COUNT_KEYS = frozenset(
    {
        "returned", "total", "count", "active", "closed", "dueToday",
        "items", "counters", "movements", "communications", "processes", "intimacoes", "instances", "lists", "oabs",
        "panel", "menu", "buckets",
    }
)  # fmt: skip
# The keys a read derives from the PJe counters (``buckets``: the portal's label of each is dropped): the items summed
# over every bucket (``bucket:total``) and by the situação the bucket's rows have (``bucket:<situacao>``, names of
# ``core.intimacao.SITUATIONS``; ``bucket:sem_situacao`` for a bucket whose rows differ).
BUCKET_KEYS = frozenset({"total", "sem_situacao", *intimacao.SITUATIONS})
# The codes a read may keep, all fixed by Jurisync: the login reasons (``session_pool.REASONS``), the tool error codes
# (``core.errors``: its classes, ``describe`` and the codes connectors raise with, read from their code by
# tests/core/test_smoke_read.py) and this module's own. Any other
# text in the shape of a code (``[x] y``) may be a portal's or a name: it becomes the step's fixed fallback.
TOOL_CODES = frozenset(
    {
        "request_failed", "invalid_input", "not_found", "portal_error", "not_supported", "portal_unavailable",
        "not_configured", "not_enabled", "writes_disabled", "not_available", "device_verified", "busy", "refused",
        "local_error", "invalid_request", "process_not_found", "credentials_changed",
        # The refusals the planned tools raise with a fixed reason: e-SAJ's (``esaj.common.EsajBlocked``: its
        # default, captcha, password, receipt, access limit, timeout, rate) and the PJe ciência check.
        "flow_required", "captcha_required", "password_required", "receipt_required", "access_limit",
        "portal_timeout", "rate_limited", "results_changed", "ciencia_unchecked",
        # The background filing core (``core.filing``): its issue codes.
        "filing_needs_human", "filing_process_outside_portfolio", "filing_interrupted", "filing_lease_lost",
        "filing_creation_ambiguous",
        "filing_ambiguous", "filing_incomplete", "filing_delete_uncertain", "filing_snapshot_mismatch",
        # The Certisign cloud A3 the server signs (``core.remoteid``): no session open, or a refused authorisation.
        "a3_code_required", "a3_refused",
        # A draft login whose A1 file does not open with its PIN (``connectors.pje.filing.adapter``).
        "certificate_unreadable",
    }
)  # fmt: skip
OWN_CODES = frozenset(
    {
        "tool_ausente", "nao_e_so_leitura", "sem_processo_na_lista", "ciencia_dada", "call_failed", "tool_error",
        "read_failed",
    }
)  # fmt: skip
KNOWN_CODES = frozenset(REASONS) | TOOL_CODES | OWN_CODES
# Keys under which a list answer carries a process number, compared lowercased.
NUMBER_KEYS = frozenset(
    {"processnumber", "process_number", "numeroprocesso", "numero_processo", "numero", "number", "processo", "process"}
)


@dataclass(frozen=True)
class Read:
    tool: str
    status: str  # ok, falha, nao_testado
    code: str = ""  # the error code, or why the step was not run
    seconds: float = 0.0
    counts: dict = field(default_factory=dict)  # list key -> items, counter key -> number
    ciencia: tuple = ()  # the ciência states the answer reported


def only_reads(tool):
    """The tool opens nothing that registers ciência and changes nothing: the ``READ_ONLY`` preset."""
    hints = tool.annotations
    return bool(hints and hints.read_only_hint and hints.destructive_hint is False)


def listed_number(value):
    """The first process number found in the lists of an answer, with the ``instancia`` of the item that gave it (None
    when the item has none), or None."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key.lower() in NUMBER_KEYS and isinstance(item, str) and len(re.findall(r"\d", item)) >= 7:
                instance = value.get("instancia")
                return item, instance if isinstance(instance, str) and instance else None
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)) and (found := listed_number(item)):
                return found
    return None


def _number(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def counts(answer):
    """The counts of an answer, only under ``COUNT_KEYS``: how many items a top-level list has, a top-level number, or
    a group of numbers summed; and, over the items of the lists, how many are in each ``situacao``
    (``situacao:<name>``, names of ``core.intimacao.SITUATIONS`` only); for the PJe counters, the items of the buckets
    by ``BUCKET_KEYS`` (``bucket:<name>``). No other key and no text is kept."""
    found = {}
    for key, value in (answer or {}).items() if isinstance(answer, dict) else ():
        if key not in COUNT_KEYS:
            continue
        if isinstance(value, list):
            found[key] = len(value)
            for item in value:
                situation = item.get("situacao") if isinstance(item, dict) else None
                if key == "buckets":
                    if isinstance(item, dict) and _number(item.get("count")):
                        for name in ("total", situation if situation in intimacao.SITUATIONS else "sem_situacao"):
                            found[f"bucket:{name}"] = found.get(f"bucket:{name}", 0) + item["count"]
                elif situation in intimacao.SITUATIONS:
                    found[f"situacao:{situation}"] = found.get(f"situacao:{situation}", 0) + 1
        elif _number(value):
            found[key] = value
        elif isinstance(value, dict) and value and all(_number(item) for item in value.values()):
            found[key] = sum(value.values())
    return found


def code(text, fallback):
    """The error code ``text`` starts with when it is one of ``KNOWN_CODES``, else ``fallback`` (a fixed code)."""
    found = errors.code_of(text)
    return found if found in KNOWN_CODES else fallback


def _answer(result):
    """The answer of a call as a dict: its structured content, else its text when that is JSON (an error answer)."""
    if isinstance(result.structured_content, dict):
        return result.structured_content
    for item in result.content or ():
        try:
            value = json.loads(getattr(item, "text", "") or "")
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


def ciencia_states(value):
    """Every ``ciencia`` block state in an answer (``core.ciencia.STATES``)."""
    states = set()
    if isinstance(value, dict):
        block = value.get("ciencia")
        if isinstance(block, dict) and block.get("estado") in ciencia.STATES:
            states.add(block["estado"])
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                states |= ciencia_states(item)
    return states


async def _read(server, target):
    from mcp.client.client import Client

    reads, number = [], None
    async with Client(server) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        for step in PLANS.get(target.system, ()):
            tool = tools.get(step.tool)
            if tool is None:
                reads.append(Read(step.tool, "nao_testado", "tool_ausente"))
                continue
            if not only_reads(tool):
                reads.append(Read(step.tool, "nao_testado", "nao_e_so_leitura"))
                continue
            arguments = dict(step.arguments)
            if "portal" in (tool.input_schema or {}).get("properties", {}):
                arguments["portal"] = target.key
            if step.number:
                if not number:
                    reads.append(Read(step.tool, "nao_testado", "sem_processo_na_lista"))
                    continue
                arguments[step.number] = number[0]
                if step.instance and number[1]:
                    arguments[step.instance] = number[1]  # a 2º grau item is read in 2º grau
            began = time.monotonic()
            try:
                result = await client.call_tool(step.tool, arguments)
            except Exception as error:  # noqa: BLE001 - every failure is a result of the smoke test
                reads.append(
                    Read(step.tool, "falha", code(str(error), "call_failed"), round(time.monotonic() - began, 1))
                )
                continue
            seconds = round(time.monotonic() - began, 1)
            answer = _answer(result)
            states = tuple(sorted(ciencia_states(answer)))
            if ciencia.GIVEN in states:  # checked first: an error answer may have opened something too
                reads.append(Read(step.tool, "falha", "ciencia_dada", seconds, counts(answer), states))
                break  # never on a READ_ONLY tool; if it ever happens, nothing more is read on this portal
            if result.is_error:
                reads.append(Read(step.tool, "falha", code(error_text(result), "tool_error"), seconds, {}, states))
                continue
            reads.append(Read(step.tool, "ok", "", seconds, counts(answer), states))
            found = listed_number(answer)
            if found and (not number or (not number[1] and found[1])):
                number = found
    return reads


def saved(item):
    """What ``--save`` writes of a ``Read``: the planned tool, fixed codes, the allowed counts and the time."""
    return {
        "tool": item.tool,
        "status": item.status,
        "code": item.code if not item.code or item.code in KNOWN_CODES else "tool_error",
        "seconds": item.seconds,
        "counts": counts(item.counts) | {
            key: value for key, value in item.counts.items()
            if _number(value) and (
                (key.startswith("situacao:") and key[9:] in intimacao.SITUATIONS)
                or (key.startswith("bucket:") and key[7:] in BUCKET_KEYS)
            )
        },
        "ciencia": [state for state in item.ciencia if state in ciencia.STATES],
    }  # fmt: skip


_servers = {}


def server(system):
    """The system's MCP server, built once per run (before ``SessionPool.kept``: building it sets the pool's portals)."""
    if system not in _servers:
        _servers[system] = registry.get(system).load()[0]
    return _servers[system]


def read(built, target):
    """The plan of ``target``'s system run on ``built`` (from ``server``); a failure that stops the reads is one more
    ``Read``, never an exception: the login itself was ok."""
    try:
        return asyncio.run(_read(built, target))
    except Exception as error:  # noqa: BLE001 - the login was ok; the reads report their own failure
        return [Read("*", "falha", code(str(error), "read_failed"))]
