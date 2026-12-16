"""Provisioning offices from customers/<name>/: the plan, the sealed bundle per office and the import on the server."""

import errno
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pytest
from mcp.server.mcpserver import MCPServer
from starlette.testclient import TestClient

from jurisync import customers
from jurisync.core import credentials
from jurisync.hosted import cli, provision
from jurisync.hosted.app import REQUIRE_RESOURCE_FLAG, build_app
from jurisync.hosted.store import Store
from jurisync.hosted.vault import Vault, generate_key, load_key
from tests.portability import assert_mode

from .test_hosted import make_p12_bytes
from .test_office_endpoint import OfficeCase
from .test_signin_security import BASE, PASSWORD, ping


@pytest.mark.parametrize(
    ("profile", "error"),
    [
        ('[env]\nset = { PJE_1G_CERT = "true" }', None),
        ('[env]\nset = { PJE_1G_CERT = "false" }', "contradicts"),
        ("[env]\nset = [1]", r"\[env\]\.set must be a table"),
        ("[env]\nset = []", r"\[env\]\.set must be a table"),
        ('[env]\nset = "P1"', r"\[env\]\.set must be a table"),
        ("secrets = [1]", "secrets must be a list"),
    ],
)
def test_setup_and_provision_validate_the_same_profile(tmp_path, monkeypatch, profile, error):
    monkeypatch.setenv("JURISYNC_CUSTOMERS_DIR", str(tmp_path / "installed"))
    customer = "office-a"
    office = {"customer": customer, "portals": ["trf1-1g"]}
    profile_text = '[trf1-1g]\nmethod = "certificate_totp"\n' + profile
    installed = customers.customer_dir(customer) / "portals.toml"
    source = tmp_path / "profiles" / customer / "portals.toml"
    for path in (installed, source):
        path.parent.mkdir(parents=True)
        path.write_bytes(profile_text.encode())

    if error is None:
        assert customers.load_setup(customer)["trf1-1g"].method == "certificate_totp"
        assert customers.fixed_variables(customer)["TRF1_1G_CERT"] == "true"
        assert provision.prepare_profile(tmp_path, office, local=False) == {installed: profile_text.encode()}
    else:
        with pytest.raises(ValueError, match=error):
            customers.load_setup(customer)
        with pytest.raises(ValueError, match=error):
            customers.fixed_variables(customer)
        with pytest.raises(ValueError, match=error):
            provision.prepare_profile(tmp_path, office, local=False)


SECRET = "JBSWY3DPEHPK3PXP"

# An A1 office that opts out of ADVBOX writes, a password office with legacy names, and an A3 office.
PROFILES = {
    "alfa": (
        """
[trf5-1g]
method = "certificate_totp"
secrets = ["PJE_A1_P12", "PJE_A1_PIN", "PJE_TRF5_2FA_DATA|PJE_TRF5_2FA_QR"]

[trf1-1g]
method = "certificate_totp"
secrets = ["PJE_A1_P12", "PJE_A1_PIN", "PJE_1G_2FA_DATA"]

[env]
secrets = ["ADVBOX_EMAIL", "ADVBOX_PASSWORD"]
set = { PJE_1G_CERT = "true" }
""",
        {
            "PJE_A1_P12": "cert.pfx",
            "PJE_A1_PIN": "pin-alfa",
            "PJE_TRF5_2FA_DATA": SECRET,
            "PJE_1G_2FA_DATA": SECRET,
            "ADVBOX_EMAIL": "alfa@advbox.test",
            "ADVBOX_PASSWORD": "advbox-secret",
            "ADVBOX_ALLOW_WRITES": "false",
            "ADVBOX_BASE_URL": "https://advbox.example.invalid",
            "PJE_ALLOW_DRAFT_WRITES": "true",
            "OUTRO_SERVICO_API_KEY": "outro-secret",
        },
    ),
    "beta": (
        """
[trf4-1g-sc]
method = "browser_totp"
secrets = ["TRF4_1G_SC_USERNAME|TRF4_1G_SC_USUARIO", "TRF4_1G_SC_PASSWORD|TRF4_1G_SC_SENHA", "TRF4_1G_SC_2FA_DATA|TRF4_1G_SC_EXPORT_DATA"]

[trf4-1g-rs]
method = "browser_totp"
secrets = ["TRF4_1G_RS_USERNAME", "TRF4_1G_RS_PASSWORD", "TRF4_1G_RS_2FA_DATA"]
""",
        {
            "TRF4_1G_SC_USUARIO": "user-beta",
            "TRF4_1G_SC_SENHA": "senha-beta",
            "TRF4_1G_SC_EXPORT_DATA": SECRET,
            "TRF4_1G_SC_OTP_PROFILE_INDEX": "0",
        },
    ),
    "gama": (
        """
[trf1-1g]
method = "password_totp"
secrets = ["PJE_1G_USERNAME", "PJE_1G_PASSWORD", "PJE_1G_2FA_DATA"]

[tjpe-1g]
method = "certificate_totp"
secrets = ["PJE_A3_PIN", "TJPE_1G_2FA_DATA"]

[env]
secrets = ["PJE_AUTH", "PJE_A3_PIN"]
""",
        {
            "PJE_1G_USERNAME": "123",
            "PJE_1G_PASSWORD": "senha-gama",
            "PJE_1G_2FA_DATA": SECRET,
            "TJPE_1G_2FA_DATA": SECRET,
            "PJE_AUTH": "a3",
            "PJE_A3_PIN": "pin-token",
        },
    ),
    "delta": (
        """
[trf1-1g]
method = "password_totp"
secrets = ["PJE_1G_USERNAME", "PJE_1G_PASSWORD", "PJE_1G_2FA_DATA"]

[tjsp-1g]
method = "certificate_totp"
secrets = ["PJE_A3_PIN", "TJSP_1G_2FA_DATA"]
""",
        {
            "PJE_1G_USERNAME": "456",
            "PJE_1G_PASSWORD": "senha-delta",
            "PJE_1G_2FA_DATA": SECRET,
            "PJE_A3_PIN": "delta-pin",
        },
    ),
}
# delta keeps its local install (settings.toml [hosted] mode = "local").
LOCAL_SETTINGS = '[hosted]\nmode = "local"\nreason = "A3 — instalação local"\n'
VALUES = [value for _, env in PROFILES.values() for value in env.values() if len(value) > 4 and value != "true"]


class ProvisionCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.ours = self.root / "ours" / "customers"
        for name, (profile, env) in PROFILES.items():
            folder = self.ours / name
            folder.mkdir(parents=True)
            (folder / "portals.toml").write_text(profile, encoding="utf-8")
            (folder / ".env").write_text("".join(f"{key}={value}\n" for key, value in env.items()), encoding="utf-8")
        (self.ours / "delta" / "settings.toml").write_text(LOCAL_SETTINGS, encoding="utf-8")
        self.p12, self.pin = make_p12_bytes("Advogada Alfa", "pin-alfa")
        (self.ours / "alfa" / "cert.pfx").write_bytes(self.p12)
        self.out = self.root / "rollout"
        self.passphrase = self.root / "secret" / "rollout.passphrase"
        self.said = []

    def export(self, *only):
        with mock.patch.dict(os.environ, {"JURISYNC_CUSTOMERS_DIR": str(self.ours)}):
            return provision.export(self.out, self.passphrase, only=list(only) or None, say=self.said.append)

    def server(self):
        """Environment of the server: its own data dir, vault key and customers dir."""
        return {
            "JURISYNC_HOSTED_DIR": str(self.root / "server" / "hosted"),
            "JURISYNC_VAULT_KEY": self.key,
            "JURISYNC_CUSTOMERS_DIR": str(self.root / "server" / "customers"),
        }

    key = generate_key()


