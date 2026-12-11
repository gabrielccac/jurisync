"""Refused logins on the hosted server: kept in the store so that a restart does not forget the wrong answers counted,
never with anything a copy of the store could be searched for, shared with the operator's check and shown in the
monitor. Rows written when refusals still waited for a time never hold anyone back after the deploy."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from jurisync import portals
from jurisync.core import credentials, login_refusals, session_pool
from jurisync.core.login_refusals import Memory
from jurisync.core.session_pool import LoginDeferred, LoginRejected, SessionPool
from jurisync.hosted import access, cli
from jurisync.hosted.store import Store
from jurisync.hosted.vault import Vault, generate_key, load_key

from . import test_office_endpoint as endpoint
from .test_monitor import HEADERS, with_token
from .test_signin_security import BASE

OFFICE = {"id": "office-a", "customer": "", "connectors": ["pje", "projudi"], "mode": "hosted"}
# A portal that counts on its own (Projudi TJRR, its own Keycloak); the PJe behind the PDPJ's SSO are ``PDPJ``.
VALUES = {"TJRR_1G_USERNAME": "00000000191", "TJRR_1G_PASSWORD": "senha-ficticia-errada"}
PDPJ = {
    "TRF1_1G_USERNAME": "000.000.001-91",
    "TRF1_1G_PASSWORD": "senha-ficticia-errada",
    "TRF3_1G_USERNAME": "00000000191",
    "TRF3_1G_PASSWORD": "senha-ficticia-errada",
}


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
    def test_a_restart_keeps_the_count_and_the_suspension(self):
        before = Portal()
        with access.stored_refusals(self.store, self.vault), self.scope():
            for _ in range(2):
                with self.assertRaises(LoginRejected):
                    before.pool.check("tjrr-1g")
        self.assertIsInstance(session_pool.refusals, Memory)  # the process's own again once the server stops
        self.store.close()

        self.store = Store(self.path)  # the service came back after a deploy: new process, new pools
        after = Portal()
        with access.stored_refusals(self.store, self.vault), self.scope():
            with self.assertRaises(
                LoginRejected
            ) as third:  # no wait: sent, and the third wrong answer spends the budget
                after.pool.check("tjrr-1g")
            self.assertNotIsInstance(third.exception, LoginDeferred)
            self.assertEqual((third.exception.refusals, third.exception.suspended), (3, True))
            with self.assertRaises(LoginDeferred) as held:
                after.pool.check("tjrr-1g")
            self.assertEqual((held.exception.reason, held.exception.refusals), ("credentials_refused", 3))
        self.assertEqual((before.sent, after.sent), (2, 1))

    def test_a_row_written_before_the_deploy_holds_nobody_back(self):
        """Legacy rows carry ``next_at`` and a count made within a 12 h window: the wait is ignored, and only the wrong
        answers of the last 12 h still count, so an old count never suspends credentials after the deploy."""
        now = time.time()

        def legacy(reason, counted, next_at):
            with self.scope():
                sealed = self.vault.seal(login_refusals.signature("tjrr-1g"))
            self.store.save_refusal("office-a", "tjrr-1g", sealed, reason, len(counted), counted[-1], counted)
            self.store._run("update login_refusals set next_at = ? where portal = 'tjrr-1g'", next_at)

        for reason, counted, sent in (
            ("credentials_refused", [now - 30 * 3600, now - 20 * 3600, now - 13 * 3600], 1),  # old count: tried
            ("password_expired", [now - 600], 1),  # a wait of hours ahead, ignored: tried
            ("credentials_refused", [now - 3 * 3600, now - 2 * 3600, now - 3600], 0),  # spent within 12 h: held
        ):
            legacy(reason, counted, now + 6 * 3600)
            portal = Portal()
            with access.stored_refusals(self.store, self.vault), self.scope():
                with self.assertRaises(LoginRejected) as refused:
                    portal.pool.check("tjrr-1g")
            self.assertEqual(portal.sent, sent, (reason, counted))
            self.assertEqual(isinstance(refused.exception, LoginDeferred), not sent)
            if sent:
                (row,) = self.store.refusals()
                self.assertEqual(row["next_at"], 0)  # rewritten in the new form
            self.store.clear_refusal("office-a", "tjrr-1g")

    def test_a_refusal_that_spends_nothing_is_sent_again_after_a_restart(self):
        portal = Portal()
        portal.reason = "blocked"
        with access.stored_refusals(self.store, self.vault), self.scope():
            for _ in range(3):
                with self.assertRaises(LoginRejected) as refused:
                    portal.pool.check("tjrr-1g")
                self.assertNotIsInstance(refused.exception, LoginDeferred)
        self.assertEqual(portal.sent, 3)
        (row,) = self.store.refusals()
        self.assertEqual((row["reason"], row["refusals"], row["next_at"]), ("blocked", 3, 0))

    def test_new_credentials_and_a_good_login_end_it_across_the_restart(self):
        portal = Portal()
        with access.stored_refusals(self.store, self.vault):
            with self.scope(), self.assertRaises(LoginRejected):
                portal.pool.check("tjrr-1g")
            self.assertEqual(len(self.store.refusals()), 1)
            with self.scope({**VALUES, "TJRR_1G_PASSWORD": "outra-senha-ficticia"}):
                with self.assertRaises(LoginRejected) as fresh:  # sent at once: other credentials
                    portal.pool.check("tjrr-1g")
                self.assertNotIsInstance(fresh.exception, LoginDeferred)
                self.assertEqual(fresh.exception.refusals, 1)
                portal.reason = None
                portal.pool.check("tjrr-1g")
            self.assertEqual(self.store.refusals(), [])
        self.assertEqual(portal.sent, 3)

    def test_another_portals_new_password_leaves_the_suspension_and_the_count(self):
        portal, tjrr = Portal(), VALUES
        with access.stored_refusals(self.store, self.vault):
            with self.scope({**tjrr, "TJSP_ESAJ_PASSWORD": "a"}):
                for _ in range(3):
                    with self.assertRaises(LoginRejected):
                        portal.pool.check("tjrr-1g")
            with self.scope({**tjrr, "TJSP_ESAJ_PASSWORD": "b"}):  # import-bundle of another portal
                with self.assertRaises(LoginDeferred) as held:
                    portal.pool.check("tjrr-1g")
        self.assertEqual((portal.sent, held.exception.refusals), (3, 3))

    def test_the_store_keeps_only_a_sealed_mark_of_the_credentials(self):
        portal = Portal()
        with access.stored_refusals(self.store, self.vault), self.scope():
            signature = login_refusals.signature("tjrr-1g")
            with self.assertRaises(LoginRejected):
                portal.pool.check("tjrr-1g")
        (row,) = self.store.refusals()
        self.assertEqual(
            (row["tenant"], row["portal"], row["reason"], row["refusals"]),
            ("office-a", "tjrr-1g", "credentials_refused", 1),
        )
        self.assertEqual(row["signature"], self.vault.seal(signature))
        other = Vault(Path(self.directory.name) / "other", load_key(generate_key()))
        self.assertNotEqual(row["signature"], other.seal(signature))  # nothing to search without the vault key
        dump = json.dumps(row)
        for private in (signature, *VALUES.values()):
            self.assertNotIn(private, dump)

    def test_the_rows_go_with_the_office(self):
        with access.stored_refusals(self.store, self.vault), self.scope(), self.assertRaises(LoginRejected):
            Portal().pool.check("tjrr-1g")
        self.store.remove_tenant("office-a")
        self.assertEqual(self.store.refusals(), [])


class PdpjAccountTest(StoredCase):
    def test_portals_of_one_pdpj_account_share_one_budget_across_a_restart(self):
        portal = Portal()
        with access.stored_refusals(self.store, self.vault), self.scope(PDPJ):
            for key in ("trf1-1g", "trf3-1g"):
                with self.assertRaises(LoginRejected):
                    portal.pool.check(key)
        self.assertEqual(self.store.refusals(), [])  # an account's state is not a portal's
        (row,) = self.store.refusal_accounts()
        self.assertEqual((row["sso"], len(row["counted"]), len(row["secrets"])), (portals.PDPJ_SSO, 2, 1))
        dump = json.dumps(row)
        with self.scope(PDPJ):
            account = login_refusals.account("trf1-1g")
        for private in (account.key, account.secret, "00000000191", *PDPJ.values()):
            self.assertNotIn(private, dump)  # the account and its secrets only as sealed marks
        self.store.close()

        self.store = Store(self.path)  # a deploy
        with access.stored_refusals(self.store, self.vault), self.scope(PDPJ):
            with self.assertRaises(LoginRejected) as third:
                portal.pool.check("trf1-1g")
            self.assertTrue(third.exception.suspended and third.exception.shared_account)
            with self.assertRaises(LoginDeferred):
                portal.pool.check("trf3-1g")
        with access.stored_refusals(self.store, self.vault), self.scope({**PDPJ, "TRF3_1G_PASSWORD": "certa"}):
            portal.reason = None
            portal.pool.check("trf3-1g")  # a new secret is sent at once; it gets in and ends the account's state
        self.assertEqual(self.store.refusal_accounts(), [])
        self.assertEqual(portal.sent, 4)

    def test_the_operators_try_now_ends_the_accounts_state(self):
        portal = Portal()
        with access.stored_refusals(self.store, self.vault), self.scope(PDPJ):
            for key in ("trf1-1g", "trf3-1g", "trf1-1g"):
                with self.assertRaises(LoginRejected):
                    portal.pool.check(key)
        portal.reason = None
        said = []
        with mock.patch.object(access, "check", side_effect=portal.pool.check):
            ok = cli.run_check(self.store, OFFICE, "trf3-1g", PDPJ, {}, said.append, vault=self.vault, no_wait=True)
        self.assertTrue(ok, said)
        self.assertEqual((self.store.refusal_accounts(), portal.sent), ([], 4))

    def test_the_account_rows_go_with_the_office(self):
        with access.stored_refusals(self.store, self.vault), self.scope(PDPJ), self.assertRaises(LoginRejected):
            Portal().pool.check("trf1-1g")
        self.store.remove_tenant("office-a")
        self.assertEqual(self.store.refusal_accounts(), [])


class OperatorCheckTest(StoredCase):
    def check(self, portal, **options):
        said = []
        with mock.patch.object(access, "check", side_effect=portal.pool.check):
            ok = cli.run_check(self.store, OFFICE, "tjrr-1g", VALUES, {}, said.append, **options)
        return ok, said

    def test_the_check_of_stored_credentials_shares_the_servers_state(self):
        portal = Portal()
        ok, said = self.check(portal, vault=self.vault)
        self.assertFalse(ok)
        self.assertNotIn("suspensas", said[-1])
        self.assertEqual(len(self.store.refusals()), 1)  # the server counts it too
        for _ in range(2):
            ok, said = self.check(portal, vault=self.vault)  # no wait: sent again
        self.assertEqual((ok, portal.sent), (False, 3))
        self.assertIn("novas tentativas com esta credencial estão suspensas", said[-1])
        self.assertIn("uma credencial nova libera na hora", said[-1])
        ok, said = self.check(portal, vault=self.vault)
        self.assertEqual((ok, portal.sent), (False, 3))  # the budget is spent: not sent again
        self.assertIn("no new login was attempted", said[-1])
        portal.reason = None
        ok, _ = self.check(portal, vault=self.vault, no_wait=True)  # the operator's own decision to try now
        self.assertEqual((ok, portal.sent), (True, 4))
        self.assertEqual(self.store.refusals(), [])  # it got in: the server's count starts again as well

    def test_credentials_not_yet_stored_stay_out_of_it(self):
        portal = Portal()
        with access.stored_refusals(self.store, self.vault), self.scope(), self.assertRaises(LoginRejected):
            portal.pool.check("tjrr-1g")
        (kept,) = self.store.refusals()
        ok, _ = self.check(portal)  # import-bundle --check: what is tested is not what the server uses
        self.assertFalse(ok)
        self.assertEqual(self.store.refusals(), [kept])


class MonitorTest(endpoint.OfficeCase):
    def test_refused_logins_are_listed_with_the_count_and_the_suspension(self):
        portal = Portal()
        with with_token(), TestClient(self.app, base_url=BASE) as client:
            with credentials.scope("office-a", VALUES), self.assertRaises(LoginRejected):
                portal.pool.check("tjrr-1g")
            self.assertEqual(len(self.store.refusals()), 1)  # the running server keeps them in the store
            (refused,) = client.get("/monitor/sessions", headers=HEADERS).json()["logins_recusados"]
            self.assertEqual(
                (refused["sistema"], refused["escritorio"], refused["portal"], refused["motivo"], refused["recusas"]),
                ("projudi", "office-a", "tjrr-1g", "credentials_refused", 1),
            )
            self.assertEqual((refused["respostas_erradas"], refused["cota"], refused["suspenso"]), (1, 3, False))
            self.assertEqual(client.get("/monitor/status", headers=HEADERS).json()["logins_suspensos"], 0)
            with credentials.scope("office-a", VALUES):
                for _ in range(2):
                    with self.assertRaises(LoginRejected):
                        portal.pool.check("tjrr-1g")
            (refused,) = client.get("/monitor/sessions", headers=HEADERS).json()["logins_recusados"]
            self.assertEqual((refused["respostas_erradas"], refused["suspenso"]), (3, True))
            self.assertEqual(client.get("/monitor/status", headers=HEADERS).json()["logins_suspensos"], 1)
            text = client.get("/monitor/sessions", headers=HEADERS).text
            for private in VALUES.values():
                self.assertNotIn(private, text)
        self.assertIsInstance(session_pool.refusals, Memory)
