"""Tokens and codes end when the account they were issued for changes: another office, a new password, a reuse."""

import asyncio
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from mcp.server.auth.provider import AuthorizationCode, RefreshToken, TokenError

from jurisync.hosted.oauth import REUSE_GRACE, REUSE_GRACE_VAR, REVOKE_REUSE_VAR, Provider, reuse_grace
from jurisync.hosted.store import Store, digest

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

    def test_adding_the_user_again_to_the_same_office_with_a_new_password_ends_the_old_connections(self):
        issued, code = self.issue(), self.code()
        self.store.add_user("other@office-a.test", "office-a", PASSWORD)
        kept = self.issue("other@office-a.test")
        self.store.add_user(USER, "office-a", "outra-senha-longa")
        self.assertIsNone(self.store.token(issued.access_token, "access"))
        self.assertIsNone(self.store.token(issued.refresh_token, "refresh"))
        self.assertIsNone(self.store.code(code.code))
        self.assertIsNotNone(self.store.token(kept.access_token, "access"))
        self.assertEqual(self.store.authenticate(USER, "outra-senha-longa"), "office-a")

    def test_adding_a_new_user_touches_no_one_elses_tokens(self):
        issued = self.issue()
        self.store.add_user("new@office-a.test", "office-a", PASSWORD)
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
        self.store.save_pending("pedido", "navegador", "cliente", "App", "{}", 300, 10)
        self.assertTrue(self.store.verify_pending("pedido", USER, "office-a", current))
        self.assertTrue(
            self.store.finish_pending(
                "pedido",
                "novo-codigo",
                "office-a",
                current,
                {"subject": USER},
                time.time() + 300,
                new_password="outra-senha-longa",
            )
        )
        self.assert_only_mine_ended()
        self.assertIsNotNone(self.store.code("novo-codigo"))

    def test_the_operators_password_reset_ends_the_pending_code(self):
        self.store.set_password(USER, "outra-senha-longa")
        self.assert_only_mine_ended()

    def test_removing_the_user_ends_the_pending_code(self):
        self.store.remove_user(USER)
        self.assert_only_mine_ended()

    def test_moving_the_user_to_another_office_ends_the_pending_code(self):
        self.store.add_user(USER, "office-b", PASSWORD)
        self.assert_only_mine_ended()

    def test_a_failed_revocation_rolls_back_the_user_and_all_grants(self):
        issued = self.issue()
        self.store._run(
            "create trigger reject_revocation before delete on codes begin select raise(abort, 'test'); end"
        )
        for revoke in (
            lambda: self.store.set_password(USER, "outra-senha-longa"),
            lambda: self.store.add_user(USER, "office-b", PASSWORD),
            lambda: self.store.remove_user(USER),
        ):
            with self.assertRaises(sqlite3.IntegrityError):
                revoke()
            self.assertEqual(self.store.authenticate(USER, PASSWORD), "office-a")
            self.assertIsNotNone(self.store.code(self.mine.code))
            self.assertIsNotNone(self.store.token(issued.access_token, "access"))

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


