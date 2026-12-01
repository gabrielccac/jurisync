"""One authorization code and one refresh token are redeemed once, even by two requests that read them together."""

import asyncio
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from mcp.server.auth.provider import AuthorizationCode, RefreshToken, TokenError
from mcp.shared.auth import OAuthClientInformationFull

from jurisync.hosted.oauth import Provider
from jurisync.hosted.store import Store, digest


class GrantRaceTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "store.sqlite")
        self.addCleanup(self.store.close)
        self.store.add_tenant("office-a", "Escritório A")
        self.store.add_user("user@office-a.test", "office-a", "senha-bem-longa")
        self.provider = Provider(self.store, "https://jurisync.example.test")

    def code(self, value="codigo-ficticio"):
        record = AuthorizationCode(
            code=value,
            scopes=["jurisync"],
            expires_at=time.time() + 300,
            client_id="cliente",
            code_challenge="desafio",
            redirect_uri="https://claude.ai/api/mcp/auth_callback",
            redirect_uri_provided_explicitly=True,
            resource=None,
            subject="user@office-a.test",
        )
        self.store.save_code(record.code, "office-a", record.model_dump(mode="json"), record.expires_at)
        return record

    def race_refresh(self, redeem):
        """Both threads read the grant before either consumes it; returns (issued tokens, refusals)."""
        both_read = threading.Barrier(2, timeout=5)
        read = self.store.token

        def reading(*args):
            row = read(*args)
            if args[1] == "refresh":
                both_read.wait()
            return row

        self.store.token = reading
        issued, refused = [], []

        def run():
            try:
                issued.append(redeem())
            except TokenError as error:
                refused.append(error.error)

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        del self.store.token
        return issued, refused

    def test_two_workers_that_loaded_a_code_can_redeem_it_only_once(self):
        record = self.code()
        both_read = threading.Barrier(2, timeout=5)

        def redeem(provider):
            client = OAuthClientInformationFull(client_id="cliente")
            loaded = asyncio.run(provider.load_authorization_code(client, record.code))
            self.assertIsNotNone(loaded)
            both_read.wait()
            try:
                return provider._exchange_code("cliente", loaded)
            except TokenError as error:
                self.assertEqual(error.error, "invalid_grant")
                return None

        with Store(self.store.path) as store, ThreadPoolExecutor(2) as workers:
            other = Provider(store, "https://jurisync.example.test")
            results = list(workers.map(redeem, [self.provider, other]))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(self.store._read("select count(*) as n from tokens")[0]["n"], 2)

    def test_a_code_that_expires_after_loading_is_refused_at_redemption(self):
        record = self.code()
        self.assertIsNotNone(self.store.code(record.code))
        self.store._run("update codes set expires = ?", time.time() - 1)
        with self.assertRaises(TokenError) as refused:
            self.provider._exchange_code("cliente", record)
        self.assertEqual(refused.exception.error, "invalid_grant")
        self.assertEqual(self.store._read("select count(*) as n from tokens")[0]["n"], 0)
        self.store.purge()
        self.assertFalse(self.store._read("select 1 from codes"))

    def test_migration_revokes_legacy_grants_and_scrubs_plaintext(self):
        record = self.code()
        first = self.provider._issue("cliente", "office-a", "user@office-a.test", ["jurisync"], None)
        self.store._run("update codes set record = ? where digest = ?", record.model_dump_json(), digest(record.code))
        self.store._run("pragma user_version = 1")
        self.store._run("pragma wal_checkpoint(truncate)")
        self.assertIn(record.code.encode(), self.store.path.read_bytes())
        with Store(self.store.path) as store:
            provider = Provider(store, "https://jurisync.example.test")
            client = OAuthClientInformationFull(client_id="cliente")
            with self.subTest(grant="code"):
                self.assertIsNone(asyncio.run(provider.load_authorization_code(client, record.code)))
            with self.subTest(grant="access"):
                self.assertIsNone(asyncio.run(provider.load_access_token(first.access_token)))
            with self.subTest(grant="refresh"):
                self.assertIsNone(asyncio.run(provider.load_refresh_token(client, first.refresh_token)))
            self.assertNotIn(record.code.encode(), store.path.read_bytes())
            wal = store.path.with_name(store.path.name + "-wal")
            self.assertFalse(wal.exists() and record.code.encode() in wal.read_bytes())
            fresh_code = self.code("novo-codigo-ficticio")
            issued = provider._exchange_code("cliente", fresh_code)
        with Store(self.store.path) as reopened:
            self.assertIsNotNone(reopened.token(issued.access_token, "access"))
            self.assertIsNotNone(reopened.token(issued.refresh_token, "refresh"))

    def test_code_loaded_before_the_user_loses_the_office_is_refused(self):
        record = self.code()
        client = OAuthClientInformationFull(client_id="cliente")
        loaded = asyncio.run(self.provider.load_authorization_code(client, record.code))
        self.assertIsNotNone(loaded)
        # Model a code left behind by a previous version with nontransactional cleanup.
        with Store(self.store.path) as operator:
            operator._run("delete from users")
        with self.assertRaises(TokenError) as refused:
            self.provider._exchange_code("cliente", loaded)
        self.assertEqual(refused.exception.error, "invalid_grant")
        self.assertFalse(self.store._read("select 1 from tokens"))

    def test_a_refresh_token_rotates_once(self):
        first = self.provider._issue("cliente", "office-a", "user@office-a.test", ["jurisync"], None)
        token = RefreshToken(token=first.refresh_token, client_id="cliente", scopes=["jurisync"])
        issued, refused = self.race_refresh(lambda: self.provider._exchange_refresh("cliente", token, []))
        self.assertEqual(len(issued), 1)
        self.assertEqual(refused, ["invalid_grant"])
        self.assertIsNotNone(self.store.token(issued[0].access_token, "access"))

    def test_a_failed_refresh_issue_rolls_back_the_rotation(self):
        first = self.provider._issue("cliente", "office-a", "user@office-a.test", ["jurisync"], None)
        token = RefreshToken(token=first.refresh_token, client_id="cliente", scopes=["jurisync"])
        self.store._run("create trigger reject_token before insert on tokens begin select raise(abort, 'test'); end")
        with self.assertRaises(sqlite3.IntegrityError):
            self.provider._exchange_refresh("cliente", token, [])
        self.assertIsNotNone(self.store.token(first.access_token, "access"))
        self.assertIsNotNone(self.store.token(first.refresh_token, "refresh"))
