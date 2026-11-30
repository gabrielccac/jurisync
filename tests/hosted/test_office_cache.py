"""The office cache: a scope and the offered portals are worked out once and never outlive a change."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from jurisync.core import credentials
from jurisync.hosted import access
from jurisync.hosted.app import PORTAL_NOTE
from jurisync.hosted.vault import Vault, generate_key, load_key

from . import test_office_endpoint as endpoint
from .test_signin_security import BASE

OFFICE = {"id": "office-a", "customer": "", "connectors": ["projudi"], "mode": "hosted"}


class CacheCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.vault = Vault(self.root / "vault", load_key(generate_key()))
        self.vault.put("office-a", {"TJAM_USERNAME": "fulano", "ADVBOX_DEVICE_ID": "one"}, {"PJE_A1_P12": b"a1"})
        self.cache = access.OfficeCache(self.vault)
        self.reads = []
        read = self.vault.get
        patch = mock.patch.object(
            self.vault, "get", side_effect=lambda tenant: self.reads.append(tenant) or read(tenant)
        )
        patch.start()
        self.addCleanup(patch.stop)

    def profile(self, name, text):
        folder = self.root / "customers" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "portals.toml").write_text(text, encoding="utf-8")
        return {**OFFICE, "customer": name}

    def signature(self, office=OFFICE):
        with self.cache.scope(office):
            return credentials.signature()


class ScopeTest(CacheCase):
    def test_the_vault_is_read_once_until_it_changes(self):
        first = self.signature()
        self.assertEqual(self.signature(), first)
        self.assertEqual(self.reads, ["office-a"])
        with access.tenant_scope(OFFICE, *self.vault.get("office-a")):
            self.assertEqual(credentials.signature(), first)  # the same scope the server opened before the cache
        self.reads.clear()
        self.vault.put("office-a", {"TJAM_USERNAME": "beltrano"})
        with self.cache.scope(OFFICE):
            self.assertEqual(credentials.env("TJAM_USERNAME"), "beltrano")
            self.assertFalse(credentials.has("PJE_A1_P12"))
            self.assertNotEqual(credentials.signature(), first)
        self.assertEqual(self.reads, ["office-a"])

    def test_an_emptied_or_removed_vault_entry_is_seen(self):
        self.signature()
        self.vault.delete("office-a")
        with self.cache.scope(OFFICE):
            self.assertEqual(credentials.env("TJAM_USERNAME"), "")

    def test_offices_never_share_a_scope(self):
        self.vault.put("office-b", {"TJAM_USERNAME": "sicrana"})
        with self.cache.scope(OFFICE):
            self.assertEqual((credentials.tenant(), credentials.env("TJAM_USERNAME")), ("office-a", "fulano"))
        with self.cache.scope({**OFFICE, "id": "office-b"}):
            self.assertEqual((credentials.tenant(), credentials.env("TJAM_USERNAME")), ("office-b", "sicrana"))

    def test_what_a_call_saves_in_its_scope_does_not_reach_the_kept_values(self):
        saved = []
        with self.cache.scope(OFFICE, saver=lambda name, value: saved.append(name)):
            credentials.save("ADVBOX_DEVICE_ID", "two")
            self.assertEqual(credentials.env("ADVBOX_DEVICE_ID"), "two")
        self.assertEqual(saved, ["ADVBOX_DEVICE_ID"])
        with self.cache.scope(OFFICE):  # the saver of this test stored nothing: the vault still says "one"
            self.assertEqual(credentials.env("ADVBOX_DEVICE_ID"), "one")

    def test_the_profile_is_part_of_what_is_kept(self):
        with mock.patch.dict(os.environ, {"JURISYNC_CUSTOMERS_DIR": str(self.root / "customers")}):
            office = self.profile("ficticio", '[env]\nset = { ADVBOX_ALLOW_WRITES = "true" }\n')
            with self.cache.scope(office):
                self.assertEqual(credentials.env("ADVBOX_ALLOW_WRITES"), "true")
                granted = credentials.signature()
            self.profile("ficticio", '[env]\nset = { ADVBOX_ALLOW_WRITES = "false" }\n')
            with self.cache.scope(office):
                self.assertEqual(credentials.env("ADVBOX_ALLOW_WRITES"), "false")
                self.assertNotEqual(credentials.signature(), granted)
            with self.cache.scope(OFFICE):  # the office moved off the profile (tenant row changed)
                self.assertEqual(credentials.env("ADVBOX_ALLOW_WRITES"), "")


class OfferedTest(CacheCase):
    def offered(self, office=OFFICE, connector="projudi"):
        def compute(name):
            self.computed.append((credentials.tenant(), name))
            return tuple(key for key in ("tjam-1g", "tjgo-1g") if credentials.env("TJAM_USERNAME") or key == "tjgo-1g")

        with self.cache.scope(office):
            return self.cache.offered(connector, compute)

    def setUp(self):
        super().setUp()
        self.computed = []

    def test_worked_out_once_per_office_and_connector(self):
        self.assertEqual(self.offered(), ("tjam-1g", "tjgo-1g"))
        self.assertEqual(self.offered(), ("tjam-1g", "tjgo-1g"))
        self.assertEqual(self.computed, [("office-a", "projudi")])
        self.offered(connector="stj")
        self.vault.put("office-b", {})
        self.assertEqual(self.offered({**OFFICE, "id": "office-b"}), ("tjgo-1g",))
        self.assertEqual(self.computed, [("office-a", "projudi"), ("office-a", "stj"), ("office-b", "projudi")])

    def test_a_login_removed_from_the_vault_is_no_longer_offered(self):
        self.assertEqual(self.offered(), ("tjam-1g", "tjgo-1g"))
        self.vault.put("office-a", {})  # the operator's CLI, another process
        self.assertEqual(self.offered(), ("tjgo-1g",))

    def test_a_value_the_server_renews_keeps_the_answer(self):
        self.offered()
        self.vault.update("office-a", "ADVBOX_DEVICE_ID", "two")
        with self.cache.scope(OFFICE):
            self.assertEqual(credentials.env("ADVBOX_DEVICE_ID"), "two")  # read again: the entry changed
        self.offered()
        self.assertEqual(self.computed, [("office-a", "projudi")])  # same signature: nothing a login depends on moved

    def test_a_changed_profile_is_worked_out_again(self):
        with mock.patch.dict(os.environ, {"JURISYNC_CUSTOMERS_DIR": str(self.root / "customers")}):
            office = self.profile("ficticio", "")
            self.offered(office)
            self.offered(office)
            self.assertEqual(len(self.computed), 1)
            self.profile("ficticio", "# the method of a portal changed\n")
            self.offered(office)
            self.assertEqual(len(self.computed), 2)


class EndpointTest(endpoint.PortalChoicesTest):
    def test_the_portals_follow_the_vault_between_requests(self):
        computed = []
        patch = mock.patch(
            "jurisync.connectors.projudi.server.configured_portals",
            lambda: computed.append(credentials.tenant()) or endpoint.configured("projudi")(),
        )
        with patch, TestClient(self.app, base_url=BASE) as client:
            send = self.mcp(client, self.token(client, "user@office-b.test", resource=f"{BASE}/mcp"))
            description = lambda: self.tools(send)["projudi_get_process"]["description"]  # noqa: E731
            enum = lambda: description().partition(PORTAL_NOTE)[2].rstrip(".").split(", ")  # noqa: E731
            self.assertEqual(enum(), ["tjgo-1g", "tjam-1g"])
            self.assertEqual(enum(), ["tjgo-1g", "tjam-1g"])
            self.call(send, "projudi_get_process", {"number": "1", "portal": "tjgo-1g"})
            self.assertEqual(computed, ["office-b"])
            self.vault.put("office-b", {"CONFIGURED": "tjam-1g,stj"})  # the office lost its tjgo-1g login
            self.assertEqual(enum(), ["tjam-1g"])
            refused = self.call(send, "projudi_get_process", {"number": "1", "portal": "tjgo-1g"})
            self.assertIn("no login is configured for tjgo-1g", refused["content"][0]["text"])
            self.assertEqual(computed, ["office-b", "office-b"])
