"""A stop or a deploy lets the calls in progress end: the server stops taking connections and waits for them."""

import asyncio
import os
import re
import socket
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import uvicorn
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from jurisync.hosted import cli

UNIT = Path(__file__).resolve().parents[2] / "deploy" / "systemd" / "jurisync-hosted.service"


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class ServeTest(unittest.TestCase):
    def test_serve_gives_the_calls_in_progress_time_to_end(self):
        args = SimpleNamespace(
            base_url="https://mcp.test", host="127.0.0.1", port=8080, connectors=None, open_tenant=None
        )
        store = mock.MagicMock()
        store.__enter__.return_value = store
        with (
            mock.patch.object(cli, "open_store", return_value=store),
            mock.patch.object(cli, "open_vault"),
            mock.patch.object(cli, "missing_profiles", return_value=[]),
            mock.patch("jurisync.core.http.enable_request_logging"),
            mock.patch("jurisync.hosted.app.build_app", return_value=(object(), [])),
            mock.patch("uvicorn.run") as run,
        ):
            cli.serve(args)
            self.assertEqual(run.call_args.kwargs["timeout_graceful_shutdown"], cli.SHUTDOWN_SECONDS)
            with mock.patch.dict(os.environ, {"JURISYNC_SHUTDOWN_SECONDS": "30"}):
                cli.serve(args)
            self.assertEqual(run.call_args.kwargs["timeout_graceful_shutdown"], 30)
            with mock.patch.dict(os.environ, {"JURISYNC_SHUTDOWN_SECONDS": "logo"}):
                cli.serve(args)
            self.assertEqual(run.call_args.kwargs["timeout_graceful_shutdown"], cli.SHUTDOWN_SECONDS)

    def test_systemd_waits_longer_than_the_server(self):
        unit = UNIT.read_text(encoding="utf-8")
        stop = int(re.search(r"^TimeoutStopSec=(\d+)$", unit, re.MULTILINE).group(1))
        self.assertGreater(stop, cli.SHUTDOWN_SECONDS)
        self.assertRegex(unit, r"(?m)^KillSignal=SIGTERM$")


class GracefulStopTest(unittest.TestCase):
    """uvicorn with the server's setting: a stop during a slow call ends it with its answer, and takes no new one."""

    def test_a_call_in_progress_ends_with_its_answer(self):
        async def main():
            started, release = asyncio.Event(), asyncio.Event()

            async def slow(_request):
                started.set()
                await release.wait()
                return PlainTextResponse("done")

            port = free_port()
            config = uvicorn.Config(
                Starlette(routes=[Route("/slow", slow)]),
                host="127.0.0.1",
                port=port,
                log_level="warning",
                timeout_graceful_shutdown=cli.SHUTDOWN_SECONDS,
            )
            server = uvicorn.Server(config)
            serving = asyncio.create_task(server.serve())
            while not server.started:
                await asyncio.sleep(0.01)

            def get(timeout):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/slow", timeout=timeout) as answer:
                    return answer.status, answer.read().decode()

            call = asyncio.create_task(asyncio.to_thread(get, 10))
            await asyncio.wait_for(started.wait(), 5)
            server.should_exit = True  # what uvicorn's SIGTERM handler sets
            await asyncio.sleep(0.3)
            self.assertFalse(serving.done())  # still waiting for the call
            with self.assertRaises(OSError):
                await asyncio.to_thread(get, 2)  # no new connection is taken
            release.set()
            answer = await call
            await asyncio.wait_for(serving, 10)
            return answer

        self.assertEqual(asyncio.run(main()), (200, "done"))
