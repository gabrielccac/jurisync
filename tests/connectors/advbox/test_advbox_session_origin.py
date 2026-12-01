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

    def test_a_cache_without_an_address_only_serves_the_default_one(self):
        self.cache.write_text(json.dumps({"cookies": [["advbox_session", "old"]]}), encoding="utf-8")
        with credentials.scope("office", ACCOUNT):
            session = self.session()
            session._obtain()
        self.assertEqual((self.logins, session.jar["advbox_session"]["value"]), ([], "old"))
        with credentials.scope("office", SECOND):
            self.session()._obtain()
        self.assertEqual(self.logins, ["https://second.example.invalid"])

    def test_the_origin_keeps_the_port(self):
        self.assertEqual(
            advbox_session._origin("HTTPS://Host.Example.invalid:8443/x"), "https://host.example.invalid:8443"
        )
