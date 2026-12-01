"""The hosted server's bounds: the requests' own work has threads no tool can take, and one office cannot run more than
its share of calls at once."""

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import anyio
import anyio.to_thread
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from jurisync.core import errors
from jurisync.hosted import limits
from jurisync.hosted.app import Office, caller
from jurisync.hosted.store import Store


class ControlThreadsTest(unittest.TestCase):
    def test_the_requests_work_runs_while_every_tool_thread_is_busy(self):
        async def main():
            tools = anyio.to_thread.current_default_thread_limiter()
            tools.total_tokens = 2
            release = threading.Event()
            async with anyio.create_task_group() as group:
                for _ in range(3):  # one more than the pool: a slow portal holds them all
                    group.start_soon(anyio.to_thread.run_sync, release.wait)
                await anyio.sleep(0.05)
                self.assertEqual(tools.available_tokens, 0)
                try:
                    with anyio.fail_after(5):
                        return await limits.in_control(lambda: threading.current_thread().name)
                finally:
                    release.set()

        self.assertTrue(anyio.run(main))

    def test_sizes_come_from_the_environment(self):
        async def main():
            limits.size_tool_threads()
            return limits.control().total_tokens, anyio.to_thread.current_default_thread_limiter().total_tokens

        self.assertEqual(anyio.run(main), (limits.CONTROL_THREADS, limits.TOOL_THREADS))
        with mock.patch.dict(os.environ, {"JURISYNC_CONTROL_THREADS": "3", "JURISYNC_TOOL_THREADS": "12"}):
            self.assertEqual(anyio.run(main), (3, 12))
        with mock.patch.dict(os.environ, {"JURISYNC_CONTROL_THREADS": "0", "JURISYNC_TOOL_THREADS": "muitas"}):
            self.assertEqual(anyio.run(main), (1, limits.TOOL_THREADS))


class OfficeCallsTest(unittest.TestCase):
    def test_an_office_waits_for_one_of_its_calls_and_then_gives_up(self):
        async def main():
            calls, order = limits.OfficeCalls(limit=2, wait=0.2), []
            leave = anyio.Event()

            async def one(tenant, name, until=None):
                try:
                    async with calls.slot(tenant):
                        order.append(name)
                        await (until or leave).wait()
                except limits.OfficeBusy as busy:
                    order.append((name, busy.running, busy.limit))

            first = anyio.Event()
            async with anyio.create_task_group() as group:
                group.start_soon(one, "office-a", "a1", first)
                group.start_soon(one, "office-a", "a2")
                await anyio.sleep(0.01)
                self.assertEqual((calls.running("office-a"), calls.running()), (2, 2))
                group.start_soon(one, "office-a", "a3")  # refused after the wait
                group.start_soon(one, "office-b", "b1")  # another office has its own places
                await anyio.sleep(0.4)
                self.assertEqual(order, ["a1", "a2", "b1", ("a3", 2, 2)])
                group.start_soon(one, "office-a", "a4")  # waits, and gets the place a1 leaves
                await anyio.sleep(0.05)
                first.set()
                await anyio.sleep(0.05)
                self.assertEqual(order[-1], "a4")
                leave.set()
            return calls.running(), calls._running, calls._ended

        self.assertEqual(anyio.run(main), (0, {}, {}))


class OfficeLimitTest(unittest.TestCase):
    """An Office whose only tool stays in a portal until the test lets it go."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = Store(Path(self.directory.name) / "store.sqlite")
        self.addCleanup(self.store.close)

    def test_a_call_past_the_limit_is_a_busy_error_and_is_recorded(self):
        async def main():
            leave, started = anyio.Event(), []
            server = MCPServer("alpha")

            @server.tool(name="alpha_slow")
            async def slow() -> str:
                started.append(1)
                await leave.wait()
                return "done"

            office = Office({"alpha": server}, self.store, running=limits.OfficeCalls(limit=2, wait=0.1))
            results = []

            async def call(tenant):
                marker = caller.set(({"id": tenant, "connectors": ["alpha"], "mode": "hosted"}, "u@x.test"))
                try:
                    results.append((tenant, await office.call_tool("alpha_slow", {})))
                except ToolError as error:
                    results.append((tenant, str(error)))
                finally:
                    caller.reset(marker)

            async with anyio.create_task_group() as group:
                for tenant in ("office-a", "office-a", "office-a", "office-b"):
                    group.start_soon(call, tenant)
                # Waits for the refusal and the three started calls, not a fixed time: a loaded machine (xdist) is slow.
                with anyio.fail_after(10):
                    while not (results and len(started) == 3):
                        await anyio.sleep(0.02)
                await anyio.sleep(0.2)  # room for a wrong fourth start or second refusal to show up
                self.assertEqual(len(started), 3)  # two of office-a and office-b's; the third was never started
                ((tenant, refused),) = results
                leave.set()
            return tenant, refused, results

        tenant, refused, results = anyio.run(main)
        self.assertEqual(tenant, "office-a")
        self.assertEqual(errors.code_of(refused), "busy")
        self.assertIn("2 calls of this office are already running (limit 2); this one was not started", refused)
        self.assertIn("Próximo passo: espere uma das chamadas em andamento terminar e chame de novo", refused)
        self.assertIn("retryable=true · quem resolve: agente", refused)
        self.assertEqual(len(results), 4)
        logged = self.store.calls("office-a")
        self.assertEqual(sorted(row["error_code"] for row in logged), ["", "", "busy"])
        self.assertEqual([row["ok"] for row in self.store.calls("office-b")], [1])