class PlanTest(ProvisionCase):
    def test_each_office_gets_every_declared_portal_and_checks_those_it_can_log_in_to(self):
        offices = {plan.tenant: plan for plan in self.export()}
        alfa, beta, gama = offices["alfa"], offices["beta"], offices["gama"]
        self.assertEqual(alfa.portals, ["trf5-1g", "trf1-1g", "advbox"])
        self.assertEqual(alfa.connectors, ["pje", "djen", "advbox"])
        self.assertEqual(alfa.endpoints, ["/tribunais/mcp", "/advbox/mcp"])
        # Every served portal gets its first login; ADVBOX has no device id yet, so its login waits for the code.
        self.assertEqual(alfa.checks, ["trf5-1g", "trf1-1g"])
        self.assertIn(f"advbox: {provision.NO_DEVICE}", alfa.notes)
        self.assertTrue(any("OUTRO_SERVICO_API_KEY" in note for note in alfa.notes))
        # Legacy names count once renamed; the portal without its password stays listed, unchecked, with the reason.
        self.assertEqual(beta.portals, ["trf4-1g-sc", "trf4-1g-rs"])
        self.assertNotIn("trf4-1g-rs", beta.checks)
        self.assertTrue(
            any(note.startswith("trf4-1g-rs: faltam") and "TRF4_1G_RS_USERNAME" in note for note in beta.notes)
        )
        self.assertEqual(beta.renamed["TRF4_1G_SC_USUARIO"], "TRF4_1G_SC_USERNAME")
        self.assertEqual(beta.connectors, ["eproc", "djen"])
        self.assertEqual(beta.endpoints, ["/tribunais/mcp"])
        # The A3 portal stays out; the password portal goes in, flagged because the local install used the token.
        self.assertEqual(gama.portals, ["trf1-1g"])
        self.assertIn("A3", gama.skipped["tjpe-1g"])
        self.assertTrue(any("PJE_AUTH=a3" in note for note in gama.notes))

    def test_output_and_plan_never_carry_a_value(self):
        self.export()
        text = "\n".join(self.said) + (self.out / provision.PLAN).read_text(encoding="utf-8")
        for value in VALUES:
            self.assertNotIn(value, text)
        for path in [self.out / provision.PLAN, self.passphrase, *self.out.glob("*.jurisync")]:
            assert_mode(self, path, 0o600)

    def test_the_passphrase_file_travels_apart_from_the_bundles(self):
        with self.assertRaises(SystemExit):
            provision.export(self.out, self.out / "passphrase", say=self.said.append)

    def test_users_written_in_the_plan_survive_a_new_export(self):
        self.export()
        plan = json.loads((self.out / provision.PLAN).read_text(encoding="utf-8"))
        plan["offices"][0]["users"] = ["pessoa@alfa.test"]
        (self.out / provision.PLAN).write_text(json.dumps(plan), encoding="utf-8")
        self.export("alfa")
        offices = {
            office["tenant"]: office
            for office in json.loads((self.out / provision.PLAN).read_text(encoding="utf-8"))["offices"]
        }
        self.assertEqual(offices["alfa"]["users"], ["pessoa@alfa.test"])
        self.assertEqual(set(offices), {"alfa", "beta", "gama", "delta"})


class LocalOfficeTest(ProvisionCase):
    def test_a_local_office_is_planned_with_nothing_for_the_server(self):
        offices = {plan.tenant: plan for plan in self.export()}
        delta = offices["delta"]
        self.assertEqual((delta.mode, delta.reason), ("local", "A3 — instalação local"))
        self.assertEqual((delta.portals, delta.connectors, delta.checks), ([], [], []))
        self.assertEqual(set(delta.skipped), {"trf1-1g", "tjsp-1g"})
        self.assertFalse((self.out / "delta.jurisync").exists())
        self.assertTrue((self.out / "profiles" / "delta" / "settings.toml").is_file())
        self.assertTrue(any("só local" in line for line in self.said))

    def test_apply_keeps_only_a_record_and_drops_what_an_earlier_hosted_setup_left(self):
        self.export()
        environment = {**ProvisionCase.server(self), "JURISYNC_CUSTOMERS_DIR": str(self.ours)}
        with mock.patch.dict(os.environ, environment):
            store, vault = cli.open_store(), cli.open_vault()
            self.addCleanup(store.close)
            # delta was hosted before the switch: connectors, vault and a user.
            store.add_tenant("delta", "Delta", customer="delta", connectors=["pje", "djen"])
            store.add_user("antiga@delta.test", "delta", PASSWORD)
            vault.put("delta", {"PJE_1G_PASSWORD": "senha-delta"})
            store.save_check("delta", "trf1-1g", True, "login OK")
            plan = json.loads((self.out / provision.PLAN).read_text(encoding="utf-8"))
            for office in plan["offices"]:
                office["users"] = [f"advogada@{office['tenant']}.test"]
            (self.out / provision.PLAN).write_text(json.dumps(plan), encoding="utf-8")
            provision.apply(self.out, self.passphrase, say=self.said.append)
            office = store.tenant("delta")
            self.assertEqual((office["mode"], office["connectors"]), ("local", []))
            self.assertEqual(vault.names("delta"), ([], []))
            self.assertEqual(store.users("delta"), [])
            self.assertEqual(store.checks("delta"), {})
            with self.assertRaises(ValueError):
                store.add_user("nova@delta.test", "delta", PASSWORD)
            said = []
            cli.main(["tenant", "list"], say=said.append)
            self.assertIn("delta\tDelta\tperfil=delta\tsó local: A3 — instalação local", said)
            said.clear()
            cli.main(["portal", "list", "delta"], say=said.append)
            self.assertEqual(said, ["delta: só local (A3 — instalação local); nenhum portal no servidor"])
            with self.assertRaises(SystemExit):
                cli.main(["secrets", "import-bundle", "delta", str(self.out / "alfa.jurisync")], say=said.append)
            with self.assertRaises(SystemExit):
                cli.main(["tenant", "connectors", "delta", "pje"], say=said.append)
        for value in VALUES:
            self.assertNotIn(value, "\n".join(self.said))