class RefreshReuseTest(TokenCase):
    """A rotated refresh token shown again: recorded in the office's audit; the family ends only when the operator
    turned revocation on."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {REUSE_GRACE_VAR: "", REVOKE_REUSE_VAR: ""})
        patcher.start()
        self.addCleanup(patcher.stop)

    def load(self, token):
        client = mock.Mock(client_id="cliente")
        return asyncio.run(self.provider.load_refresh_token(client, token))

    def age(self, token, seconds=REUSE_GRACE + 1):
        self.store._run("update tokens set rotated = rotated - ? where digest = ?", seconds, digest(token))

    def actions(self):
        return [row["action"] for row in self.store.history("office-a")]

    def chain(self):
        first = self.issue()
        second = self.refresh(first.refresh_token)
        third = self.refresh(second.refresh_token)
        return first, second, third

    def test_by_default_reuse_is_recorded_once_and_nothing_is_revoked(self):
        first, second, third = self.chain()
        self.age(first.refresh_token)
        with self.assertLogs("jurisync.hosted.oauth", "WARNING") as logged:
            self.assertIsNone(self.load(first.refresh_token))
        self.assertIsNotNone(self.store.token(third.access_token, "access"))
        self.assertIsNotNone(self.load(third.refresh_token))
        self.assertIsNone(self.load(first.refresh_token))  # shown again: refused, not recorded twice
        self.assertEqual(self.actions(), ["refresh token reutilizado"])
        line = self.store.history("office-a")[0]
        self.assertEqual(line["actor"], USER)
        self.assertIn(f"nada revogado ({REVOKE_REUSE_VAR} desligado)", line["detail"])
        self.assertIn("recorded only", logged.output[0])
        for secret in (first.refresh_token, second.refresh_token, third.refresh_token, third.access_token):
            self.assertNotIn(secret, line["detail"])
            self.assertNotIn(secret, " ".join(logged.output))

    def test_with_revocation_on_reuse_revokes_the_family_and_writes_one_audit_line(self):
        first, _, third = self.chain()
        other = self.issue()  # another sign-in of the same user: its own family
        self.age(first.refresh_token)
        with mock.patch.dict(os.environ, {REVOKE_REUSE_VAR: "1"}), self.assertLogs("jurisync.hosted.oauth", "WARNING"):
            self.assertIsNone(self.load(first.refresh_token))
        self.assertIsNone(self.store.token(third.access_token, "access"))
        self.assertIsNone(self.store.token(third.refresh_token, "refresh"))
        with self.assertRaises(TokenError):
            self.refresh(third.refresh_token)
        self.assertIsNotNone(self.store.token(other.access_token, "access"))
        self.assertIsNone(self.load(first.refresh_token))
        self.assertEqual(self.actions(), ["refresh token reutilizado"])
        self.assertIn("conexões desse login encerradas", self.store.history("office-a")[0]["detail"])

    def test_a_reuse_inside_the_default_window_is_refused_without_a_record(self):
        first = self.issue()
        second = self.refresh(first.refresh_token)
        self.age(first.refresh_token, REUSE_GRACE - 5)
        with mock.patch.dict(os.environ, {REVOKE_REUSE_VAR: "1"}):
            self.assertIsNone(self.load(first.refresh_token))
        self.assertIsNotNone(self.store.token(second.access_token, "access"))
        self.assertIsNotNone(self.load(second.refresh_token))
        self.assertEqual(self.actions(), [])

    def test_the_window_is_configurable(self):
        self.assertEqual(REUSE_GRACE, 120)
        first = self.issue()
        self.refresh(first.refresh_token)
        self.age(first.refresh_token, 31)
        with mock.patch.dict(os.environ, {REUSE_GRACE_VAR: "300"}):
            self.assertIsNone(self.load(first.refresh_token))
        self.assertEqual(self.actions(), [])
        with mock.patch.dict(os.environ, {REUSE_GRACE_VAR: "30"}), self.assertLogs("jurisync.hosted.oauth", "WARNING"):
            self.assertIsNone(self.load(first.refresh_token))
        self.assertEqual(self.actions(), ["refresh token reutilizado"])

    def test_a_broken_window_value_falls_back_to_the_default(self):
        for value in ("abc", "-5"):
            with mock.patch.dict(os.environ, {REUSE_GRACE_VAR: value}):
                self.assertEqual(reuse_grace(), REUSE_GRACE if value == "abc" else 0)

    def test_an_unknown_token_records_nothing(self):
        issued = self.issue()
        self.assertIsNone(self.load("token-ficticio-desconhecido"))
        self.assertIsNotNone(self.store.token(issued.access_token, "access"))
        self.assertEqual(self.actions(), [])

    def test_a_token_issued_before_families_existed_joins_one_at_its_first_rotation(self):
        first = self.issue()
        self.store._run("update tokens set family = ''")
        second = self.refresh(first.refresh_token)
        self.age(first.refresh_token)
        with mock.patch.dict(os.environ, {REVOKE_REUSE_VAR: "1"}), self.assertLogs("jurisync.hosted.oauth", "WARNING"):
            self.assertIsNone(self.load(first.refresh_token))
        self.assertIsNone(self.store.token(second.access_token, "access"))
        self.assertEqual(self.actions(), ["refresh token reutilizado"])

    def test_rotated_and_reused_tokens_are_not_live_sign_ins(self):
        first, _, _ = self.chain()
        self.age(first.refresh_token)
        with self.assertLogs("jurisync.hosted.oauth", "WARNING"):
            self.load(first.refresh_token)
        self.assertEqual(len(self.store.signed_in()), 1)
        self.store._run("delete from tokens where kind in ('access', 'refresh')")
        self.assertEqual({row["kind"] for row in self.store._run("select kind from tokens")}, {"rotated", "reused"})
        self.assertEqual(self.store.signed_in(), [])
        self.store.save_client("cliente", "{}")
        self.assertEqual(self.store.prune_clients(0), 1)

    def test_rotated_tokens_are_purged_when_the_refresh_token_would_have_expired(self):
        first = self.issue()
        self.refresh(first.refresh_token)
        self.store._run("update tokens set expires = 1 where kind = 'rotated'")
        self.store.purge()
        self.assertEqual(self.store._run("select count(*) as n from tokens where kind = 'rotated'")[0]["n"], 0)
