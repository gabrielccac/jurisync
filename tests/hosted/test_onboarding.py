"""Offline checks for registering an office's access: certificate, per-portal login, test-before-save, history."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pyotp

from jurisync import portals
from jurisync.core import credentials
from jurisync.core.session_pool import SessionPool
from jurisync.hosted import access, cli
from jurisync.hosted.throttle import Throttle
from jurisync.hosted.vault import generate_key

from .test_hosted import make_p12_bytes

SECRET = "JBSWY3DPEHPK3PXP"


class AccessRulesTest(unittest.TestCase):
    def test_a_password_login_replaces_only_this_portal(self):
        trf1 = portals.pje("trf1-1g")
        values = {"PJE_2G_USERNAME": "outro", "PJE_1G_CERT": "true", "PJE_A1_PIN": "1"}
        updated = {**access.without_portal(values, trf1), "TRF1_1G_USERNAME": "123", "TRF1_1G_PASSWORD": "s"}
        self.assertNotIn("PJE_1G_CERT", updated)
        self.assertEqual(updated["PJE_2G_USERNAME"], "outro")
        self.assertEqual(access.portal_state(trf1, updated, {}).method, access.PASSWORD)

    def test_the_certificate_is_the_method_when_the_portal_opts_in_or_only_takes_it(self):
        trf1, trf5 = portals.pje("trf1-1g"), portals.pje("trf5-1g")
        files = {access.A1_FILE: b"x"}
        values = {access.A1_PIN: "pin", "TRF1_1G_CERT": "yes"}
        self.assertEqual(access.portal_state(trf1, values, files).method, access.CERTIFICATE)
        self.assertEqual(access.portal_state(trf5, {}, files).method, access.CERTIFICATE)
        self.assertIsNone(access.portal_state(trf1, {}, {}).method)

    def test_undeclared_portals_use_connector_defaults_and_legacy_credentials(self):
        tjse = portals.eproc("tjse-1g")
        trf5 = portals.pje("trf5-1g")
        certificate = {access.A1_FILE: b"fake"}
        eproc_password = {"TJSE_1G_USUARIO": "advogada-teste", "TJSE_1G_SENHA": "senha-teste", "TJSE_1G_2FA_QR": "qr"}
        state = access.portal_state(tjse, {**eproc_password, access.A1_PIN: "pin"}, certificate)
        self.assertEqual(state.method, access.PASSWORD)
        self.assertEqual(state.username, "advogada-teste")
        self.assertTrue(state.has_authenticator)
        state = access.portal_state(
            trf5, {"PJE_TRF5_USUARIO": "advogada-teste", "PJE_TRF5_SENHA": "senha-teste"}, certificate
        )
        self.assertEqual(state.method, access.PASSWORD)

    def test_other_connectors_use_their_own_certificate_and_password_routes(self):
        esaj = portals.esaj("tjsp-esaj")
        values = {"TJSP_ESAJ_USERNAME": "advogada-teste", "TJSP_ESAJ_PASSWORD": "senha-teste", "ESAJ_A1_PIN": "pin"}
        self.assertEqual(access.portal_state(esaj, values, {"ESAJ_A1_P12": b"fake"}).method, access.CERTIFICATE)
        jpe = portals.jpe("tjmg-jpe-2g")
        values = {
            "TJMG_JPE_2G_LOGIN": "login-teste",
            "TJMG_JPE_2G_LOGIN_PASSWORD": "senha-teste",
            "TJMG_JPE_2G_USERNAME": "00000000000",
            "TJMG_JPE_2G_PASSWORD": "senha-teste",
        }
        state = access.portal_state(jpe, values, {})
        self.assertEqual(state.method, access.PASSWORD)
        self.assertEqual(state.username, "login-teste")

    def test_certificate_is_described_without_exposing_it(self):
        data, pin = make_p12_bytes("Advogada Teste", "pin-1")
        info = access.read_certificate(data, pin)
        self.assertEqual(info.holder, "Advogada Teste")
        self.assertFalse(info.expired)
        with self.assertRaises(ValueError):
            access.read_certificate(data, "errado")


class ForgetAndThrottleTest(unittest.TestCase):
    def test_forget_drops_only_the_current_tenants_login(self):
        pool = SessionPool(login=lambda portal: object(), refresh=lambda portal, s: s, close=lambda s: None)
        with credentials.scope("a"), pool.session("trf1-1g") as first:
            pass
        with credentials.scope("b"), pool.session("trf1-1g") as other:
            pass
        with credentials.scope("a"):
            pool.forget("trf1-1g")
            with pool.session("trf1-1g") as again:
                pass
        with credentials.scope("b"), pool.session("trf1-1g") as same:
            pass
        self.assertIsNot(first, again)
        self.assertIs(other, same)

    def test_throttle_blocks_after_repeated_failures(self):
        now = [0.0]
        throttle = Throttle(max_failures=3, window=60, clock=lambda: now[0])
        for _ in range(3):
            throttle.fail("x@y")
        self.assertTrue(throttle.blocked("x@y"))
        self.assertFalse(throttle.blocked("z@y"))
        now[0] = 61
        self.assertFalse(throttle.blocked("x@y"))


class OperatorCommandsTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(
            os.environ, {"JURISYNC_HOSTED_DIR": self.directory.name, "JURISYNC_VAULT_KEY": generate_key()}
        )
        self.env.start()
        self.said = []
        self.cli(["tenant", "add", "office-a", "--name", "A"])

    def tearDown(self):
        self.env.stop()
        self.directory.cleanup()

    def cli(self, argv):
        return cli.main(argv, say=self.said.append)

    def test_stored_access_can_be_listed_tested_and_removed(self):
        data, pin = make_p12_bytes("Advogado Teste", "pin-9")
        uri = pyotp.TOTP(SECRET).provisioning_uri(name="PJe")
        values = {access.A1_PIN: pin, "TRF1_1G_USERNAME": "123", "TRF1_1G_PASSWORD": "certa", "TRF1_1G_2FA_DATA": uri}
        cli.open_vault().put("office-a", values, {access.A1_FILE: data})

        def login(portal):
            self.assertEqual((credentials.tenant(), credentials.env("TRF1_1G_PASSWORD")), ("office-a", "certa"))

        with mock.patch.object(access, "check_login", side_effect=login):
            self.cli(["portal", "check", "office-a", "trf1-1g"])
        with mock.patch.object(access, "check_login", side_effect=RuntimeError("Invalid password")):
            with self.assertRaises(SystemExit):
                self.cli(["portal", "check", "office-a", "trf1-2g"])
        self.said.clear()
        self.cli(["portal", "list", "office-a"])
        self.assertIn("Certificado A1: Advogado Teste", " ".join(self.said))
        self.assertTrue(
            any(line.startswith("trf1-1g") and "login com senha" in line and "OK" in line for line in self.said)
        )
        self.assertTrue(any(line.startswith("trf1-2g") and "falhou" in line for line in self.said))

        self.cli(["portal", "remove", "office-a", "trf1-1g"])
        self.cli(["certificate", "remove", "office-a"])
        self.assertEqual(cli.open_vault().get("office-a"), ({}, {}))
        self.said.clear()
        self.cli(["history", "office-a"])
        joined = " ".join(self.said)
        for action in (
            "teste de login OK",
            "teste de login falhou",
            "acesso ao portal removido",
            "certificado A1 removido",
        ):
            self.assertIn(action, joined)
        self.assertNotIn("certa", joined)

    def test_portals_of_every_system_are_listed_removed_and_forgotten(self):
        data, pin = make_p12_bytes("Advogado Teste", "pin-9")
        values = {access.A1_PIN: pin, "TJMG_1G_USERNAME": "123", "TJMG_1G_PASSWORD": "s", "TJMG_1G_2FA_DATA": SECRET}
        cli.open_vault().put("office-a", values, {access.A1_FILE: data})
        self.said.clear()
        self.cli(["portal", "list", "office-a"])
        listed = [line.split()[0] for line in self.said[1:]]
        self.assertEqual(listed, ["tjmg-1g"])  # the office's portals, not all 64 of the PJe
        self.assertIn("Eproc", self.said[1])
        self.assertIn("login com senha", self.said[1])

        with mock.patch.object(access, "forget") as forget:
            self.cli(["portal", "remove", "office-a", "tjmg-1g"])
            self.assertEqual(cli.open_vault().get("office-a")[0], {access.A1_PIN: pin})
            forget.reset_mock()
            self.cli(["certificate", "remove", "office-a"])
        forgotten = {call.args[0] for call in forget.call_args_list}
        self.assertLessEqual({"trf1-1g", "tjmg-1g", "tjsp-esaj", "tjgo-1g", "stj"}, forgotten)  # the A1 logs in to all

    def test_portal_list_resolves_each_offices_profile_and_auth_overrides(self):
        root = Path(self.directory.name, "customers")
        profile = root / "escritorio-ficticio"
        profile.mkdir(parents=True)
        (profile / "portals.toml").write_text(
            '[tjmg-1g]\nmethod = "certificate_totp"\n'
            '[trf5-1g]\nmethod = "password_totp"\n'
            '[tjsc-1g]\nmethod = "a3_totp"\n'
            '[trf1-1g]\nmethod = "certificate_totp"\n'
            '[env]\nset = { TRF1_1G_AUTH = "a3" }\n',
            encoding="utf-8",
        )
        data, pin = make_p12_bytes("Advogada Teste", "pin-9")
        values = {
            access.A1_PIN: pin,
            "TJMG_1G_USERNAME": "advogada-teste",
            "TJMG_1G_PASSWORD": "senha-teste",
            "TJMG_1G_2FA_QR": "qr",
            "TRF5_1G_USERNAME": "advogada-teste",
            "TRF5_1G_PASSWORD": "senha-teste",
        }
        with mock.patch.dict(os.environ, {"JURISYNC_CUSTOMERS_DIR": str(root), "EPROC_AUTH": "a3", "PJE_AUTH": "a3"}):
            self.cli(["tenant", "add", "office-b", "--name", "B", "--customer", profile.name])
            vault = cli.open_vault()
            for tenant in ("office-a", "office-b"):
                vault.put(tenant, values, {access.A1_FILE: data})

            def listed(tenant):
                self.said.clear()
                self.cli(["portal", "list", tenant])
                return {line.split()[0]: line for line in self.said[1:]}

            profile_rows = listed("office-b")
            self.assertIn("certificado A1", profile_rows["tjmg-1g"])
            self.assertIn("2FA=sim", profile_rows["tjmg-1g"])
            self.assertIn("login com senha", profile_rows["trf5-1g"])
            self.assertIn("certificado A3", profile_rows["tjsc-1g"])
            self.assertIn("certificado A3", profile_rows["trf1-1g"])
            plain_rows = listed("office-a")
            self.assertIn("login com senha", plain_rows["tjmg-1g"])
            self.assertIn("certificado A1", plain_rows["trf5-1g"])

    def test_bundle_import_can_require_a_login_check(self):
        from jurisync.install import credentials_bundle

        bundle = Path(self.directory.name) / "office.jurisync"
        env = {"PJE_1G_USERNAME": "1", "PJE_1G_PASSWORD": "2", "PJE_1G_2FA_DATA": SECRET, "ADVBOX_PASSWORD": "x"}
        bundle.write_text(credentials_bundle.seal(env, "senha-do-pacote-123"), encoding="utf-8")
        argv = ["secrets", "import-bundle", "office-a", str(bundle), "--portal", "trf1-1g", "--check"]
        with mock.patch("getpass.getpass", return_value="senha-do-pacote-123"):
            with (
                mock.patch.object(access, "check_login", side_effect=RuntimeError("bad")),
                self.assertRaises(SystemExit),
            ):
                self.cli(argv)
            self.assertEqual(cli.open_vault().get("office-a"), ({}, {}))
            with mock.patch.object(access, "check_login"):
                self.cli(argv)
        values, _ = cli.open_vault().get("office-a")
        self.assertEqual(values["PJE_1G_PASSWORD"], "2")
        self.assertNotIn("ADVBOX_PASSWORD", values)


if __name__ == "__main__":
    unittest.main()
