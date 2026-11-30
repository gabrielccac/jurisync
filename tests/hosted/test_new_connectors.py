"""Offline checks that the logins added after the first rollout (JPe by A1, A3, tjnet) are served right per office."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jurisync.hosted import access, cli, provision
from jurisync.hosted.app import offered_portals

JPE = "tjmg-jpe-2g"
A1 = ({"PJE_A1_PIN": "pin-ficticio"}, {"PJE_A1_P12": b"a1-ficticio"})


class OfficeFolders(unittest.TestCase):
    """A customers folder of its own; ``office`` writes one profile there and returns the office's store row."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        environment = mock.patch.dict(os.environ, {"JURISYNC_CUSTOMERS_DIR": str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)

    def office(self, name, profile):
        (self.root / name).mkdir()
        (self.root / name / "portals.toml").write_text(profile, encoding="utf-8")
        return {"id": name, "customer": name}

    def offered(self, connector, office, values=None, files=None):
        with access.tenant_scope(office, values or {}, files or {}):
            return offered_portals(connector)


class JpeCertificateTest(OfficeFolders):
    BY_A1 = f'[{JPE}]\nmethod = "certificate_challenge"\nsecrets = ["PJE_A1_P12", "PJE_A1_PIN"]\n'
    BY_PASSWORD = f'[{JPE}]\nmethod = "password_totp"\nsecrets = []\n'

    def test_a_profile_that_declares_the_a1_is_offered_with_the_certificate_alone(self):
        office = self.office("alfa", self.BY_A1)
        self.assertEqual(self.offered("jpe", office, *A1), (JPE,))
        self.assertEqual(self.offered("jpe", office), ())
        self.assertEqual(self.offered("jpe", office, A1[0]), ())  # the PIN without the file
        # The login takes the A1 route here, so a password it would never send does not make the portal ready.
        own = {"TJMG_JPE_2G_LOGIN": "login-ficticio", "TJMG_JPE_2G_LOGIN_PASSWORD": "senha-ficticia"}
        self.assertEqual(self.offered("jpe", office, own), ())

    def test_the_route_switch_decides_and_the_password_routes_stay_offered(self):
        office = self.office("beta", self.BY_PASSWORD)
        switch = {"TJMG_JPE_2G_AUTH": "certificado"}
        self.assertEqual(self.offered("jpe", office, {**A1[0], **switch}, A1[1]), (JPE,))
        self.assertEqual(self.offered("jpe", office, switch), ())
        own = {"TJMG_JPE_2G_LOGIN": "login-ficticio", "TJMG_JPE_2G_LOGIN_PASSWORD": "senha-ficticia"}
        self.assertEqual(self.offered("jpe", office, own), (JPE,))
        pdpj = {"TJMG_JPE_2G_USERNAME": "12345678909", "TJMG_JPE_2G_PASSWORD": "senha-ficticia"}
        self.assertEqual(self.offered("jpe", office, pdpj), ())
        self.assertEqual(self.offered("jpe", office, {**pdpj, "TJMG_JPE_2G_2FA_DATA": "JBSWY3DPEHPK3PXP"}), (JPE,))
        # A configuration the login refuses before sending anything is "not offered", never an error of the listing.
        self.assertEqual(self.offered("jpe", office, {**pdpj, "TJMG_JPE_2G_USERNAME": "login-ficticio"}), ())
        self.assertEqual(self.offered("jpe", office, {**A1[0], "TJMG_JPE_2G_AUTH": "token"}, A1[1]), ())

    def test_the_route_switch_reaches_the_vault_and_the_a3_switch_does_not(self):
        local = {"TJMG_JPE_2G_AUTH": "certificado", "TJPE_1G_AUTH": "A3", "PJE_AUTH": "a3", "EPROC_AUTH": " a3 "}
        self.assertEqual(cli.normalize(local, {}, set())[0], {"TJMG_JPE_2G_AUTH": "certificado"})
        self.office("gama", self.BY_PASSWORD + '\n[env]\nsecrets = ["PJE_A1_P12", "PJE_A1_PIN"]\n')
        (self.root / "gama" / "a1.pfx").write_bytes(A1[1]["PJE_A1_P12"])
        env = {**local, **A1[0], "PJE_A1_P12": "a1.pfx"}
        plan = provision.plan_office("gama", env)
        values, files = provision.vault_content(plan, env)
        self.assertEqual(plan.portals, [JPE])
        self.assertEqual(values, {"TJMG_JPE_2G_AUTH": "certificado", **A1[0]})
        self.assertEqual(files, A1[1])
        self.assertEqual(self.offered("jpe", {"id": "gama", "customer": "gama"}, values, files), (JPE,))
