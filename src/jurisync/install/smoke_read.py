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
import re
import time
from dataclasses import dataclass, field

from jurisync import registry
from jurisync.core import ciencia, errors
from jurisync.core.mcp import error_text

LIST_PAGES = {"maxPages": 1}


@dataclass(frozen=True)
class Step:
    tool: str
    arguments: dict = field(default_factory=dict)
    number: str = ""  # the argument that takes a process number the plan's lists gave; empty: none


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
        Step("esaj_get_process", number="processNumber"),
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
    """The first process number found in the lists of an answer, or None."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key.lower() in NUMBER_KEYS and isinstance(item, str) and len(re.findall(r"\d", item)) >= 7:
                return item
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)) and (found := listed_number(item)):
                return found
    return None


def counts(answer):
    """How many items each top-level list has, and the top-level counters (a number, or a group of numbers summed).
    Keys are the tool's schema names; no value of the portal is kept."""
    found = {}
    for key, value in (answer or {}).items():
        if isinstance(value, list):
            found[key] = len(value)
        elif isinstance(value, int) and not isinstance(value, bool) and not re.search(r"^id|id$", key.lower()):
            found[key] = value
        elif (
            isinstance(value, dict)
            and value
            and all(isinstance(item, int) and not isinstance(item, bool) for item in value.values())
        ):
            found[key] = sum(value.values())
    return found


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
                arguments[step.number] = number
            began = time.monotonic()
            try:
                result = await client.call_tool(step.tool, arguments)
            except Exception as error:  # noqa: BLE001 - every failure is a result of the smoke test
                code = errors.code_of(str(error)) or type(error).__name__
                reads.append(Read(step.tool, "falha", code, round(time.monotonic() - began, 1)))
                continue
            seconds = round(time.monotonic() - began, 1)
            if result.is_error:
                reads.append(Read(step.tool, "falha", errors.code_of(error_text(result)) or "tool_error", seconds))
                continue
            answer = result.structured_content or {}
            states = tuple(sorted(ciencia_states(answer)))
            if ciencia.GIVEN in states:
                reads.append(Read(step.tool, "falha", "ciencia_dada", seconds, counts(answer), states))
                break  # never on a READ_ONLY tool; if it ever happens, nothing more is read on this portal
            reads.append(Read(step.tool, "ok", "", seconds, counts(answer), states))
            number = number or listed_number(answer)
    return reads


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
        return [Read("*", "falha", errors.code_of(str(error)) or type(error).__name__)]
