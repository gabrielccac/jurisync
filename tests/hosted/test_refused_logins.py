"""Refused logins on the hosted server: kept in the store so that a restart does not send them again, never with
anything a copy of the store could be searched for, shared with the operator's check and shown in the monitor."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from jurisync.core import credentials, login_refusals, session_pool
from jurisync.core.login_refusals import MINUTE, Memory
from jurisync.core.session_pool import LoginDeferred, LoginRejected, SessionPool
from jurisync.hosted import access, cli
from jurisync.hosted.store import Store
from jurisync.hosted.vault import Vault, generate_key, load_key

from . import test_office_endpoint as endpoint
from .test_monitor import HEADERS, with_token
from .test_signin_security import BASE

OFFICE = {"id": "office-a", "customer": "", "connectors": ["pje"], "mode": "hosted"}
VALUES = {"TRF1_1G_USERNAME": "00000000191", "TRF1_1G_PASSWORD": "senha-ficticia-errada"}


class Portal:
    """A pool whose portal refuses while ``reason`` is set and counts what it was sent."""

    def __init__(self):
        self.sent, self.reason = 0, "credentials_refused"
        self.pool = SessionPool(self.login, lambda portal, value: value, lambda value: None)

    def login(self, portal):
        self.sent += 1
        if self.reason:
            raise LoginRejected("refused", reason=self.reason)
        return object()


class StoredCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "store.sqlite"
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.vault = Vault(Path(self.directory.name) / "vault", load_key(generate_key()))
        self.store.add_tenant("office-a", "A")
        self.vault.put("office-a", VALUES)

    def scope(self, values=VALUES):
        return access.tenant_scope(OFFICE, values, {})


class RestartTest(StoredCase):
    def test_a_restart_does_not_send_again_what_the_portal_has_just_refused(self):
        before = Portal()
        with access.stored_refusals(self.store, self.vault), self.scope():
            with self.assertRaises(LoginRejected) as refused:
                before.pool.check("trf1-1g")
        self.assertIsInstance(session_pool.refusals, Memory)  # the process's own again once the server stops
        self.store.close()

        self.store = Store(self.path)  # the service came back after a deploy: new process, new pools
        after = Portal()
        with access.stored_refusals(self.store, self.vault), self.scope():
            with self.assertRaises(LoginDeferred) as held:
                after.pool.check("trf1-1g")
            self.assertEqual(after.sent, 0)
            self.assertEqual((held.exception.reason, held.exception.refusals), ("credentials_refused", 1))
            self.assertEqual(held.exception.retry_at, refused.exception.retry_at)
            with mock.patch.object(after.pool, "_wall_clock", return_value=time.time() + 2 * MINUTE + 1):
                with self.assertRaises(LoginRejected) as again:  # the wait is over: tried again, by itself
                    after.pool.check("trf1-1g")
            self.assertEqual((after.sent, again.exception.refusals), (1, 2))

    def test_new_credentials_and_a_good_login_end_it_across_the_restart(self):
        portal = Portal()
        with access.stored_refusals(self.store, self.vault):
            with self.scope(), self.assertRaises(LoginRejected):
                portal.pool.check("trf1-1g")
            self.assertEqual(len(self.store.refusals()), 1)
            with self.scope({**VALUES, "TRF1_1G_PASSWORD": "outra-senha-ficticia"}):
                with self.assertRaises(LoginRejected) as fresh:  # sent at once: other credentials
                    portal.pool.check("trf1-1g")
                self.assertNotIsInstance(fresh.exception, LoginDeferred)
                self.assertEqual(fresh.exception.refusals, 1)
                portal.reason = None
                with mock.patch.object(portal.pool, "_wall_clock", return_value=time.time() + 2 * MINUTE + 1):
                    portal.pool.check("trf1-1g")
            self.assertEqual(self.store.refusals(), [])
        self.assertEqual(portal.sent, 3)

    def test_another_portals_new_password_leaves_the_wait_and_the_count(self):
        portal, tjrr = Portal(), {"TJRR_1G_USERNAME": "00000000191", "TJRR_1G_PASSWORD": "senha-ficticia-errada"}
        with access.stored_refusals(self.store, self.vault):
            with self.scope({**tjrr, "TJSP_ESAJ_PASSWORD": "a"}):
                for _ in range(3):
                    with self.assertRaises(LoginRejected) as refused:
                        portal.pool.check("tjrr-1g")
                    clock = refused.exception.retry_at + 1
                    portal.pool._wall_clock = lambda clock=clock: clock
            with self.scope({**tjrr, "TJSP_ESAJ_PASSWORD": "b"}):  # import-bundle of another portal
                portal.pool._wall_clock = lambda: clock - 5 * 3600
                with self.assertRaises(LoginDeferred) as held:
                    portal.pool.check("tjrr-1g")
        self.assertEqual((portal.sent, held.exception.refusals), (3, 3))

    def test_the_store_keeps_only_a_sealed_mark_of_the_credentials(self):
        portal = Portal()
        with access.stored_refusals(self.store, self.vault), self.scope():
            signature = login_refusals.signature("trf1-1g")
            with self.assertRaises(LoginRejected):
                portal.pool.check("trf1-1g")
        (row,) = self.store.refusals()
        self.assertEqual(
            (row["tenant"], row["portal"], row["reason"], row["refusals"]),
            ("office-a", "trf1-1g", "credentials_refused", 1),
        )
        self.assertEqual(row["signature"], self.vault.seal(signature))
        other = Vault(Path(self.directory.name) / "other", load_key(generate_key()))
        self.assertNotEqual(row["signature"], other.seal(signature))  # nothing to search without the vault key
        dump = json.dumps(row)
        for private in (signature, *VALUES.values()):
            self.assertNotIn(private, dump)

    def test_the_rows_go_with_the_office(self):
        with access.stored_refusals(self.store, self.vault), self.scope(), self.assertRaises(LoginRejected):
            Portal().pool.check("trf1-1g")
        self.store.remove_tenant("office-a")
        self.assertEqual(self.store.refusals(), [])


class OperatorCheckTest(StoredCase):
    def check(self, portal, **options):
        said = []
        with mock.patch.object(access, "check", side_effect=portal.pool.check):
            ok = cli.run_check(self.store, OFFICE, "trf1-1g", VALUES, {}, said.append, **options)
        return ok, said

    def test_the_check_of_stored_credentials_shares_the_servers_state(self):
        portal = Portal()
        ok, said = self.check(portal, vault=self.vault)
        self.assertFalse(ok)
        self.assertIn("próxima tentativa em 2 min; uma credencial nova libera na hora", said[-1])
        self.assertEqual(len(self.store.refusals()), 1)  # the server will wait too
        ok, said = self.check(portal, vault=self.vault)
        self.assertEqual((ok, portal.sent), (False, 1))  # not sent again
        self.assertIn("no new login was attempted", said[-1])
        portal.reason = None
        ok, _ = self.check(portal, vault=self.vault, no_wait=True)  # the operator's own decision to try now
        self.assertEqual((ok, portal.sent), (True, 2))
        self.assertEqual(self.store.refusals(), [])  # it got in: the server's wait is over as well

    def test_credentials_not_yet_stored_stay_out_of_it(self):
        portal = Portal()
        with access.stored_refusals(self.store, self.vault), self.scope(), self.assertRaises(LoginRejected):
            portal.pool.check("trf1-1g")
        (kept,) = self.store.refusals()
        ok, _ = self.check(portal)  # import-bundle --check: what is tested is not what the server uses
        self.assertFalse(ok)
        self.assertEqual(self.store.refusals(), [kept])


class MonitorTest(endpoint.OfficeCase):
    def test_refused_logins_are_listed_with_the_time_of_the_next_attempt(self):
        portal = Portal()
        with with_token(), TestClient(self.app, base_url=BASE) as client:
            with credentials.scope("office-a", VALUES), self.assertRaises(LoginRejected):
                portal.pool.check("trf1-1g")
            self.assertEqual(len(self.store.refusals()), 1)  # the running server keeps them in the store
            (refused,) = client.get("/monitor/sessions", headers=HEADERS).json()["logins_recusados"]
            self.assertEqual(
                (refused["sistema"], refused["escritorio"], refused["portal"], refused["motivo"], refused["recusas"]),
                ("pje", "office-a", "trf1-1g", "credentials_refused", 1),
            )
            self.assertTrue(0 < refused["libera_em_s"] <= 2 * MINUTE)
            self.assertEqual(refused["proxima_tentativa"] - refused["recusado"], 2 * MINUTE)
            self.assertEqual(client.get("/monitor/status", headers=HEADERS).json()["logins_em_espera"], 1)
            text = client.get("/monitor/sessions", headers=HEADERS).text
            for private in VALUES.values():
                self.assertNotIn(private, text)
        self.assertIsInstance(session_pool.refusals, Memory)