class ApplyTest(ProvisionCase):
    def test_apply_checks_every_bundle_before_updating_any_office(self):
        self.export("alfa", "beta")
        (self.out / "alfa.jurisync").unlink()
        with mock.patch.dict(os.environ, self.server()), cli.open_store() as store:
            store.add_tenant("beta", "P2", customer="beta", connectors=["pje"])
            target = self.root / "server" / "customers" / "beta" / "portals.toml"
            target.parent.mkdir(parents=True)
            target.write_text("# original profile\n", encoding="utf-8")
            vault = cli.open_vault()
            vault.put("beta", {"ORIGINAL": "P2"})

            with self.assertRaises(FileNotFoundError):
                provision.apply(self.out, self.passphrase, say=self.said.append)

            self.assertIsNone(store.tenant("alfa"))
            self.assertFalse((target.parent.parent / "alfa").exists())
            self.assertEqual(store.tenant("beta")["connectors"], ["pje"])
            self.assertEqual(target.read_text(encoding="utf-8"), "# original profile\n")
            self.assertEqual(vault.names("beta"), (["ORIGINAL"], []))

    def test_apply_checks_later_profiles_before_applying_the_first_office(self):
        self.export("alfa", "beta")
        (self.out / "profiles" / "beta" / "portals.toml").write_text(
            '[trf4-1g-sc]\nmethod = "invalid"\n', encoding="utf-8"
        )
        with mock.patch.dict(os.environ, self.server()), cli.open_store() as store:
            with self.assertRaisesRegex(ValueError, "method"):
                provision.apply(self.out, self.passphrase, say=self.said.append)
            self.assertEqual(store.tenants(), [])
            self.assertFalse((self.root / "server" / "customers").exists())

    def test_failure_rolls_back_only_the_office_in_progress(self):
        self.export("alfa", "beta")
        old_log = Store.log

        def fail_on_beta_user(store, tenant, actor, action, detail=""):
            if tenant == "beta" and detail == "advogada@beta.test":
                raise OSError("simulated audit failure")
            old_log(store, tenant, actor, action, detail)

        with mock.patch.dict(os.environ, self.server()), cli.open_store() as store:
            store.add_tenant("beta", "P2", customer="beta", connectors=["pje"])
            target = self.root / "server" / "customers" / "beta" / "portals.toml"
            target.parent.mkdir(parents=True)
            target.write_text("# original profile\n", encoding="utf-8")
            vault = cli.open_vault()
            vault.put("beta", {"ORIGINAL": "P2"})
            store.save_check("beta", "trf1-1g", True, "OK")

            with mock.patch.object(Store, "log", fail_on_beta_user), self.assertRaisesRegex(OSError, "audit failure"):
                self.apply()

            self.assertEqual(store.tenant("alfa")["connectors"], ["pje", "djen", "advbox"])
            [passwords] = Path(self.server()["JURISYNC_HOSTED_DIR"]).glob("new-user-passwords-*.txt")
            [row] = passwords.read_text(encoding="utf-8").splitlines()
            email, tenant, password = row.split("\t")
            self.assertEqual(store.authenticate(email, password), tenant)
            self.assertEqual(store.tenant("beta")["connectors"], ["pje"])
            self.assertEqual(target.read_text(encoding="utf-8"), "# original profile\n")
            self.assertEqual(vault.names("beta"), (["ORIGINAL"], []))
            self.assertEqual(set(store.checks("beta")), {"trf1-1g"})
            self.assertEqual(store.users("beta"), [])
            self.assertEqual(store.history("beta"), [])

    def test_disk_full_during_password_write_restores_the_profile_and_vault(self):
        self.export("beta")
        write_atomic = provision.write_atomic
        disk_full = False

        def write_until_full(path, data, mode=0o600):
            nonlocal disk_full
            if path.name.startswith("new-user-passwords-"):
                self.assertNotEqual(target.read_bytes(), original_profile)
                self.assertNotEqual(vault_path.read_bytes(), original_vault)
                disk_full = True
            if disk_full:
                raise OSError(errno.ENOSPC, "No space left on device")
            write_atomic(path, data, mode)

        with mock.patch.dict(os.environ, self.server()), cli.open_store() as store:
            store.add_tenant("beta", "P2", customer="beta", connectors=["pje"])
            target = customers.customer_dir("beta") / "portals.toml"
            target.parent.mkdir(parents=True)
            original_profile = b"# original profile\n"
            target.write_bytes(original_profile)
            vault = cli.open_vault()
            vault.put("beta", {"ORIGINAL": "P2"})
            vault_path = vault._path("beta")
            original_vault = vault_path.read_bytes()

            with mock.patch.object(provision, "write_atomic", write_until_full), self.assertRaises(OSError) as raised:
                self.apply()

            self.assertEqual(raised.exception.errno, errno.ENOSPC)
            self.assertEqual(store.tenant("beta")["connectors"], ["pje"])
            self.assertEqual(store.users("beta"), [])
            self.assertEqual(store.history("beta"), [])
            self.assertEqual(target.read_bytes(), original_profile)
            self.assertEqual(vault_path.read_bytes(), original_vault)
            self.assertEqual(set(target.parent.iterdir()), {target})
            self.assertEqual({path for path in vault_path.parent.iterdir() if path.suffix != ".lock"}, {vault_path})

    def test_apply_rejects_a_reserved_id_before_any_office_is_written(self):
        self.export("alfa", "beta")
        with mock.patch.dict(os.environ, self.server()), cli.open_store() as store:
            store.add_tenant("beta", "P1")
            store.remove_tenant("beta")
            target = self.root / "server" / "customers" / "beta" / "portals.toml"
            target.parent.mkdir(parents=True)
            target.write_text("# original profile\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "beta.*reserved"):
                provision.apply(self.out, self.passphrase, say=self.said.append)
            self.assertEqual(target.read_text(encoding="utf-8"), "# original profile\n")
            self.assertFalse((target.parent.parent / "alfa").exists())
            self.assertIsNone(store.tenant("alfa"))
            self.assertEqual(cli.open_vault().names("alfa"), ([], []))

    def test_manual_tenant_creation_is_recorded_in_admin_history(self):
        with mock.patch.dict(os.environ, self.server()):
            cli.main(["tenant", "add", "office-a", "--name", "P1"], say=self.said.append)
            history = []
            cli.main(["history", "office-a"], say=history.append)
            self.assertEqual(len(history), 1)
            self.assertIn("operador", history[0])
            self.assertIn("escrit\u00f3rio criado", history[0])

    def apply(self):
        plan = json.loads((self.out / provision.PLAN).read_text(encoding="utf-8"))
        for office in plan["offices"]:
            office["users"] = [f"advogada@{office['tenant']}.test"]
        (self.out / provision.PLAN).write_text(json.dumps(plan), encoding="utf-8")
        with mock.patch.dict(os.environ, self.server()):
            provision.apply(self.out, self.passphrase, say=self.said.append)
            store = cli.open_store()
            self.addCleanup(store.close)
            return store, cli.open_vault()

    def test_the_server_gets_tenants_vault_profiles_and_users(self):
        self.export()
        store, vault = self.apply()
        self.assertEqual(store.tenant("alfa")["connectors"], ["pje", "djen", "advbox"])
        self.assertEqual(store.tenant("gama")["customer"], "gama")
        values, files = vault.get("alfa")
        self.assertEqual(files["PJE_A1_P12"], self.p12)
        self.assertEqual(values["ADVBOX_ALLOW_WRITES"], "false")
        self.assertEqual(values["ADVBOX_BASE_URL"], "https://advbox.example.invalid")  # the office's own address
        self.assertNotIn("PJE_1G_CERT", values)  # pinned in the profile: the server reads it there, never a copy
        for never in ("PJE_ALLOW_DRAFT_WRITES", "OUTRO_SERVICO_API_KEY"):
            self.assertNotIn(never, values)
        beta, _ = vault.get("beta")
        self.assertEqual(beta["TRF4_1G_SC_USERNAME"], "user-beta")
        self.assertNotIn("TRF4_1G_SC_USUARIO", beta)
        self.assertEqual(beta["TRF4_1G_SC_OTP_PROFILE_INDEX"], "0")
        gama, _ = vault.get("gama")
        self.assertEqual(set(gama), {"PJE_1G_USERNAME", "PJE_1G_PASSWORD", "PJE_1G_2FA_DATA"})
        self.assertTrue((self.root / "server" / "customers" / "beta" / "portals.toml").is_file())
        self.assertEqual(store.authenticate("advogada@alfa.test", "wrong-password-x"), None)
        [passwords] = Path(self.server()["JURISYNC_HOSTED_DIR"]).glob("new-user-passwords-*.txt")
        email, tenant, password = passwords.read_text(encoding="utf-8").splitlines()[0].split("\t")
        self.assertEqual(store.authenticate(email, password), tenant)
        self.assertFalse(store.must_change(email))  # nobody is forced to change the password
        assert_mode(self, passwords, 0o600)
        text = "\n".join(self.said)
        for value in [*VALUES, password]:
            self.assertNotIn(value, text)

    def test_apply_again_updates_without_duplicating_users(self):
        self.export()
        self.apply()
        store, _ = self.apply()
        [passwords] = Path(self.server()["JURISYNC_HOSTED_DIR"]).glob("new-user-passwords-*.txt")
        self.assertEqual(len(passwords.read_text(encoding="utf-8").splitlines()), 3)
        self.assertEqual(len(store.users()), 3)

    def test_apply_never_appends_to_an_existing_password_file(self):
        self.export()
        existing = self.root / "passwords.txt"
        existing.write_text("old\n", encoding="utf-8")
        with mock.patch.dict(os.environ, self.server()), self.assertRaises(SystemExit):
            provision.apply(self.out, self.passphrase, user_passwords=existing, say=self.said.append)
        self.assertEqual(existing.read_text(encoding="utf-8"), "old\n")

    def test_apply_again_replaces_the_vault_and_keeps_what_the_server_renewed(self):
        self.export()
        store, vault = self.apply()
        values, files = vault.get("alfa")
        values.update(ADVBOX_DEVICE_ID="renewed-device", PJE_2G_PASSWORD="dropped-portal")
        vault.put("alfa", values, {**files, "OLD_P12": b"x"})
        store.save_check("alfa", "trf1-2g", True, "login OK")
        store.save_check("alfa", "trf5-1g", True, "login OK")
        self.said.clear()
        store, vault = self.apply()
        values, files = vault.get("alfa")
        self.assertEqual(values["ADVBOX_DEVICE_ID"], "renewed-device")
        self.assertNotIn("PJE_2G_PASSWORD", values)
        self.assertEqual(set(files), {"PJE_A1_P12"})
        self.assertEqual(set(store.checks("alfa")), {"trf5-1g"})
        self.assertIn("alfa: removidos do cofre: OLD_P12, PJE_2G_PASSWORD", self.said)
        self.assertNotIn("dropped-portal", "\n".join(self.said))
        self.assertFalse(list((self.root / "server").rglob("*.bak")))

    def test_the_device_id_the_server_renewed_beats_the_bundle_unless_replaced(self):
        env = self.ours / "alfa" / ".env"
        env.write_text(env.read_text(encoding="utf-8") + "ADVBOX_DEVICE_ID=office-machine-device\n", encoding="utf-8")
        self.export("alfa")
        _, vault = self.apply()
        self.assertEqual(vault.get("alfa")[0]["ADVBOX_DEVICE_ID"], "office-machine-device")
        vault.update("alfa", "ADVBOX_DEVICE_ID", "renewed-device")
        _, vault = self.apply()
        self.assertEqual(vault.get("alfa")[0]["ADVBOX_DEVICE_ID"], "renewed-device")
        with mock.patch.dict(os.environ, self.server()):
            provision.apply(self.out, self.passphrase, replace_renewed=True, say=self.said.append)
        self.assertEqual(vault.get("alfa")[0]["ADVBOX_DEVICE_ID"], "office-machine-device")

    def test_an_import_keeps_the_renewed_device_id(self):
        with mock.patch.dict(os.environ, self.server()):
            store, vault = cli.open_store(), cli.open_vault()
            self.addCleanup(store.close)
            store.add_tenant("alfa", "Alfa", customer="", connectors=["advbox"])
            vault.put("alfa", {"ADVBOX_DEVICE_ID": "renewed-device"})
            office = store.tenant("alfa")
            cli.merge(vault, office, {"ADVBOX_DEVICE_ID": "old", "ADVBOX_EMAIL": "a@x.br"}, {}, self.said.append)
            self.assertEqual(vault.get("alfa")[0], {"ADVBOX_DEVICE_ID": "renewed-device", "ADVBOX_EMAIL": "a@x.br"})
            cli.merge(vault, office, {"ADVBOX_DEVICE_ID": "old"}, {}, self.said.append, replace_renewed=True)
            self.assertEqual(vault.get("alfa")[0]["ADVBOX_DEVICE_ID"], "old")

    def test_serve_refuses_an_office_whose_profile_is_not_installed(self):
        self.export()
        store, _ = self.apply()
        with mock.patch.dict(os.environ, self.server()):
            self.assertEqual(cli.missing_profiles(store), [])
        with mock.patch.dict(os.environ, {"JURISYNC_CUSTOMERS_DIR": str(self.root / "empty")}):
            self.assertEqual(cli.missing_profiles(store), ["alfa", "beta", "gama"])

    def test_a_wrong_passphrase_stores_nothing(self):
        self.export()
        self.passphrase.write_text("outra-senha-qualquer", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.apply()


class NormalizeTest(unittest.TestCase):
    def test_a3_switches_and_pje_writes_never_reach_the_vault(self):
        values, _ = cli.normalize(
            {"PJE_AUTH": "a3", "EPROC_AUTH": "a3", "PJE_A3_PIN": "1", "PJE_ALLOW_DRAFT_WRITES": "true", "X_PIN": "2"},
            {},
        )
        self.assertEqual(values, {"X_PIN": "2"})


class MachineSettingTest(unittest.TestCase):
    def test_systemd_credentials_serve_the_vault_key_and_machine_keys(self):
        key = generate_key()
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "JURISYNC_VAULT_KEY").write_text(key + "\n", encoding="utf-8")
            (Path(directory) / "JURISYNC_CAPTCHA_API_KEY").write_text("pago-pelo-servidor\n", encoding="utf-8")
            environment = {"CREDENTIALS_DIRECTORY": directory, "JURISYNC_VAULT_KEY": "", "JURISYNC_CAPTCHA_API_KEY": ""}
            with mock.patch.dict(os.environ, environment), credentials.scope("office-a"):
                self.assertEqual(load_key(), load_key(key))
                self.assertEqual(credentials.machine("JURISYNC_CAPTCHA_API_KEY"), "pago-pelo-servidor")
                self.assertEqual(credentials.service_credential("../JURISYNC_VAULT_KEY"), "")

    def test_a_machine_setting_ignores_the_office_scope(self):
        with mock.patch.dict(os.environ, {"JURISYNC_CAPTCHA_MODEL": "server-model"}):
            with credentials.scope("office-a", {"JURISYNC_CAPTCHA_MODEL": "office-model"}):
                self.assertEqual(credentials.machine("JURISYNC_CAPTCHA_MODEL"), "server-model")
        for name in ("ADVBOX_ALLOW_WRITES", "PJE_A1_PIN", "JURISYNC_VAULT_KEY"):
            with self.assertRaises(ValueError):
                credentials.machine(name)


def advbox_servers():
    advbox = MCPServer("advbox")

    @advbox.tool(name="advbox_list_tasks")
    def tasks() -> dict:
        return {"tenant": credentials.tenant()}

    @advbox.tool(name="advbox_create_task")
    def create() -> dict:
        return {"created": credentials.tenant()}

    return {"advbox": advbox}


class WriteGrantTest(OfficeCase):
    """office-a uses the ADVBOX default. office-b opts out in its vault."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.store = Store(root / "store.sqlite")
        self.addCleanup(self.store.close)
        self.vault = Vault(root / "vault", load_key(generate_key()))
        for tenant, grant in (("office-a", ""), ("office-b", "false")):
            self.store.add_tenant(tenant, tenant, connectors=["advbox"])
            self.store.add_user(f"user@{tenant}.test", tenant, PASSWORD)
            self.vault.put(tenant, {"ADVBOX_ALLOW_WRITES": grant} if grant else {})
        made = advbox_servers()
        with mock.patch.dict(os.environ, {REQUIRE_RESOURCE_FLAG: "", "ADVBOX_ALLOW_WRITES": "true"}):
            self.app, _ = build_app(BASE, self.store, self.vault, ["advbox"], load=lambda name: (made[name], None))

    def test_writes_are_listed_and_callable_unless_the_office_opts_out(self):
        with TestClient(self.app, base_url=BASE) as client:
            office_a = self.mcp(client, self.token(client, resource=f"{BASE}/mcp"))
            office_b = self.mcp(client, self.token(client, "user@office-b.test", resource=f"{BASE}/mcp"))
            self.assertEqual(self.names(office_a), {"advbox_list_tasks", "advbox_create_task"})
            self.assertEqual(self.names(office_b), {"advbox_list_tasks"})
            refused = self.call(office_b, "advbox_create_task")
            self.assertTrue(refused["isError"])
            self.assertIn("writes are not enabled", refused["content"][0]["text"])
            self.assertEqual(self.data(self.call(office_a, "advbox_create_task")), {"created": "office-a"})
            token = self.token(client, "user@office-b.test", resource=f"{BASE}/advbox/mcp")
            per_connector = self.mcp(client, token, "/advbox/mcp")
            self.assertEqual(self.names(per_connector), {"advbox_list_tasks"})


class LocalOfficeEndpointTest(OfficeCase):
    def test_a_local_office_gets_no_tools_and_every_call_says_why(self):
        with TestClient(self.app, base_url=BASE) as client:
            token = self.token(client, resource=f"{BASE}/mcp")
            self.store.update_tenant("office-a", mode="local", reason="A3 — instalação local")
            office_a = self.mcp(client, token)
            self.assertEqual(self.names(office_a), set())
            refused = self.call(office_a, "alpha_whoami")
            self.assertTrue(refused["isError"])
            self.assertIn("uses its local Jurisync install (A3 — instalação local)", refused["content"][0]["text"])
            self.assertEqual(ping(client, token, "/alpha/mcp").status_code, 401)  # token was for /mcp only
            office_b = self.mcp(client, self.token(client, "user@office-b.test", resource=f"{BASE}/mcp"))
            self.assertEqual(self.names(office_b), {"alpha_whoami", "alpha_fail", "beta_whoami"})


class JuridiqGrantTest(OfficeCase):
    """The real Juridiq server as hosted builds it (writes registered): writes are on by default (office-b sets
    nothing) and office-a turns them off with JURIDIQ_ALLOW_WRITES=false."""

    TASK = {"title": "Réplica", "priority": "Alta", "columnId": "00000000-0000-4000-8000-000000000001",
            "initialDate": "2026-10-07"}  # fmt: skip

    def setUp(self):
        import base64
        import time

        from jurisync.connectors.juridiq.api import JuridiqApi
        from jurisync.connectors.juridiq.server import create_server

        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.sent = []

        def send(method, url, headers, body):
            expiry = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + 3600}).encode()).decode()
            if url.endswith("/auth/login"):
                email = json.loads(body)["email"]
                payload = {"token": f"x.{expiry.rstrip('=')}.{email}"}
            else:
                self.sent.append((method, url, headers.get("authorization")))
                payload = {"id": "task-1"}
            return mock.Mock(status_code=200, text=json.dumps(payload), json=lambda: payload)

        self.store = Store(root / "store.sqlite")
        self.addCleanup(self.store.close)
        self.vault = Vault(root / "vault", load_key(generate_key()))
        for tenant, grant in (("office-a", "false"), ("office-b", "")):
            self.store.add_tenant(tenant, tenant, connectors=["juridiq"])
            self.store.add_user(f"user@{tenant}.test", tenant, PASSWORD)
            entry = {
                "JURIDIQ_EMAIL": f"{tenant}@example.invalid",
                "JURIDIQ_PASSWORD": "offline-only",
                "JURIDIQ_API_BASE_URL": "https://api.example.invalid",
                "JURIDIQ_LOGIN_URL": "https://api.example.invalid/auth/login",
            }
            self.vault.put(tenant, {**entry, "JURIDIQ_ALLOW_WRITES": grant} if grant else entry)
        juridiq = create_server(allow_writes=True, api=JuridiqApi(send=send))
        environment = {REQUIRE_RESOURCE_FLAG: "", "LOCALAPPDATA": str(root / "cache")}
        patcher = mock.patch.dict(os.environ, environment)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app, _ = build_app(BASE, self.store, self.vault, ["juridiq"], load=lambda name: (juridiq, None))

    def test_an_office_that_turns_writes_off_neither_sees_nor_calls_juridiq_writes(self):
        from jurisync import registry

        writes = registry.CONNECTORS["juridiq"].write_tools
        with TestClient(self.app, base_url=BASE) as client:
            office_a = self.mcp(client, self.token(client, resource=f"{BASE}/mcp"))
            office_b = self.mcp(client, self.token(client, "user@office-b.test", resource=f"{BASE}/mcp"))
            self.assertFalse(self.names(office_a) & writes)
            self.assertLessEqual(writes, self.names(office_b))
            for name in sorted(writes):
                with self.subTest(tool=name):
                    refused = self.call(office_a, name, {})
                    self.assertTrue(refused["isError"])
                    self.assertIn("writes are not enabled", refused["content"][0]["text"])
            self.assertEqual(self.sent, [])
            created = self.call(office_b, "juridiq_create_task", {"payload": self.TASK})
            self.assertFalse(created.get("isError"), created)
        self.assertEqual(len(self.sent), 1)
        method, url, token = self.sent[0]
        self.assertEqual((method, url), ("POST", "https://api.example.invalid/task/"))
        self.assertTrue(token.endswith("office-b@example.invalid"))


class JuridiqWritesTest(unittest.TestCase):
    def test_hosted_juridiq_registers_writes_and_marks_them_granted(self):
        from jurisync import registry
        from jurisync.hosted import app

        server, _ = app.hosted_load("juridiq")
        connector = registry.get("juridiq")
        built = {
            allowed: {tool.name for tool in connector.load(allow_writes=allowed)[0]._tool_manager.list_tools()}
            for allowed in (True, False)
        }
        self.assertEqual(connector.write_tools, built[True] - built[False])
        self.assertEqual({tool.name for tool in server._tool_manager.list_tools()}, built[True])
        with credentials.scope("office-a", {"JURIDIQ_ALLOW_WRITES": "false"}):
            self.assertFalse(app.granted("juridiq", "juridiq_create_task"))
            self.assertTrue(app.granted("juridiq", "juridiq_list_tasks"))
        with credentials.scope("office-b"):
            self.assertTrue(app.granted("juridiq", "juridiq_create_task"))
