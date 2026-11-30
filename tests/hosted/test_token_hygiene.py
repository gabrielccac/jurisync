"""Tokens and codes end when the account they were issued for changes: another office, a new password, a reuse."""

import tempfile
import unittest
from pathlib import Path

from mcp.server.auth.provider import RefreshToken, TokenError

from jurisync.hosted.oauth import Provider
from jurisync.hosted.store import Store

USER = "user@office-a.test"
PASSWORD = "senha-bem-longa"


class TokenCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "store.sqlite")
        self.addCleanup(self.store.close)
        for tenant in ("office-a", "office-b"):
            self.store.add_tenant(tenant, tenant)
        self.store.add_user(USER, "office-a", PASSWORD)
        self.provider = Provider(self.store, "https://jurisync.example.test")

    def issue(self, subject=USER, tenant="office-a"):
        return self.provider._issue("cliente", tenant, subject, ["jurisync"], None)

    def refresh(self, token):
        grant = RefreshToken(token=token, client_id="cliente", scopes=["jurisync"])
        return self.provider._exchange_refresh("cliente", grant, [])


class OfficeChangeTest(TokenCase):
    def test_a_user_moved_to_another_office_loses_the_old_office_tokens(self):
        issued = self.issue()
        self.store.add_user(USER, "office-b", PASSWORD)
        self.assertIsNone(self.store.token(issued.access_token, "access"))
        self.assertIsNone(self.store.token(issued.refresh_token, "refresh"))

    def test_adding_the_user_again_to_the_same_office_keeps_the_tokens(self):
        issued = self.issue()
        self.store.add_user(USER, "office-a", PASSWORD)
        self.assertIsNotNone(self.store.token(issued.access_token, "access"))

    def test_refresh_is_refused_when_the_user_is_no_longer_in_the_token_office(self):
        issued = self.issue()
        # As if the move had happened without the cleanup (an older server version): the row itself says office-b.
        self.store._run("update users set tenant = 'office-b' where email = ?", USER)
        with self.assertRaises(TokenError) as refused:
            self.refresh(issued.refresh_token)
        self.assertEqual(refused.exception.error, "invalid_grant")
        self.assertIsNone(self.store.token(issued.access_token, "access"))
        self.assertIsNone(self.store.token(issued.refresh_token, "refresh"))

    def test_refresh_is_refused_for_a_user_that_no_longer_exists(self):
        issued = self.issue()
        self.store._run("delete from users where email = ?", USER)
        with self.assertRaises(TokenError):
            self.refresh(issued.refresh_token)

    def test_refresh_still_rotates_for_a_user_of_the_office(self):
        issued = self.issue()
        again = self.refresh(issued.refresh_token)
        self.assertIsNotNone(self.store.token(again.access_token, "access"))
        self.assertIsNone(self.store.token(issued.refresh_token, "refresh"))
