"""The private names of the MCP SDK the hosted server leans on. An SDK upgrade that renames one fails here, by name,
instead of at the first request of an office (``hosted/app.py``: ``portal_field``, ``Office``; ``portals.py``)."""

import asyncio
import inspect
import unittest

from mcp.server.mcpserver import MCPServer

from jurisync.hosted.app import PORTAL_HELP, Office, offer, portal_field


def connector():
    server = MCPServer("fake")

    @server.tool(name="fake_read")
    def read(portal: str = "tribunal-a", number: str = "") -> str:
        """Reads one thing."""
        return portal + number

    return server


class SdkPrivateApiTest(unittest.TestCase):
    def test_tool_input_schema_gives_the_properties_of_a_tool_by_name(self):
        self.assertEqual(list(inspect.signature(MCPServer._tool_input_schema).parameters), ["self", "name"])
        schema = connector()._tool_input_schema("fake_read")
        self.assertEqual(set(schema["properties"]), {"portal", "number"})
        self.assertEqual(schema["properties"]["portal"]["default"], "tribunal-a")
        self.assertIsNone(connector()._tool_input_schema("fake_unknown"))
        self.assertEqual(portal_field(connector(), "fake_read")["default"], "tribunal-a")

    def test_tool_manager_names_the_tools_and_list_tools_gives_what_office_copies_per_office(self):
        server = connector()
        self.assertEqual([tool.name for tool in server._tool_manager.list_tools()], ["fake_read"])
        (tool,) = asyncio.run(server.list_tools())
        self.assertEqual(tool.description, "Reads one thing.")
        self.assertIn("portal", tool.input_schema["properties"])
        field = {"enum": ["tribunal-a", "tribunal-b"], "default": "tribunal-a"}
        narrowed = offer(tool, field, ("tribunal-b",))
        self.assertEqual(narrowed.input_schema["properties"]["portal"], {"type": "string", "description": PORTAL_HELP})
        self.assertIn("portal", narrowed.input_schema["required"])
        self.assertNotIn("enum", tool.input_schema["properties"]["portal"])  # the shared tool is untouched

    def test_the_sdk_asks_office_for_the_schema_through_the_method_it_overrides(self):
        office = Office({"fake": connector()}, None, name="office")
        self.assertEqual(office.owner, {"fake_read": "fake"})
        lookup = office._lowlevel_server.get_tool_input_schema
        self.assertEqual(lookup.__func__, Office._tool_input_schema)
        self.assertEqual(set(lookup("fake_read")["properties"]), {"portal", "number"})
        self.assertIsNone(lookup("fake_unknown"))

    def test_the_public_pieces_office_builds_on_are_still_there(self):
        server = connector()
        self.assertIsInstance(Office({"fake": server}, None, name="office", label="Office").middleware, list)
        server.remove_tool("fake_read")
        self.assertEqual(server._tool_manager.list_tools(), [])
