"""Which address the sign-in throttles count a request under, behind the proxy on this host."""

import asyncio
import os
import unittest
from unittest import mock

from starlette.requests import Request
from starlette.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from jurisync.hosted.throttle import CLIENT_IP_HEADER, behind_local_proxy, client_address, request_address
from tests.hosted.test_signin_security import BASE, SignInCase, pkce

CLIENT, PROXY, FORGED = "203.0.113.9", "127.0.0.1", "198.51.100.77"


def request(peer, **headers):
    raw = [(name.lower().replace("_", "-").encode(), value.encode()) for name, value in headers.items()]
    return Request({"type": "http", "client": (peer, 40000), "headers": raw})


class ClientAddressTest(unittest.TestCase):
    def test_the_last_hop_counts_not_what_the_client_wrote_before_it(self):
        self.assertEqual(client_address(PROXY, f"{FORGED}, {CLIENT}"), CLIENT)
        self.assertEqual(client_address(PROXY, f"{FORGED},{FORGED} ,  {CLIENT} "), CLIENT)
        self.assertEqual(client_address(PROXY, CLIENT), CLIENT)
        self.assertEqual(client_address(PROXY, f"{CLIENT}, lixo"), PROXY)
        self.assertEqual(client_address("192.0.2.4", f"{FORGED}, {CLIENT}"), "192.0.2.4")

    def test_without_the_variable_no_other_header_is_read(self):
        with mock.patch.dict(os.environ, {CLIENT_IP_HEADER: ""}):
            seen = request_address(request(PROXY, x_forwarded_for=f"{FORGED}, {CLIENT}", cf_connecting_ip=FORGED))
        self.assertEqual(seen, CLIENT)

    def test_the_named_header_wins_when_the_operator_sets_it(self):
        with mock.patch.dict(os.environ, {CLIENT_IP_HEADER: " CF-Connecting-IP "}):
            self.assertEqual(
                request_address(request(PROXY, x_forwarded_for=f"{FORGED}, 192.0.2.4", cf_connecting_ip=CLIENT)), CLIENT
            )
            self.assertEqual(
                request_address(request(PROXY, cf_connecting_ip="2001:db8:1:2:aaaa::1")), "2001:db8:1:2::/64"
            )

    def test_a_missing_or_broken_named_header_falls_back_to_the_last_hop(self):
        with mock.patch.dict(os.environ, {CLIENT_IP_HEADER: "CF-Connecting-IP"}):
            self.assertEqual(request_address(request(PROXY, x_forwarded_for=f"{FORGED}, {CLIENT}")), CLIENT)
            self.assertEqual(
                request_address(request(PROXY, x_forwarded_for=CLIENT, cf_connecting_ip="sem endereço")), CLIENT
            )
            self.assertEqual(request_address(request("192.0.2.4")), "192.0.2.4")

    def test_the_named_header_is_ignored_on_a_connection_that_does_not_come_from_this_host(self):
        with mock.patch.dict(os.environ, {CLIENT_IP_HEADER: "CF-Connecting-IP"}):
            self.assertEqual(request_address(request("192.0.2.4", cf_connecting_ip=FORGED)), "192.0.2.4")
            self.assertEqual(client_address("192.0.2.4", named=FORGED), "192.0.2.4")
            self.assertEqual(client_address(CLIENT, named=FORGED, via="192.0.2.4"), CLIENT)

    def serve(self, peer, headers):
        """What the sign-in sees for a request arriving at ``serve``'s stack from ``peer``."""
        seen = []

        async def app(scope, receive, send):
            seen.append(request_address(Request(scope)))

        raw = [(name.encode(), value.encode()) for name, value in headers.items()]
        asyncio.run(behind_local_proxy(app)({"type": "http", "client": (peer, 40000), "headers": raw}, None, None))
        return seen[0]

    def test_serve_reads_the_named_header_only_from_the_proxy_on_this_host(self):
        with mock.patch.dict(os.environ, {CLIENT_IP_HEADER: "CF-Connecting-IP"}):
            # Cloudflare in front of Caddy: the last hop is Cloudflare's edge, the header has the person's address.
            cloudflare = {"x-forwarded-for": f"{FORGED}, 192.0.2.4", "cf-connecting-ip": CLIENT}
            self.assertEqual(self.serve(PROXY, cloudflare), CLIENT)
            self.assertEqual(self.serve("192.0.2.66", {"cf-connecting-ip": FORGED}), "192.0.2.66")
            self.assertEqual(
                self.serve("192.0.2.66", {"x-forwarded-for": CLIENT, "cf-connecting-ip": FORGED}), "192.0.2.66"
            )
        with mock.patch.dict(os.environ, {CLIENT_IP_HEADER: ""}):
            self.assertEqual(self.serve(PROXY, {"x-forwarded-for": f"{FORGED}, {CLIENT}"}), CLIENT)
            self.assertEqual(self.serve(PROXY, {"x-forwarded-for": f"{FORGED}, {PROXY}"}), PROXY)

    def test_serve_already_hands_over_the_last_hop(self):
        """uvicorn's proxy headers trusted from 127.0.0.1 only: the peer the app sees is the last hop the local proxy
        wrote, and the header's earlier values never count."""
        seen = []

        async def app(scope, receive, send):
            seen.append(request_address(Request(scope)))

        scope = {
            "type": "http",
            "client": (PROXY, 40000),
            "headers": [(b"x-forwarded-for", f"{FORGED}, {CLIENT}".encode())],
        }
        asyncio.run(ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1")(scope, None, None))
        self.assertEqual(seen, [CLIENT])


class ServeStackTest(unittest.TestCase):
    def test_serve_runs_the_app_behind_local_proxy_with_uvicorns_own_proxy_headers_off(self):
        import argparse
        from contextlib import nullcontext

        import uvicorn

        from jurisync.hosted import cli
        from jurisync.hosted.throttle import RememberPeer

        args = argparse.Namespace(base_url=BASE, host="127.0.0.1", port=8080, connectors=None, open_tenant=None)
        built = object()
        with (
            mock.patch.object(cli, "open_store", lambda: nullcontext(None)),
            mock.patch.object(cli, "open_vault", lambda: None),
            mock.patch.object(cli, "missing_profiles", lambda _store: []),
            mock.patch("jurisync.hosted.app.build_app", lambda *_args, **_options: (built, [])),
            mock.patch("jurisync.core.http.enable_request_logging"),
            mock.patch.object(uvicorn, "run") as run,
        ):
            cli.serve(args)
        served = run.call_args.args[0]
        self.assertIsInstance(served, RememberPeer)
        self.assertIs(served.app.app, built)
        self.assertEqual(run.call_args.kwargs["proxy_headers"], False)


class SpoofedAddressTest(SignInCase):
    patches = {"IP_MAX_FAILURES": 3}

    def attempt(self, client, request_id, number, headers):
        return client.post(
            "/login",
            data={"request": request_id, "email": f"palpite{number}@x.test", "password": "errada-errada"},
            headers=headers,
            follow_redirects=False,
        )

    def test_a_new_first_hop_on_every_attempt_does_not_reset_the_address_throttle(self):
        client = TestClient(self.app, base_url=BASE, client=(PROXY, 40000))
        request_id, _ = self.authorize(client, self.register(client), pkce()[1])
        for number in range(3):
            headers = {"X-Forwarded-For": f"198.51.100.{number}, {CLIENT}"}
            self.assertEqual(self.attempt(client, request_id, number, headers).status_code, 200)
        blocked = self.attempt(client, request_id, 9, {"X-Forwarded-For": f"198.51.100.99, {CLIENT}"})
        self.assertEqual(blocked.status_code, 429)
        other = self.attempt(client, request_id, 10, {"X-Forwarded-For": "198.51.100.99, 203.0.113.50"})
        self.assertEqual(other.status_code, 200)
