"""Size guard of what a client loads at connect: tools/list per connector and /tribunais (tools + instructions) for
three fictional offices. The ceilings are the sizes measured when each was last lowered (JURI-37, section 5, step 0).

A test that fails here means the surface grew: shorten the description or schema you added. Raise a ceiling only for
a new tool or parameter an office needs, and say so in the PR; lower it when your change shrinks the surface.
"""

import json
import os
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, ValidationError
from starlette.testclient import TestClient

from contracts.export import ROOT
from jurisync import registry
from jurisync.core import ciencia, intimacao, responses
from jurisync.core.mcp import JurisyncServer
from jurisync.hosted.app import PORTAL_HELP, PORTAL_NOTE, build_app

from . import surface
from .test_office_endpoint import OfficeCase
from .test_signin_security import BASE, PASSWORD

# Characters of compact JSON (about four per token).
CONNECTOR_CEILINGS = {
    "pje": 15913,  # + pje_create_draft_handoff, listed only with PJE_ALLOW_DRAFT_WRITES
    "eproc": 16991,
    "esaj": 14730,
    "projudi": 13311,
    "stj": 6525,
    "tucujuris": 6106,
    "jpe": 4662,
    "tjnet": 3263,
    "djen": 7183,
    "jte": 4379,
    "advbox": 66305,
    "juridiq": 57479,
}
# /tribunais/mcp: (tools, characters of tools/list plus the initialize instructions).
TRIBUNAIS_CEILINGS = {"pequeno": (13, 23632), "medio": (23, 41018), "grande": (43, 69494)}


# Each ceiling is the size measured; the test allows this much over it, so a reworded sentence or a change in the
# SDK's serialization does not break it, while real growth (a new parameter, a long description) still does.
SLACK = 1.03


class ToolSurfaceTest(unittest.TestCase):
    def test_every_connector_has_a_ceiling(self):
        self.assertEqual(set(CONNECTOR_CEILINGS), set(registry.CONNECTORS))

    def test_tools_list_of_each_connector_stays_under_its_ceiling(self):
        for name, ceiling in CONNECTOR_CEILINGS.items():
            with self.subTest(connector=name):
                self.assertLessEqual(surface.size(surface.connector(name)), ceiling * SLACK)

    def test_tribunais_stays_under_its_ceiling_for_three_office_sizes(self):
        for profile, (count, ceiling) in TRIBUNAIS_CEILINGS.items():
            with self.subTest(profile=profile):
                tools, instructions = surface.tribunais(profile)
                self.assertLessEqual(len(tools), count)
                self.assertLessEqual(surface.size(tools, instructions), ceiling * SLACK)


class ProtocoloToolSurfaceTest(OfficeCase):
    def test_protocolo_tools_match_snapshot(self):
        root = Path(self.directory.name)
        profile = root / "office-p"
        profile.mkdir()
        (profile / "settings.toml").write_text("[hosted]\nprotocolo = true\n", encoding="utf-8")
        self.store.add_tenant("office-p", "P1", customer="office-p", connectors=())
        self.store.add_user("user@office-p.test", "office-p", PASSWORD)
        path = "/protocolo/mcp"
        with mock.patch.dict(os.environ, {"JURISYNC_CUSTOMERS_DIR": str(root), **self.environment}):
            with TestClient(self.app, base_url=BASE) as client:
                token = self.token(client, "user@office-p.test", resource=f"{BASE}{path}")
                tools = self.mcp(client, token, path)("tools/list")["result"]["tools"]
        snapshot = (ROOT / "mcp" / "hosted-protocolo.json").read_text(encoding="utf-8")
        self.assertEqual(sorted(tools, key=lambda tool: tool["name"]), json.loads(snapshot)["tools"])


