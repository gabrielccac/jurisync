"""Shared fakes for the offline ADVBOX tests."""

import asyncio
import contextlib
from unittest import mock

from mcp.client.client import Client

from jurisync.connectors.advbox import server
from jurisync.connectors.advbox.session import AdvboxSession

WRITE_ENV = {"ADVBOX_ALLOW_WRITES": "true", "ADVBOX_UPLOAD_FOLDER": "files/temp/216759"}


def tool(name):
    """The function behind an ADVBOX tool, called directly."""
    return server.create_server()._tool_manager.get_tool(name).fn


def listed_tools():
    """The ADVBOX tools as an MCP client lists them, by name."""

    async def run():
        async with Client(server.create_server()) as client:
            return {tool.name: tool for tool in (await client.list_tools()).tools}

    return asyncio.run(run())


def fake_session(exclusive=False):
    """A spec'd session mock that runs handlers on itself, optionally with a no-op exclusive section."""
    session = mock.Mock(spec=AdvboxSession)
    session.using.side_effect = lambda handler: handler(session)
    if exclusive:
        session.exclusive.side_effect = lambda: contextlib.nullcontext(session)
    return session
