"""Which address the sign-in throttles count a request under, behind the proxy on this host."""

import asyncio
import os
import unittest
from unittest import mock

from starlette.requests import Request
from starlette.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from jurisync.hosted.throttle import CLIENT_IP_HEADER, client_address, request_address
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
            # Cloudflare in front of Caddy: the peer the server sees is Cloudflare's, the header has the person's.
            self.assertEqual(request_address(request("192.0.2.4", cf_connecting_ip=CLIENT)), CLIENT)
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

    def test_serve_already_hands_over_the_last_hop(self):
        """``jurisync-hosted serve`` runs uvicorn with proxy_headers=True and forwarded_allow_ips="127.0.0.1": the peer
        the app sees is then the last hop the local proxy wrote, and the header's earlier values never count."""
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
