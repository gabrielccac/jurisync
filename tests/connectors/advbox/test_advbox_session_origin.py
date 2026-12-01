"""Offline: an ADVBOX session (cookie file and memory) belongs to the address it came from."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jurisync.connectors.advbox import session as advbox_session
from jurisync.connectors.advbox.session import AdvboxSession
from jurisync.core import credentials

ACCOUNT = {"ADVBOX_EMAIL": "p1@example.invalid", "ADVBOX_PASSWORD": "offline-only", "ADVBOX_DEVICE_ID": "a" * 32}
FIRST = {**ACCOUNT, "ADVBOX_BASE_URL": "https://first.example.invalid"}
SECOND = {**ACCOUNT, "ADVBOX_BASE_URL": "https://second.example.invalid"}


class SessionOriginTest(unittest.TestCase):
    def setUp(self):
        self.cache = Path(self.enterContext(tempfile.TemporaryDirectory())) / "advbox.json"
        # Same office and e-mail: the same cookie file, whatever the address.
        self.enterContext(mock.patch.object(advbox_session, "session_file", lambda: self.cache))
        self.logins = []

        def login(session, device=None):
            session.jar, session.origin = (
                {"advbox_session": {"value": f"cookie-{len(self.logins)}"}},
                advbox_session._origin(),
            )
            self.logins.append(advbox_session.base_url())
            session._save()

        self.enterContext(mock.patch.object(AdvboxSession, "_login", login))

    def session(self):
        session = AdvboxSession()
        self.addCleanup(session.close)
        return session

    def test_the_cookie_file_of_one_address_is_not_sent_to_another(self):
        with credentials.scope("office", FIRST):
            self.session()._obtain()
        self.assertEqual(json.loads(self.cache.read_text(encoding="utf-8"))["origin"], "https://first.example.invalid")
        with credentials.scope("office", SECOND):
            session = self.session()
            session._obtain()
        self.assertEqual(self.logins, ["https://first.example.invalid", "https://second.example.invalid"])
        self.assertEqual(session.jar["advbox_session"]["value"], "cookie-1")

    def test_the_session_in_memory_follows_the_address(self):
        session = self.session()
        with credentials.scope("office", FIRST):
            session._obtain()
            session.csrf = "token-of-first"
        with credentials.scope("office", SECOND):
            session._obtain()
        self.assertEqual(len(self.logins), 2)
        self.assertIsNone(session.csrf)
        self.assertEqual(session.origin, "https://second.example.invalid")

    def test_the_same_address_reuses_the_cookie_file(self):
        with credentials.scope("office", FIRST):
            self.session()._obtain()
            self.session()._obtain()
        self.assertEqual(len(self.logins), 1)

    def test_a_cache_without_an_address_is_never_used(self):
        # Seen in review: a cache from before the address was recorded was taken for the default address, but it may
        # have been made with a custom ADVBOX_BASE_URL.
        for env in (ACCOUNT, SECOND):
            self.cache.write_text(json.dumps({"cookies": [["advbox_session", "old"]]}), encoding="utf-8")
            with credentials.scope("office", env):
                session = self.session()
                session._obtain()
            self.assertNotEqual(session.jar["advbox_session"]["value"], "old")
        self.assertEqual(len(self.logins), 2)
        self.assertTrue(json.loads(self.cache.read_text(encoding="utf-8"))["origin"])

    def test_the_default_port_is_the_same_origin(self):
        # Seen in review: https://host and https://host:443 were two origins.
        self.assertEqual(advbox_session._origin("https://Host.example.invalid:443/x"), "https://host.example.invalid")
        self.assertEqual(advbox_session._origin("http://host.example.invalid:80"), "http://host.example.invalid")
        self.assertEqual(advbox_session._origin("http://host.example.invalid:443"), "http://host.example.invalid:443")
        with credentials.scope("office", FIRST):
            self.session()._obtain()
        with credentials.scope("office", {**FIRST, "ADVBOX_BASE_URL": "https://first.example.invalid:443"}):
            self.session()._obtain()
            advbox_session._same_origin("https://first.example.invalid/home")
        self.assertEqual(len(self.logins), 1)

    def test_the_origin_keeps_the_port(self):
        self.assertEqual(
            advbox_session._origin("HTTPS://Host.Example.invalid:8443/x"), "https://host.example.invalid:8443"
        )

    def test_the_origin_keeps_port_zero(self):
        self.assertEqual(advbox_session._origin("https://host.example.invalid:0/x"), "https://host.example.invalid:0")

    def test_the_ipv6_origin_is_bracketed_and_reusable(self):
        for url, origin in (
            ("https://[2001:DB8::1]:443/x", "https://[2001:db8::1]"),
            ("https://[2001:DB8::1]:8443/x", "https://[2001:db8::1]:8443"),
        ):
            with self.subTest(url=url):
                self.assertEqual(advbox_session._origin(url), origin)
                self.assertEqual(advbox_session._origin(origin), origin)

    def test_an_old_unbracketed_ipv6_cache_triggers_a_new_login(self):
        base = "https://[2001:db8::1]:8443"
        self.cache.write_text(
            json.dumps({"cookies": [["advbox_session", "old"]], "origin": "https://2001:db8::1:8443"}),
            encoding="utf-8",
        )
        with credentials.scope("office", {**ACCOUNT, "ADVBOX_BASE_URL": base}):
            self.session()._obtain()
            self.session()._obtain()
        self.assertEqual(self.logins, [base])
        self.assertEqual(json.loads(self.cache.read_text(encoding="utf-8"))["origin"], base)


class Headers(dict):
    def __init__(self, values, cookies=()):
        super().__init__(values)
        self.cookies = list(cookies)

    def get_list(self, name):
        return self.cookies if name == "set-cookie" else []


class Response:
    def __init__(self, status, text="", location=None, cookies=()):
        self.status_code, self.text = status, text
        self.headers = Headers({"location": location} if location else {}, cookies)


class RedirectTest(unittest.TestCase):
    """Seen in review: _send_following followed any Location and _send took the session's cookie to that host."""

    def setUp(self):
        self.enterContext(credentials.scope("office", FIRST))
        cache = Path(self.enterContext(tempfile.TemporaryDirectory())) / "advbox.json"
        self.enterContext(mock.patch.object(advbox_session, "session_file", lambda: cache))
        self.sent, self.answers = [], {}
        self.session = AdvboxSession()
        self.addCleanup(self.session.close)

        def request(method, url, headers=None, **kwargs):
            self.sent.append((method, url, dict(headers or {})))
            return self.answers.get((method, url), Response(200, "ok"))

        self.enterContext(mock.patch.object(self.session.http, "request", request))

    def hosts(self):
        return {advbox_session._origin(url) for _method, url, _headers in self.sent}

    def test_a_login_redirected_to_another_address_stops_before_sending_there(self):
        login = "https://first.example.invalid/login"
        self.answers[("GET", login)] = Response(200, '<input type="hidden" name="_token" value="t">')
        self.answers[("POST", login)] = Response(
            302, location="https://other.example.invalid/home", cookies=["advbox_session=s1; path=/"]
        )
        with self.assertRaisesRegex(RuntimeError, "another address"):
            self.session._login()
        self.assertEqual(self.hosts(), {"https://first.example.invalid"})

    def test_a_redirect_to_another_port_or_scheme_is_another_address(self):
        self.session.jar = {"advbox_session": {"value": "s1"}}
        for target in ("https://first.example.invalid:8443/home", "http://first.example.invalid/home"):
            self.answers[("GET", "https://first.example.invalid/x")] = Response(302, location=target)
            with self.assertRaisesRegex(RuntimeError, "another address"):
                self.session._send_following("https://first.example.invalid/x")
        self.assertEqual(self.hosts(), {"https://first.example.invalid"})

    def test_a_redirect_within_the_address_is_followed(self):
        self.session.jar = {"advbox_session": {"value": "s1"}}
        self.answers[("GET", "https://first.example.invalid/x")] = Response(302, location="/home")
        response, final = self.session._send_following("https://first.example.invalid/x")
        self.assertEqual((response.status_code, final), (200, "https://first.example.invalid/home"))
        self.assertEqual(self.sent[-1][2]["Cookie"], "advbox_session=s1")

    def test_the_session_cookie_never_goes_to_another_address(self):
        self.session.jar = {"advbox_session": {"value": "s1"}}
        with self.assertRaisesRegex(RuntimeError, "another address"):
            self.session._send("POST", "https://other.example.invalid/user/2fa", headers={"X-CSRF-TOKEN": "t"})
        self.assertEqual(self.sent, [])
        # Without the session (a file link on another host) the request goes, with no cookie.
        self.session._send("GET", "https://files.example.invalid/f", use_cookies=False)
        self.assertNotIn("Cookie", self.sent[-1][2])
