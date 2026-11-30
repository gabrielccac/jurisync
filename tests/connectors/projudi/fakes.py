"""Fakes shared by the Projudi tests: answers, a session that answers by route, a wired portal and the MCP server."""

import asyncio
import dataclasses
import os
from types import SimpleNamespace
from unittest import mock

from mcp.client.client import Client

from jurisync import portals
from jurisync.connectors.projudi import server
from jurisync.core.session_pool import SessionPool


def response(status=200, text="", location="", url="", encoding="utf-8"):
    headers = {"Location": location} if location else {}
    content = text.encode(encoding)
    return SimpleNamespace(
        status_code=status,
        headers=headers,
        text=text,
        content=content,
        url=url,
        iter_content=lambda chunk_size=None: iter([content]),
        close=lambda: None,
    )


def page(html, status=200):
    content = html.encode("utf-8") if isinstance(html, str) else html
    return mock.Mock(status_code=status, content=content, headers={})


class FakeSession:
    """Answers each request with ``routes(method, url, kwargs)`` and records it."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def _answer(self, method, url, kwargs):
        self.calls.append((method, url, kwargs))
        result = self.routes(method, url, kwargs)
        result.url = result.url or url
        return result

    def get(self, url, **kwargs):
        return self._answer("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._answer("POST", url, kwargs)

    def request(self, method, url, **kwargs):
        return self._answer(method, url, kwargs)

    def posts(self):
        return [call for call in self.calls if call[0] == "POST"]


def override(routes, matches, text, encoding="utf-8"):
    """``routes`` answering ``text`` to every URL that ``matches``."""

    def changed(method, url, kwargs):
        return response(200, text, encoding=encoding) if matches(url) else routes(method, url, kwargs)

    return changed


def wire(test, key, env):
    test.enterContext(mock.patch.dict(portals.PORTALS, {key: dataclasses.replace(portals.PORTALS[key], wired=True)}))
    test.enterContext(mock.patch.dict(os.environ, env))


def serve(test, login=lambda portal: object()):
    pool = SessionPool(login=login, refresh=lambda portal, s: s, close=lambda s: None)
    test.enterContext(mock.patch.object(server, "sessions", pool))


def call_tool(name, arguments):
    async def run():
        async with Client(server.create_server()) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(run())


def list_tools(keys=None):
    async def run():
        async with Client(server.create_server(keys)) as client:
            return {tool.name: tool for tool in (await client.list_tools()).tools}

    return asyncio.run(run())
