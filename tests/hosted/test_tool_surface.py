"""Size guard of what a client loads at connect: tools/list per connector and /tribunais (tools + instructions) for
three fictional offices. The ceilings are the sizes measured when each was last lowered (JURI-37, section 5, step 0).

A test that fails here means the surface grew: shorten the description or schema you added. Raise a ceiling only for
a new tool or parameter an office needs, and say so in the PR; lower it when your change shrinks the surface.
"""

import os
import unittest
from unittest import mock

from mcp.server.mcpserver import MCPServer
from pydantic import ValidationError
from starlette.testclient import TestClient

from jurisync import registry
from jurisync.hosted.app import build_app

from . import surface
from .test_office_endpoint import OfficeCase
from .test_signin_security import BASE

# Characters of compact JSON (about four per token).
CONNECTOR_CEILINGS = {
    "pje": 20228,
    "eproc": 23512,
    "esaj": 16303,
    "projudi": 17853,
    "stj": 9140,
    "tucujuris": 7493,
    "jpe": 5450,
    "tjnet": 2830,
    "djen": 7670,
    "advbox": 28050,
    "juridiq": 52449,
}
# /tribunais/mcp: (tools, characters of tools/list plus the initialize instructions).
TRIBUNAIS_CEILINGS = {"pequeno": (13, 28133), "medio": (23, 52741), "grande": (41, 90170)}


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
