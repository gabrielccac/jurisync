"""What an office is shown at tools/list, measured without a portal: the tools ``Office`` lists for a fictional office
with a fixed set of portals, serialized as on the wire. Shared by the size guard and the tool-choice eval."""

import asyncio
import functools
import json
import tempfile
from contextlib import suppress
from pathlib import Path
from unittest import mock

from mcp.server.mcpserver.exceptions import ToolError

from jurisync import portals, registry
from jurisync.core import artifacts, credentials
from jurisync.hosted import access, oauth, protocolo
from jurisync.hosted import app as hosted
from jurisync.hosted.filing_uploads import FilingUploads
from jurisync.hosted.initial_drafts import InitialDrafts
from jurisync.hosted.store import Store
from jurisync.hosted.vault import Vault

COURTS = registry.GROUPS[registry.COURTS]
# Fictional offices: registry portal keys only, no customer profile. Fixed lists, so registering a new portal does
# not move a size.
PROFILES = {
    "pequeno": ("trf5-1g", "trf5-2g", "tjpe-1g"),
    "medio": (
        "trf1-1g", "trf1-2g", "trf3-1g", "trf3-2g", "trf5-1g", "trf5-2g", "trt2-1g", "trt2-2g",
        "trf4-1g-sc", "trf4-1g-rs", "trf4-2g", "tjrs-1g", "tjsc-1g", "tjsc-2g",
    ),
    "grande": (
        "trf1-1g", "trf1-2g", "trf3-1g", "trf3-2g", "trf5-1g", "trf5-2g", "trf5-tru", "tjpe-1g", "tjpe-2g", "tjce-1g",
        "tjce-2g", "tjmt-1g", "tjmt-2g", "tjrj-1g", "trt2-1g", "trt2-2g", "trt15-1g", "trt15-2g", "tst",
        "trf4-1g-sc", "trf4-1g-rs", "trf4-1g-pr", "trf4-2g", "trf2-1g-rj", "trf2-1g-es", "trf2-2g", "trf6-1g",
        "trf6-2g", "tjmg-1g", "tjpr-1g", "tjpr-2g", "tjrs-1g", "tjsc-1g", "tjsc-2g", "tjto-1g", "tjto-2g", "tjsp-1g",
        "tjsp-2g", "tnu", "tjsp-esaj", "tjms-esaj", "tjal-esaj", "tjam-esaj", "tjgo-1g",
    ),
}  # fmt: skip
# One connector alone, as its own endpoint serves it: at most two portals of the system.
SAMPLE = {
    "pje": ("trf5-1g", "trf1-1g"),
    "eproc": ("trf4-1g-sc", "tjrs-1g"),
    "esaj": ("tjsp-esaj", "tjms-esaj"),
    "projudi": ("tjgo-1g", "tjam-1g"),
    "stj": ("stj",),
    "tucujuris": ("tjap-tucujuris",),
    "jpe": ("tjmg-jpe-2g",),
    "tjnet": ("tjse-portaladv",),
}


class NoStore:
    def log_call(self, *_):
        pass


@functools.cache
def servers():
    """Every registry connector as the hosted server loads it (all portals, writes registered, local-only tools out)."""
    loaded = {}
    for name in registry.CONNECTORS:
        server, _ = hosted.hosted_load(name)
        for tool in hosted.LOCAL_ONLY_TOOLS.get(name, ()):
            with suppress(ToolError):
                server.remove_tool(tool)
        loaded[name] = server
    return loaded


def office(connectors, label=None):
    return hosted.Office({name: servers()[name] for name in connectors}, NoStore(), label=label, name="surface")


def offered(keys):
    """``offered_portals`` of a fictional office that has a login for exactly ``keys``."""

    def of(connector):
        wired = registry.CONNECTORS[connector].portals()
        return tuple(key for key in wired if key in keys) if wired else None

    return of


def systems(keys):
    return [name for name in COURTS if name == "djen" or any(portals.get(key).system == name for key in keys)]


def shown(served, enabled, keys, label=None, grants=None):
    """``(tools, instructions)`` as sent to a fictional office: the tools as wire JSON objects."""
    made = office(served, label)

    async def read():
        return await made.list_tools(), await made.instructions_for_caller() if label else ""

    marker = hosted.caller.set(({"id": "office-x", "connectors": list(enabled), "mode": "hosted"}, "user"))
    try:
        with mock.patch.object(hosted, "offered_portals", offered(keys)), credentials.scope("office-x", grants or {}):
            tools, instructions = asyncio.run(read())
    finally:
        hosted.caller.reset(marker)
    return [tool.model_dump(by_alias=True, exclude_none=True, mode="json") for tool in tools], instructions


def tribunais(profile):
    keys = PROFILES[profile]
    return shown(COURTS, systems(keys), keys, label="Jurisync Tribunais")


def connector(name):
    """One connector alone, every write granted (the largest list an office can get from it)."""
    grant = registry.CONNECTORS[name].write_grant
    return shown([name], [name], SAMPLE.get(name, ()), grants={grant: "true"} if grant else None)[0]


def protocolo_tools():
    async def read(server):
        return [
            hosted.announced(tool).model_dump(by_alias=True, exclude_none=True, mode="json")
            for tool in await server.list_tools()
        ]

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        store = Store(root / "store.sqlite")
        try:
            vault = Vault(root / "vault", b"\x00" * 32)
            files = artifacts.ArtifactStore(root / "artifacts")
            offices = access.OfficeCache(vault)
            initial = InitialDrafts(store, vault, files, hosted.caller, offices)
            server, _ = protocolo.create_server(
                store,
                vault,
                files,
                hosted.caller,
                oauth.Provider(store, "https://api.example.test"),
                offices=offices,
                initial=initial,
                uploads=FilingUploads("https://api.example.test", store, files),
            )
            return asyncio.run(read(server)), server.instructions
        finally:
            store.close()


def size(tools, instructions=""):
    """Characters of the compact JSON a client receives; a token is about four of them."""
    return len(json.dumps(tools, ensure_ascii=False, separators=(",", ":"))) + len(instructions)