class RetiredArgumentTest(OfficeCase):
    """acknowledgeCiencia left the schema of the 16 tools that took it (JURI-37 S1). An agent that learned it before
    still sends it: the call must run, with no validation error and no note."""

    def test_no_tool_declares_it_and_every_tool_still_takes_it(self):
        for name, server in surface.servers().items():
            for tool in server._tool_manager.list_tools():
                with self.subTest(connector=name, tool=tool.name):
                    self.assertNotIn("acknowledgeCiencia", tool.parameters.get("properties", {}))
                    self.assertNotIn("acknowledgeCiencia", tool.description or "")
                    try:
                        arguments = tool.fn_metadata.validate_arguments({"acknowledgeCiencia": True})
                    except ValidationError as error:  # the tool's own required arguments are missing, nothing else
                        self.assertEqual({item["type"] for item in error.errors()}, {"missing"})
                    else:
                        self.assertNotIn("acknowledgeCiencia", arguments)

    def test_a_call_with_it_runs_over_http_as_if_it_were_not_sent(self):
        server = MCPServer("alpha")

        @server.tool(name="alpha_read_documents")
        def read(number: str) -> dict:
            return {"number": number}

        with mock.patch.dict(os.environ, self.environment):
            app, _ = build_app(BASE, self.store, self.vault, ["alpha"], load=lambda name: (server, None))
        with TestClient(app, base_url=BASE) as client:
            send = self.mcp(client, self.token(client, resource=f"{BASE}/mcp"))
            for value in (True, False, None, "sim"):
                result = self.call(send, "alpha_read_documents", {"number": "1", "acknowledgeCiencia": value})
                self.assertFalse(result.get("isError"), result)
                self.assertEqual(self.data(result), {"number": "1"})


class Counters(BaseModel):
    pending: int


class OutputSchemaTest(OfficeCase):
    """The schema ``-> dict`` yields ("an object") is not announced (JURI-37 S3); a typed one is, and the answers keep
    their structured content either way."""

    def test_no_listed_tool_announces_a_schema_without_properties(self):
        for name in registry.CONNECTORS:
            for tool in surface.connector(name):
                with self.subTest(tool=tool["name"]):
                    self.assertTrue(tool.get("outputSchema", {"properties": 1}).get("properties"))

    def test_a_typed_schema_stays_and_structured_content_is_still_returned(self):
        server = MCPServer("alpha")

        @server.tool(name="alpha_get_process")
        def get_process(number: str) -> dict[str, Any]:
            return {"number": number}

        @server.tool(name="alpha_get_counters")
        def get_counters() -> Counters:
            return Counters(pending=2)

        with mock.patch.dict(os.environ, self.environment):
            app, _ = build_app(BASE, self.store, self.vault, ["alpha"], load=lambda name: (server, None))
        with TestClient(app, base_url=BASE) as client:
            send = self.mcp(client, self.token(client, resource=f"{BASE}/mcp"))
            tools = {tool["name"]: tool for tool in send("tools/list")["result"]["tools"]}
            self.assertNotIn("outputSchema", tools["alpha_get_process"])
            self.assertEqual(tools["alpha_get_counters"]["outputSchema"]["properties"]["pending"]["type"], "integer")
            self.assertEqual(
                self.call(send, "alpha_get_process", {"number": "1"})["structuredContent"], {"number": "1"}
            )
            self.assertEqual(self.call(send, "alpha_get_counters")["structuredContent"], {"pending": 2})
        self.assertIsNotNone(server._tool_manager.get_tool("alpha_get_process").output_schema)  # never in place


RULES = (ciencia.RULE, intimacao.RULE, responses.ENVELOPE_RULE, responses.DATES_RULE)


