"""Export the offline contracts from a repository checkout."""

import asyncio
import json
import re
from pathlib import Path
from typing import is_typeddict

from pydantic import TypeAdapter

from jurisync import portals, registry
from jurisync.core import contracts, credentials
from jurisync.workflows.filing import server as filing
from tests.hosted import surface

ROOT = Path(__file__).resolve().parent
REGENERATE = "uv run python -m contracts.export"
OPENAPI = ROOT / "http" / "openapi.json"
CNJ_EXAMPLE = re.compile(r"\b\d{7}-(?!00)\d{2}(\.\d{4}\.\d\.\d{2}\.\d{4})\b")


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def mcp_snapshot(tools, instructions):
    # Keep identifiers from parameter examples out of the committed snapshots.
    filing_examples = {"profile": "p1", "runId": "p1-2026-10-16"}
    for tool in tools:
        for name, field in tool["inputSchema"].get("properties", {}).items():
            if isinstance(field, dict) and (description := field.get("description")):
                description = CNJ_EXAMPLE.sub(r"0000001-00\1", description)
                if tool["name"].startswith("filing_") and name in filing_examples:
                    description = re.sub(r"(?<=e\.g\. ')[^']+(?=')", filing_examples[name], description)
                field["description"] = description
    return json_bytes({"instructions": instructions, "tools": sorted(tools, key=lambda tool: tool["name"])})


def local_tools(server):
    # Building the HTTP transport announces the same local instructions as stdio without starting a server.
    server.streamable_http_app()
    return [tool.model_dump(by_alias=True, exclude_none=True, mode="json") for tool in asyncio.run(server.list_tools())]


def mcp_snapshots():
    snapshots = {}
    grants = {
        connector.write_grant: "true"
        for connector in registry.CONNECTORS.values()
        if connector.write_grant and not connector.write_default
    }
    with credentials.scope("contract", grants):
        for name, connector in registry.CONNECTORS.items():
            server, _ = connector.load()
            if name in {"pje", "eproc", "esaj", "projudi"}:
                portals.offer_portals(server, connector.portals())
            snapshots[f"local-{name}.json"] = mcp_snapshot(local_tools(server), server.instructions)

        server = filing.create_server()
        snapshots["local-filing.json"] = mcp_snapshot(local_tools(server), server.instructions)

        for name, connector in registry.CONNECTORS.items():
            tools, instructions = surface.shown(
                [name], [name], surface.SAMPLE.get(name, ()), label=f"Jurisync {connector.label}", grants=grants
            )
            snapshots[f"hosted-{name}.json"] = mcp_snapshot(tools, instructions)
        for profile in surface.PROFILES:
            snapshots[f"hosted-tribunais-{profile}.json"] = mcp_snapshot(*surface.tribunais(profile))
        snapshots["hosted-protocolo.json"] = mcp_snapshot(*surface.protocolo_tools())
    return snapshots


def response_snapshots():
    return {
        f"{name}.json": json_bytes(TypeAdapter(shape).json_schema())
        for name, shape in vars(contracts).items()
        if is_typeddict(shape) and shape.__module__ == contracts.__name__
    }


def main():
    openapi = json.loads(OPENAPI.read_text(encoding="utf-8"))
    for group, snapshots in (("mcp", mcp_snapshots()), ("responses", response_snapshots())):
        directory = ROOT / group
        directory.mkdir(exist_ok=True)
        for name, content in snapshots.items():
            (directory / name).write_bytes(content)
        for path in directory.glob("*.json"):
            if path.name not in snapshots:
                path.unlink()
    OPENAPI.write_bytes(json_bytes(openapi))


if __name__ == "__main__":
    main()
