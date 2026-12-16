"""Eproc's unavailability page (``/indisp/``) during an update is the portal unavailable. No portal requests."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from jurisync import portals
from jurisync.connectors.eproc import auth, certificate
from jurisync.core.session_pool import LoginFailed

HOST = "eproc.trf2.jus.br"
INDISP = f"https://{HOST}/indisp/{HOST}/index.html"
INDISP_PAGE = "<html><title>Indisponibilidade</title>SISTEMA EM ATUALIZAÇÃO</html>"


def reply(url, status=200, location=None, text=""):
    return SimpleNamespace(status_code=status, url=url, headers={"Location": location} if location else {}, text=text)


class MaintenanceTest(unittest.TestCase):
    def test_only_the_unavailability_path_counts(self):
        self.assertTrue(auth.under_maintenance(INDISP))
        self.assertFalse(auth.under_maintenance(f"https://{HOST}/eproc/externo_controlador.php?acao=principal"))
        self.assertFalse(auth.under_maintenance(f"https://{HOST}/eproc/indisp/"))
        self.assertFalse(auth.under_maintenance(""))

    def test_certificate_login_page_redirected_to_maintenance_is_portal_unavailable(self):
        config = portals.eproc("trf2-2g")
        session = Mock()
        session.get.side_effect = [reply(config.login_url, 302, location=INDISP)]
        with self.assertRaises(LoginFailed) as raised:
            certificate._login_page(session, config)
        self.assertEqual(raised.exception.reason, "portal_unavailable")
        self.assertIn("maintenance", str(raised.exception))
        session.get.assert_called_once()  # the maintenance page itself is never requested

    def test_browser_on_the_maintenance_page_is_portal_unavailable(self):
        driver = Mock(page_source=INDISP_PAGE)
        driver.get_current_url.return_value = INDISP
        with patch.object(auth, "has", return_value=False), self.assertRaises(LoginFailed) as raised:
            auth.wait_for_step(driver, timeout=2)
        self.assertEqual(raised.exception.reason, "portal_unavailable")

    def test_browser_login_without_fields_on_the_maintenance_page_is_portal_unavailable(self):
        driver = Mock(page_source=INDISP_PAGE)
        driver.get_current_url.return_value = INDISP
        with (
            patch("seleniumbase.Driver", return_value=driver),
            patch.object(auth, "_first_element", return_value=None),
            self.assertRaises(LoginFailed) as raised,
        ):
            auth._browser_login("00000000000", "ficticia", "trf2-1g-rj", False)
        self.assertEqual(raised.exception.reason, "portal_unavailable")
        driver.quit.assert_called()


if __name__ == "__main__":
    unittest.main()
