"""Size guard of what a client loads at connect: tools/list per connector and /tribunais (tools + instructions) for
three fictional offices. The ceilings are the sizes measured when each was last lowered (JURI-37, section 5, step 0).

A test that fails here means the surface grew: shorten the description or schema you added. Raise a ceiling only for
a new tool or parameter an office needs, and say so in the PR; lower it when your change shrinks the surface.
"""

import os
import unittest
from typing import Any
from unittest import mock

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, ValidationError
from starlette.testclient import TestClient

from jurisync import registry
from jurisync.hosted.app import build_app

from . import surface
from .test_office_endpoint import OfficeCase
from .test_signin_security import BASE

# Characters of compact JSON (about four per token).
CONNECTOR_CEILINGS = {
    "pje": 19443,
    "eproc": 22488,
    "esaj": 15300,
    "projudi": 17015,
    "stj": 8439,
    "tucujuris": 6856,
    "jpe": 4851,
    "tjnet": 2423,
    "djen": 7183,
    "advbox": 25948,
    "juridiq": 49367,
}
# /tribunais/mcp: (tools, characters of tools/list plus the initialize instructions).
TRIBUNAIS_CEILINGS = {"pequeno": (13, 26861), "medio": (23, 50445), "grande": (41, 86033)}


class ToolSurfaceTest(unittest.TestCase):
    def test_every_connector_has_a_ceiling(self):
        self.assertEqual(set(CONNECTOR_CEILINGS), set(registry.CONNECTORS))

    def test_tools_list_of_each_connector_stays_under_its_ceiling(self):
        for name, ceiling in CONNECTOR_CEILINGS.items():
            with self.subTest(connector=name):
                self.assertLessEqual(surface.size(surface.connector(name)), ceiling)

    def test_tribunais_stays_under_its_ceiling_for_three_office_sizes(self):
        for profile, (count, ceiling) in TRIBUNAIS_CEILINGS.items():
            with self.subTest(profile=profile):
                tools, instructions = surface.tribunais(profile)
                self.assertLessEqual(len(tools), count)
                self.assertLessEqual(surface.size(tools, instructions), ceiling)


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

        with (
            mock.patch.dict(os.environ, self.environment),
            mock.patch("jurisync.hosted.app.TENANT_READY", ("alpha",)),
        ):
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

        with (
            mock.patch.dict(os.environ, self.environment),
            mock.patch("jurisync.hosted.app.TENANT_READY", ("alpha",)),
        ):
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
