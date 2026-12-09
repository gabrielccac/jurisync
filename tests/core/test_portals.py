import os
import unittest
from unittest import mock

from jurisync import portals


class PortalRegistryTest(unittest.TestCase):
    def test_urls_derive_from_host_and_root(self):
        trf5 = portals.pje("trf5-1g")
        self.assertEqual(trf5.login_url, "https://pje1g.trf5.jus.br/pje/login.seam")
        self.assertEqual(trf5.search_url, "https://pje1g.trf5.jus.br/pje/Processo/ConsultaProcesso/listView.seam")
        tjap = portals.pje("tjap-1g")
        self.assertEqual(tjap.login_url, "https://pje.tjap.jus.br/1g/login.seam")
        self.assertEqual(tjap.search_url, "https://pje.tjap.jus.br/1g/Processo/ConsultaProcesso/listView.seam")
        tjap_2g = portals.pje("tjap-2g")
        self.assertEqual(tjap_2g.login_url, "https://pje.tjap.jus.br/2g/login.seam")
        self.assertEqual(tjap_2g.search_url, "https://pje.tjap.jus.br/2g/Processo/ConsultaProcesso/listView.seam")
        self.assertEqual(
            (tjap_2g.tribunal, tjap_2g.instance, tjap_2g.justice, tjap_2g.region), ("TJAP", "2g", "8", "03")
        )
        self.assertEqual(tjap_2g.env_prefix, "TJAP_2G")
        self.assertEqual(tjap_2g.auth, "password_totp")
        self.assertEqual(portals.eproc("jfsc").login_url, "https://eproc.jfsc.jus.br/eprocV2/")

    def test_lookup_is_strict_about_system_and_wiring(self):
        self.assertIs(portals.pje(portals.pje("trf1-1g")), portals.pje("trf1-1g"))
        for system, key in (
            ("pje", "trf4-1g-sc"),
            ("eproc", "trf1-1g"),
            ("pje", "1g"),
            ("pje", None),
        ):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "portal must be one of"):
                portals.get(key, system)
        self.assertEqual(
            portals.keys("pje"),
            (
                "trf1-1g",
                "trf1-2g",
                "trf5-1g",
                "trf5-2g",
                "trf3-1g",
                "trf3-2g",
                "trf6-pje-1g",
                "trf6-pje-2g",
                "trf5-tru",
                "trf5-legacy",
                "tjap-1g",
                "tjap-2g",
                "tjpe-1g",
                "tjpe-2g",
                "tjce-1g",
                "tjce-2g",
                "trt7-1g",
                "trt7-2g",
                "trt4-1g",
                "trt4-2g",
                "trt9-1g",
                "trt9-2g",
                "trt2-1g",
                "trt2-2g",
                "trt18-1g",
                "trt18-2g",
                "trt12-1g",
                "trt12-2g",
                "trt15-1g",
                "trt15-2g",
                "trt1-1g",
                "trt1-2g",
                "trt5-1g",
                "trt5-2g",
                "trt20-1g",
                "trt20-2g",
                "trt6-1g",
                "trt6-2g",
                "trt10-1g",
                "trt10-2g",
                "trt17-1g",
                "trt17-2g",
                "trt19-1g",
                "trt19-2g",
                "trt23-1g",
                "trt23-2g",
                "trt24-1g",
                "trt24-2g",
                "trt3-1g",
                "trt3-2g",
                "trt11-1g",
                "trt11-2g",
                "trt14-1g",
                "trt14-2g",
                "trt21-1g",
                "trt21-2g",
                "trt8-1g",
                "trt8-2g",
                "tst",
                "tjrj-1g",
                "tjrj-2g",
                "tjmt-1g",
                "tjmt-2g",
                "tjdft-1g",
                "tjdft-2g",
                "tjpa-1g",
                "tjmg-pje-1g",
                "tjmg-pje-tr",
                "tjma-1g",
                "tjes-1g",
                "tjes-2g",
                "tjba-1g",
                "tjba-2g",
                "tjpb-1g",
                "tjpi-1g",
                "tjpi-2g",
                "tjrn-1g",
                "tjrn-2g",
                "tjro-1g",
                "tjro-2g",
            ),
        )
        self.assertEqual(
            portals.keys("eproc"),
            (
                "tjmg-1g",
                "tjmg-2g",
                "tjba-eproc-1g",
                "tjms-eproc-1g",
                "tjal-eproc-1g",
                "tjrj-eproc-1g",
                "tjrj-eproc-2g",
                "tjpr-1g",
                "tjpr-2g",
                "trf4-1g-sc",
                "trf4-1g-rs",
                "trf6-1g",
                "trf6-2g",
                "trf4-1g-pr",
                "trf4-2g",
                "trf2-1g-rj",
                "trf2-1g-es",
                "trf2-2g",
                "tjrs-1g",
                "tjrs-2g",
                "tjsc-1g",
                "tjsc-2g",
                "tjac-1g",
                "tjac-2g",
                "tjse-1g",
                "tjse-2g",
                "tjto-1g",
                "tjto-2g",
                "tjsp-1g",
                "tjsp-2g",
                "tnu",
            ),
        )

    def test_old_names_are_aliases_and_ids_carry_the_system(self):
        self.assertIs(portals.eproc("jfsc"), portals.eproc("trf4-1g-sc"))
        self.assertEqual(portals.eproc("jfrs").key, "trf4-1g-rs")
        self.assertEqual((portals.pje("trf1-1g").id, portals.eproc("jfsc").id), ("pje-trf1-1g", "eproc-trf4-1g-sc"))

    def test_env_reads_prefix_then_legacy_prefix(self):
        jfrs = portals.eproc("jfrs")
        with mock.patch.dict(os.environ, {"JRFS_USUARIO": "legacy"}, clear=True):
            self.assertEqual(jfrs.env("USUARIO"), "legacy")
        with mock.patch.dict(os.environ, {"JFRS_USUARIO": "legacy", "TRF4_1G_RS_USUARIO": "current"}, clear=True):
            self.assertEqual(jfrs.env("USUARIO"), "current")
        self.assertEqual(jfrs.env_name("USUARIO"), "TRF4_1G_RS_USUARIO")

    def test_env_accepts_canonical_names_and_the_earlier_portuguese_ones(self):
        tjrs = portals.eproc("tjrs-1g")
        with mock.patch.dict(os.environ, {"TJRS_1G_USERNAME": "new"}, clear=True):
            self.assertEqual(tjrs.env("USERNAME"), "new")
        with mock.patch.dict(os.environ, {"TJRS_1G_USUARIO": "old", "TJRS_1G_EXPORT_DATA": "qr"}, clear=True):
            self.assertEqual((tjrs.env("USERNAME"), tjrs.env("2FA_DATA")), ("old", "qr"))
        with mock.patch.dict(os.environ, {"TJRS_1G_USUARIO": "old", "TJRS_1G_USERNAME": "new"}, clear=True):
            self.assertEqual(tjrs.env("USERNAME"), "new")
        self.assertEqual(tjrs.env_name("2FA_DATA"), "TJRS_1G_2FA_DATA")

    def test_tjrn_and_tjro_pje_use_the_certificate_and_their_own_hosts(self):
        expected = {
            "tjrn-1g": ("pje1g.tjrn.jus.br", "20", "TJRN_1G"),
            "tjrn-2g": ("pje2g.tjrn.jus.br", "20", "TJRN_2G"),
            "tjro-1g": ("pjepg.tjro.jus.br", "22", "TJRO_1G"),
            "tjro-2g": ("pjesg.tjro.jus.br", "22", "TJRO_2G"),
        }
        for key, (host, region, prefix) in expected.items():
            portal = portals.pje(key)
            self.assertEqual((portal.host, portal.region, portal.env_prefix), (host, region, prefix))
            self.assertEqual(portal.auth, "certificate_totp")
            self.assertEqual(portal.login_url, f"https://{host}/pje/login.seam")
            self.assertEqual(portals.for_host(host).key, key)
        self.assertEqual([p.key for p in portals.for_process("0801148-12.2026.8.20.5135")], ["tjrn-1g", "tjrn-2g"])
        self.assertEqual([p.key for p in portals.for_process("7001234-56.2026.8.22.0001")], ["tjro-1g", "tjro-2g"])

    def test_portals_beside_another_system_come_only_from_their_host_or_the_setup(self):
        for host, key in (
            ("pje1g.trf6.jus.br", "trf6-pje-1g"),
            ("pje2g.trf6.jus.br", "trf6-pje-2g"),
            ("pje2i.tjdft.jus.br", "tjdft-2g"),
            ("eproc1g.tjba.jus.br", "tjba-eproc-1g"),
        ):
            with self.subTest(portal=key):
                self.assertEqual(portals.for_host(host).key, key)
                self.assertFalse(portals.get(key).guess_by_number)
        self.assertEqual([p.key for p in portals.for_process("6001234-56.2026.4.06.3800")], ["trf6-1g", "trf6-2g"])
        self.assertEqual([p.key for p in portals.for_process("0701234-56.2026.8.07.0001")], ["tjdft-1g"])
        self.assertEqual([p.key for p in portals.for_process("5001234-56.2026.8.21.0001")], ["tjrs-1g", "tjrs-2g"])
        self.assertEqual([p.key for p in portals.for_process("0001234-56.2026.5.23.0001")], ["trt23-1g", "trt23-2g"])

    def test_host_and_process_routing(self):
        for key, region, instance in (
            ("trt4-1g", "04", "1g"),
            ("trt9-1g", "09", "1g"),
            ("trt2-1g", "02", "1g"),
            ("trt2-2g", "02", "2g"),
        ):
            with self.subTest(portal=key):
                config = portals.pje(key)
                self.assertTrue(config.kz)
                self.assertEqual((config.justice, config.region, config.instance), ("5", region, instance))
                self.assertIs(portals.for_host(config.host, config.root + "login.seam"), config)
        self.assertEqual(portals.for_host("eproc1g.tjms.jus.br").key, "tjms-eproc-1g")
        # TJAL: Eproc beside the e-SAJ; a number alone points to the e-SAJ, only the Eproc hosts to the Eproc.
        self.assertEqual(portals.for_host("eproc1g.tjal.jus.br").key, "tjal-eproc-1g")
        self.assertEqual(portals.for_host("eproc2g.tjal.jus.br").key, "tjal-eproc-2g")
        self.assertFalse(portals.PORTALS["tjal-eproc-2g"].wired)
        self.assertEqual([p.key for p in portals.for_process("0701234-56.2026.8.02.0001")], ["tjal-esaj"])
        self.assertEqual(portals.for_host("eproc2g.tjmg.jus.br").key, "tjmg-2g")
        self.assertEqual([p.key for p in portals.for_process("0001234-56.2026.8.12.0001")], ["tjms-esaj"])
        self.assertEqual(portals.for_host("eproc1g.tjrs.jus.br").key, "tjrs-1g")
        self.assertEqual(portals.for_host("pje.tjap.jus.br").key, "tjap-1g")
        # TJAP serves both instances on one host: the application path tells them apart.
        self.assertEqual(portals.for_host("pje.tjap.jus.br", "/2g/Processo/x.seam").key, "tjap-2g")
        self.assertEqual(portals.for_host("pje.tjap.jus.br", "/1g/Painel/x.seam").key, "tjap-1g")
        self.assertIsNone(portals.for_host("evil.example"))
        self.assertEqual([p.key for p in portals.for_process("5012366-88.2025.4.04.7104")], ["trf4-1g-rs"])
        self.assertEqual([p.key for p in portals.for_process("5012366-88.2025.4.04.7204")], ["trf4-1g-sc"])
        self.assertEqual([p.key for p in portals.for_process("5012366-88.2025.4.04.0000")], ["trf4-2g"])
        self.assertEqual([p.key for p in portals.for_process("5012366-88.2025.4.04.7104\n")], ["trf4-1g-rs"])
        self.assertEqual(portals.for_process("5012366-88.2025.4.04.7104\n\n"), [])
        self.assertEqual(portals.for_host("eproc.trf2.jus.br").key, "trf2-2g")
        self.assertEqual(portals.for_host("eproc.jfrj.jus.br").key, "trf2-1g-rj")
        self.assertEqual(portals.for_host("eproc.jfes.jus.br").key, "trf2-1g-es")
        self.assertEqual(
            [p.key for p in portals.for_process("5001234-56.2026.4.02.5101")], ["trf2-1g-rj", "trf2-1g-es", "trf2-2g"]
        )
        self.assertEqual([p.key for p in portals.for_process("0001271-74.2026.4.05.8304")], ["trf5-1g", "trf5-2g"])
        self.assertEqual(portals.for_host("pje2g.trf5.jus.br").key, "trf5-2g")
        # TJPE serves both instances on one host: the application path tells them apart.
        self.assertEqual(portals.for_host("pje.cloud.tjpe.jus.br", "/2g/Processo/x.seam").key, "tjpe-2g")
        self.assertEqual(portals.for_host("pje.cloud.tjpe.jus.br", "/1g/Painel/x.seam").key, "tjpe-1g")
        self.assertEqual(portals.for_host("pje.cloud.tjpe.jus.br").key, "tjpe-1g")
        self.assertEqual([p.key for p in portals.for_process("5001234-56.2026.4.03.6100")], ["trf3-1g", "trf3-2g"])
        # The TRU keeps the JEF number: only its own host points to it, never the number alone.
        self.assertEqual(portals.for_host("pjett.trf5.jus.br").key, "trf5-tru")
        self.assertEqual(portals.for_host("pje.trf5.jus.br").key, "trf5-legacy")
        self.assertEqual(portals.for_host("pje1g.trf5.jus.br").key, "trf5-1g")
        self.assertEqual(portals.for_host("pje2g.trf3.jus.br").key, "trf3-2g")
        self.assertEqual([p.key for p in portals.for_process("1024853-70.2023.4.01.3400")], ["trf1-1g", "trf1-2g"])
        # An appeal keeps its number, so a TJAP number alone never points to the 2G (only a link path does).
        self.assertEqual([p.key for p in portals.for_process("0001234-00.2026.8.03.0001")], ["tjap-1g"])
        self.assertEqual([p.key for p in portals.for_process("0001271-74.2026.8.17.0001")], ["tjpe-1g", "tjpe-2g"])
        self.assertEqual([p.key for p in portals.for_process("0001271-74.2026.8.06.0001")], ["tjce-1g", "tjce-2g"])
        self.assertEqual(portals.for_host("pje.tjce.jus.br", "/pje2grau/x.seam").key, "tjce-2g")
        self.assertEqual(portals.for_host("pje.tjce.jus.br", "/pje1grau/x.seam").key, "tjce-1g")


if __name__ == "__main__":
    unittest.main()
