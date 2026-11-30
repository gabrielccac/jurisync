"""Every tool takes an annotation preset from core.mcp, and one rule for ciência holds in every portal."""

import inspect
import unittest

from jurisync import registry
from jurisync.core import mcp
from jurisync.workflows.filing import server as filing

# Opens acts or documents that may register a pending ciência. No portal refuses those reads (JURI-31), so the
# annotation is what tells the client the read can change the portal's state.
OPENS_DOCUMENTS = {
    "pje_read_documents",
    "pje_read_expediente_ato",
    "eproc_get_process",
    "tucujuris_get_process",
    "tucujuris_list_documents",
    "tucujuris_read_documents",
    "tucujuris_download_document",
    "jpe_read_documents",
    "jpe_download_document",
    "esaj_list_documents",
    "esaj_read_document",
    "esaj_download_document",
    "projudi_get_process",
    "projudi_list_documents",
    "projudi_read_documents",
    "projudi_download_document",
}


def all_tools():
    for name, connector in registry.CONNECTORS.items():
        module = __import__(connector.module, fromlist=["create_server"])
        options = {"allow_writes": True} if "allow_writes" in inspect.signature(module.create_server).parameters else {}
        server, _ = connector.load(**options)
        for tool in server._tool_manager.list_tools():
            yield name, tool
    for tool in filing.create_server()._tool_manager.list_tools():
        yield "filing", tool


class AnnotationsTest(unittest.TestCase):
    def test_every_tool_has_a_title_and_a_preset(self):
        for connector, tool in all_tools():
            with self.subTest(connector=connector, tool=tool.name):
                self.assertTrue(tool.title)
                self.assertIn(tool.annotations, mcp.PRESETS)

    def test_a_read_that_may_give_ciencia_is_never_a_plain_read(self):
        for connector, tool in all_tools():
            properties = tool.parameters.get("properties", {})
            with self.subTest(connector=connector, tool=tool.name):
                if tool.name in OPENS_DOCUMENTS:
                    self.assertEqual(tool.annotations, mcp.MAY_GIVE_CIENCIA)
                if tool.name in OPENS_DOCUMENTS or "save" in properties:
                    self.assertFalse(tool.annotations.read_only_hint)


if __name__ == "__main__":
    unittest.main()
