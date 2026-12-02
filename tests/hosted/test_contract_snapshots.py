import json
from unittest.mock import Mock

import pytest
from mcp.server.auth.middleware.bearer_auth import RequireAuthMiddleware
from starlette.routing import Mount, Route

from contracts.export import OPENAPI, REGENERATE, ROOT, json_bytes, mcp_snapshots, response_snapshots
from jurisync import registry
from jurisync.hosted import app as hosted
from jurisync.hosted.store import Store
from jurisync.hosted.vault import Vault

HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


@pytest.mark.parametrize(("group", "generate"), [("mcp", mcp_snapshots), ("responses", response_snapshots)])
def test_snapshots_match(group, generate):
    expected = generate()
    committed = {path.name: path.read_bytes() for path in (ROOT / group).glob("*.json")}
    changed = sorted(name for name in expected.keys() | committed.keys() if expected.get(name) != committed.get(name))
    assert not changed, f"contracts/{group}: {', '.join(changed)}. Regenerate with `{REGENERATE}`."


def http_operations(routes, prefix=""):
    for route in routes:
        endpoint = route.app
        if isinstance(endpoint, RequireAuthMiddleware) and isinstance(endpoint.app, hosted.TenantGate):
            continue  # The SDK dispatches MCP transport methods inside the ASGI app.
        if isinstance(route, Mount) and route.routes:
            yield from http_operations(route.routes, prefix + route.path)
            continue
        assert isinstance(route, Route) and route.methods, f"HTTP methods unavailable for {route!r}"
        for method in route.methods:
            yield method, prefix + route.path_format


def test_openapi_covers_hosted_http_routes():
    app, _ = hosted.build_app("https://example.invalid", Mock(spec=Store), Mock(spec=Vault), registry.CONNECTORS)
    actual = set(http_operations(app.routes))
    raw = OPENAPI.read_bytes()
    spec = json.loads(raw)
    assert spec["openapi"].startswith("3.1.")
    assert raw == json_bytes(spec), f"Format contracts/http/openapi.json with `{REGENERATE}`."
    documented = set()
    for path, item in spec["paths"].items():
        if "$ref" in item:
            reference = item["$ref"]
            assert reference.startswith("#/components/pathItems/")
            item = spec["components"]["pathItems"][reference.rsplit("/", 1)[1]]
        documented.update((method.upper(), path) for method in item.keys() & HTTP_METHODS)
    assert actual == documented, (
        f"Update contracts/http/openapi.json and run `{REGENERATE}`. "
        f"Missing: {sorted(actual - documented)}. Obsolete: {sorted(documented - actual)}."
    )
