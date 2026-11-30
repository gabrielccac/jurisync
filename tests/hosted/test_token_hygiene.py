"""Tokens and codes end when the account they were issued for changes: another office, a new password, a reuse."""

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from mcp.server.auth.provider import AuthorizationCode, RefreshToken, TokenError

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

    def code(self, subject=USER, tenant="office-a"):
        record = AuthorizationCode(
            code=f"codigo-ficticio-{subject}",
            scopes=["jurisync"],
            expires_at=time.time() + 300,
            client_id="cliente",
            code_challenge="desafio",
            redirect_uri="https://claude.ai/api/mcp/auth_callback",
            redirect_uri_provided_explicitly=True,
            resource=None,
            subject=subject,
        )
        self.store.save_code(record.code, tenant, record.model_dump(mode="json"), record.expires_at)
        return record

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


class PendingCodeTest(TokenCase):
    """An authorization code issued before a password change must not turn into tokens after it."""

    def setUp(self):
        super().setUp()
        self.store.add_user("other@office-a.test", "office-a", PASSWORD)
        self.mine, self.theirs = self.code(), self.code("other@office-a.test")

    def assert_only_mine_ended(self):
        self.assertIsNone(self.store.code(self.mine.code))
        with self.assertRaises(TokenError):
            self.provider._exchange_code("cliente", self.mine)
        self.assertIsNotNone(self.store.code(self.theirs.code))

    def test_the_users_own_password_change_ends_the_pending_code(self):
        _, current = self.store.credential(USER, PASSWORD)
        self.assertTrue(self.store.change_password(USER, "office-a", current, "outra-senha-longa"))
        self.assert_only_mine_ended()

    def test_the_operators_password_reset_ends_the_pending_code(self):
        self.store.set_password(USER, "outra-senha-longa")
        self.assert_only_mine_ended()

    def test_removing_the_user_ends_the_pending_code(self):
        self.store.remove_user(USER)
        self.assert_only_mine_ended()

    def test_moving_the_user_to_another_office_ends_the_pending_code(self):
        self.store.add_user(USER, "office-b", PASSWORD)
        self.assert_only_mine_ended()

    def test_a_store_created_before_the_column_gets_it_on_open(self):
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "old.sqlite"
        old = sqlite3.connect(path)
        old.execute("create table codes (digest text primary key, tenant text not null, record text not null, "
                    "expires real not null)")  # fmt: skip
        old.commit()
        old.close()
        with Store(path) as store:
            store.add_tenant("office-a", "office-a")
            store.add_user(USER, "office-a", PASSWORD)
            store.save_code("codigo-ficticio", "office-a", {"subject": USER}, time.time() + 300)
            store.set_password(USER, "outra-senha-longa")
            self.assertIsNone(store.code("codigo-ficticio"))