class DescriptionsTest(unittest.TestCase):
    """JURI-37 S2 and step 2: a description has three short blocks (what and when; what changes the cost; what the
    answer brings) and a ceiling; what every tool would repeat is said once, in the instructions."""

    CEILING = 800

    def test_no_listed_description_passes_the_ceiling(self):
        for name in registry.CONNECTORS:
            for tool in surface.connector(name):
                with self.subTest(tool=tool["name"]):
                    description = (tool.get("description") or "").partition(PORTAL_NOTE)[0]  # the office's keys
                    self.assertLessEqual(len(description), self.CEILING)

    def test_every_tool_that_opens_the_process_says_it_may_give_ciencia(self):
        for name in ("projudi_get_process", "projudi_list_documents"):
            tool = next(tool for tool in surface.connector("projudi") if tool["name"] == name)
            self.assertIn(
                "opening the process itself may register a pending ciência (never observed", tool["description"]
            )

    def test_no_tool_repeats_a_rule_the_instructions_give(self):
        for name in registry.CONNECTORS:
            for tool in surface.connector(name):
                for rule in RULES:
                    self.assertNotIn(rule, tool.get("description") or "", tool["name"])

    def test_a_listed_portal_is_a_plain_string_and_each_system_names_the_keys_once(self):
        tools, _ = surface.tribunais("grande")
        chosen, noted = 0, {}
        for tool in tools:
            field = tool["inputSchema"]["properties"].get("portal")
            description = tool.get("description") or ""
            self.assertNotIn(".jus.br", description, tool["name"])  # keys only, no hosts
            if PORTAL_NOTE in description:
                system = tool["name"].split("_")[0]
                self.assertNotIn(system, noted)  # once per system
                noted[system] = description.partition(PORTAL_NOTE)[2]
            if field is None or "const" in field:
                continue
            chosen += 1
            self.assertEqual({key: value for key, value in field.items() if key != "default"},
                             {"type": "string", "description": PORTAL_HELP})  # fmt: skip
            if "default" in field:
                self.assertIn(field["default"], surface.PROFILES["grande"])
            else:
                self.assertIn("portal", tool["inputSchema"]["required"])
        self.assertGreater(chosen, 30)
        self.assertEqual(set(noted), {"pje", "eproc", "esaj", "projudi"})
        self.assertEqual(noted["projudi"], "tjgo-1g.")
        self.assertTrue(noted["pje"].startswith("trf1-1g, trf1-2g,"))


class InstructionsTest(unittest.TestCase):
    def test_tribunais_gives_the_office_its_portals_and_each_rule_once(self):
        _, text = surface.tribunais("medio")
        for key in surface.PROFILES["medio"]:
            self.assertRegex(text, rf"[ ,]{key}[,;.]")
        self.assertIn("PJe: trf1-1g, trf1-2g,", text)
        self.assertIn("Eproc: trf4-1g-sc,", text)
        for foreign in ("tjsp-esaj", "tjgo-1g", "trt4-1g", "tjpe-1g", "e-SAJ", "Projudi"):
            self.assertNotIn(foreign, text)
        for rule in RULES:
            self.assertEqual(text.count(rule), 1)

    def test_a_system_without_those_tools_gets_no_such_rule(self):
        _, text = surface.shown(["djen"], ["djen"], (), label="Jurisync DJEN")
        self.assertTrue(text.startswith("Jurisync DJEN: DJEN."))
        self.assertNotIn("Portals of your office", text)
        self.assertNotIn(ciencia.RULE, text)
        self.assertNotIn(intimacao.RULE, text)

    def test_a_local_server_gives_the_rules_its_descriptions_name(self):
        """Outside the hosted app (stdio, jurisync-http) the connector server itself carries them."""
        reads, plain, own = (
            JurisyncServer("reads"),
            JurisyncServer("plain"),
            JurisyncServer("own", instructions="Mine."),
        )
        for server in (reads, own):
            server.add_tool(
                lambda: "x", name="x_read_documents", description=f"Read. {ciencia.NOTICE}. {responses.DATES}"
            )
        plain.add_tool(lambda: "x", name="x_ping", description="Answer x.")
        for server in (reads, plain, own):
            server.streamable_http_app()
        self.assertIn(ciencia.RULE, reads.instructions)
        self.assertIn(responses.DATES_RULE, reads.instructions)
        self.assertNotIn(intimacao.RULE, reads.instructions)
        self.assertIsNone(plain.instructions)
        self.assertEqual(own.instructions, "Mine.")
