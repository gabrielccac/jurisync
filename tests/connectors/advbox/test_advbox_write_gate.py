"""The ADVBOX MCP server exposes writes by default and refuses mutations after an office opts out."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp.client.client import Client

from jurisync import registry
from jurisync.connectors.advbox import server, session
from jurisync.connectors.advbox.session import AdvboxSession
from jurisync.core import credentials
from tests.connectors.advbox.helpers import listed_tools

WRITE_CALLS = {
    "advbox_create_folder": {"customerId": "1", "name": "Pasta"},
    "advbox_upload_files": {"customerId": "1", "folder": "Pasta", "files": ["a.pdf"]},
    "advbox_create_task": {"lawsuitId": "1", "tasksId": "1", "guests": [1], "date": "2026-11-30", "comments": "x"},
    "advbox_update_task": {"postId": "1", "comments": "x"},
    "advbox_complete_task": {"postId": "1"},
    "advbox_delete_task": {"postId": "1"},
    "advbox_update_lawsuit_stage": {"lawsuitId": "1", "stageId": "3"},
    "advbox_create_customer": {"name": "Cliente Ficticio", "originId": "1"},
    "advbox_update_customer": {"customerId": "1", "changes": {"notes": "x"}},
    "advbox_create_lawsuit": {
        "customerIds": [1],
        "groupId": 1,
        "actionTypeId": 1,
        "stageId": 3,
        "subStageId": 1,
    },
    "advbox_update_lawsuit": {"lawsuitId": "1", "changes": {"notes": "x"}},
    "advbox_create_movement": {"lawsuitId": "1", "date": "2026-12-10", "text": "Andamento de teste fictício"},
    "advbox_delete_movement": {"lawsuitId": "1", "movementId": "1"},
    "advbox_update_file": {"customerId": "1", "kind": "file", "target": "1", "newName": "Novo"},
    "advbox_delete_file": {"customerId": "1", "kind": "file", "target": "1"},
    "advbox_create_template": {"name": "Teste", "body": "Texto", "areaId": "4"},
    "advbox_update_template": {"templateId": "100", "name": "Novo"},
    "advbox_create_document": {"templateId": "100", "customerId": "10000001", "outputs": ["advbox"]},
    "advbox_update_archive": {"kind": "customer", "id": "1", "archived": True},
    "advbox_create_comment": {"lawsuitId": "1", "comments": "x"},
    "advbox_create_workflow": {"name": "x", "tasks": [{"taskTypeId": 1, "userId": 1, "days": 1}]},
    "advbox_update_workflow": {"workflowId": "1", "name": "x"},
    "advbox_create_transaction": {
        "entryType": "expense",
        "accountId": 1,
        "costCenterId": 1,
        "categoryId": 1,
        "amount": "0.01",
        "dueDate": "2027-12-31",
    },
}
# Not ADVBOX writes: the device check changes the account's trusted devices only; the others save files locally.
NOT_GATED = {"advbox_verify_device", "advbox_download_file", "advbox_download_folder", "advbox_save_folder"}


class WriteGateTest(unittest.TestCase):
    def setUp(self):
        self.sent = []

        def send(session, method, url, **_):
            self.sent.append((method, url))
            raise ConnectionError("offline test: no request may leave")

        self.enterContext(mock.patch.object(AdvboxSession, "_send", send))
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(session, "STATE_DIR", Path(directory)))  # no stored cookie is ever read
        self.enterContext(
            mock.patch.dict(
                os.environ,
                {
                    "ADVBOX_EMAIL": "offline@example.invalid",
                    "ADVBOX_PASSWORD": "offline-only",
                    "ADVBOX_SESSION_FILE": str(Path(directory) / "session.json"),
                    "JURISYNC_DOCUMENTS_DIR": directory,
                    "ADVBOX_UPLOAD_FOLDER": directory,
                },
            )
        )

    def call_all(self):
        async def run():
            async with Client(server.create_server()) as client:
                return {name: await client.call_tool(name, arguments) for name, arguments in WRITE_CALLS.items()}

        return asyncio.run(run())

    def test_the_gated_tools_are_every_advbox_write(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("ADVBOX_ALLOW_WRITES", None)
            writes = {tool.name for tool in listed_tools().values() if not tool.annotations.read_only_hint} - NOT_GATED
        self.assertEqual(writes, set(WRITE_CALLS))
        self.assertEqual(writes | {"advbox_upload_link"}, registry.CONNECTORS["advbox"].write_tools)

    def test_opt_out_hides_and_refuses_every_write_before_any_request(self):
        for scope in (
            mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}),
            credentials.scope("office-a", {"ADVBOX_ALLOW_WRITES": " FALSE "}),
        ):
            with scope:
                self.assertFalse(set(WRITE_CALLS) & listed_tools().keys())
                for name, result in self.call_all().items():
                    with self.subTest(tool=name):
                        self.assertTrue(result.is_error)
                        self.assertIn("ADVBOX_ALLOW_WRITES=true", result.content[0].text)
        self.assertEqual(self.sent, [])

    def test_the_default_allows_the_same_calls(self):
        office = {
            "ADVBOX_EMAIL": "b@example.invalid",
            "ADVBOX_PASSWORD": "offline-only",
            "ADVBOX_DEVICE_ID": "offline-device",
        }
        with mock.patch.dict(os.environ, {"ADVBOX_ALLOW_WRITES": "false"}):
            for flag in ({}, {"ADVBOX_ALLOW_WRITES": ""}, {"ADVBOX_ALLOW_WRITES": "true"}):
                with credentials.scope("office-b", {**office, **flag}):
                    self.assertLessEqual(WRITE_CALLS.keys(), listed_tools().keys())
                    for name, result in self.call_all().items():
                        with self.subTest(flag=flag, tool=name):
                            self.assertNotIn("ADVBOX_ALLOW_WRITES", result.content[0].text if result.is_error else "")
                    self.assertTrue(self.sent)  # the calls went on to log in, which this test blocks
                    self.sent.clear()


if __name__ == "__main__":
    unittest.main()
