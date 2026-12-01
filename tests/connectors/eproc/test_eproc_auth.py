import base64
import unittest
from unittest.mock import Mock, patch

from jurisync.connectors.eproc import auth, client
from jurisync.connectors.eproc.auth import portal_totp_account, session_from_cookies
from jurisync.core.session_pool import LoginFailed


def field(number, payload):
    return bytes([number << 3 | 2, len(payload)]) + payload


class EprocAuthTests(unittest.TestCase):
    def test_otpauth_uri_preserves_digest_identity_and_period(self):
        uri = "otpauth://totp/JFSC:configured?secret=JBSWY3DPEHPK3PXP&issuer=JFSC&algorithm=SHA256&digits=8&period=45"
        with patch.dict(
            "os.environ",
            {
                "JFSC_EXPORT_DATA": uri,
                "JFSC_OTP_PROFILE_MATCH": "configured",
            },
            clear=True,
        ):
            selected = portal_totp_account("jfsc")
        self.assertEqual(selected["name"], "configured")
        self.assertEqual(selected["issuer"], "JFSC")
        self.assertEqual(selected["algorithm"], "sha256")
        self.assertEqual((selected["digits"], selected["period"]), (8, 45))

    def test_selects_configured_account_from_migration_payload(self):
        first = field(1, b"first-secret") + field(2, b"first") + field(3, b"issuer") + bytes([32, 1, 40, 1, 48, 2])
        second = field(1, b"second-secret") + field(2, b"second") + field(3, b"issuer") + bytes([32, 1, 40, 1, 48, 2])
        encoded = base64.urlsafe_b64encode(field(1, first) + field(1, second)).decode().rstrip("=")
        with patch.dict(
            "os.environ",
            {
                "JRFS_EXPORT_DATA": encoded,
                "JRFS_OTP_PROFILE_INDEX": "1",
            },
            clear=True,
        ):
            selected = portal_totp_account("jfrs")
        self.assertEqual(selected["name"], "second")
        self.assertEqual(selected["secret"], base64.b32encode(b"second-secret").decode())

    def test_portal_credentials_are_isolated(self):
        environment = {
            "TRF4_1G_SC_USERNAME": "sc-user",
            "TRF4_1G_SC_PASSWORD": "sc-pass",
            "TRF4_1G_RS_USERNAME": "rs-user",
            "TRF4_1G_RS_PASSWORD": "rs-pass",
        }
        with patch.dict("os.environ", environment, clear=True):
            self.assertEqual(client._credentials("jfsc"), ("sc-user", "sc-pass"))
            self.assertEqual(client._credentials("jfrs"), ("rs-user", "rs-pass"))

        # Legacy prefixes (JFSC_*, JFRS_*, JRFS_*) still resolve when the canonical names are absent.
        with patch.dict(
            "os.environ",
            {
                "JFSC_USUARIO": "jfsc-user",
                "JFSC_SENHA": "jfsc-pass",
                "JRFS_USUARIO": "jrfs-user",
                "JRFS_SENHA": "jrfs-pass",
            },
            clear=True,
        ):
            self.assertEqual(client._credentials("jfsc"), ("jfsc-user", "jfsc-pass"))
            self.assertEqual(client._credentials("jfrs"), ("jrfs-user", "jrfs-pass"))

        with (
            patch.dict(
                "os.environ",
                {
                    "TRF4_1G_SC_USERNAME": "sc-user",
                    "TRF4_1G_SC_PASSWORD": "sc-pass",
                },
                clear=True,
            ),
            self.assertRaisesRegex(RuntimeError, "TRF4_1G_RS_USERNAME"),
        ):
            client._credentials("jfrs")

    def test_transfers_complete_cookie_attributes(self):
        session = session_from_cookies(
            [
                {"name": "PHPSESSID", "value": "opaque", "domain": "eproc.jfsc.jus.br", "path": "/", "secure": True},
                {"name": "aux", "value": "value", "domain": "eproc.jfsc.jus.br", "path": "/eprocV2", "expires": 123},
            ]
        )
        try:
            cookies = {cookie.name: cookie for cookie in session.cookies.jar}
            self.assertEqual(cookies["PHPSESSID"].value, "opaque")
            self.assertTrue(cookies["PHPSESSID"].secure)
            self.assertEqual(
                (cookies["aux"].domain, cookies["aux"].path, cookies["aux"].expires),
                ("eproc.jfsc.jus.br", "/eprocV2", 123),
            )
        finally:
            session.close()


class FillFieldTests(unittest.TestCase):
    def test_legacy_field_does_not_wait_for_absent_sso_field(self):
        from jurisync.connectors.eproc import auth

        for kind, timeout in (("username", 20), ("password", 20), ("otp", 10)):
            with self.subTest(kind=kind):
                selectors = auth.LOGIN_FIELDS[kind]
                driver = Mock()
                with patch.object(auth, "has", side_effect=[False, True]) as has:
                    field = auth._first_element(driver, selectors, timeout=timeout)
                self.assertIs(field, driver.wait_for_element.return_value)
                self.assertTrue(all(call.kwargs["timeout"] < 1 for call in has.call_args_list))
                driver.wait_for_element.assert_called_once_with(selectors[1], timeout=timeout)

    def test_delayed_field_is_checked_again_within_shared_timeout(self):
        from jurisync.connectors.eproc import auth

        driver = Mock()
        with (
            patch.object(auth.time, "monotonic", side_effect=[0, 0, 1]),
            patch.object(auth, "has", side_effect=[False, False, True]),
        ):
            field = auth._first_element(driver, ("#username", "#txtUsuario"), timeout=20)
        self.assertIs(field, driver.wait_for_element.return_value)
        driver.wait_for_element.assert_called_once_with("#username", timeout=20)

    def test_missing_fields_share_one_timeout(self):
        from jurisync.connectors.eproc import auth

        driver = Mock()
        with (
            patch.object(auth.time, "monotonic", side_effect=[0, 0, 20]),
            patch.object(auth, "has", return_value=False) as has,
        ):
            self.assertIsNone(auth._first_element(driver, ("#username", "#txtUsuario"), timeout=20))
        self.assertEqual(has.call_count, 2)
        driver.wait_for_element.assert_not_called()

    def test_field_is_found_again_when_the_page_re_renders(self):
        from selenium.common.exceptions import StaleElementReferenceException

        from jurisync.connectors.eproc import auth

        class Field:
            def __init__(self, stale):
                self.stale, self.typed = stale, []

            def clear(self):
                if self.stale:
                    raise StaleElementReferenceException("stale")

            def send_keys(self, value):
                self.typed.append(value)

        fields = [Field(True), Field(False)]
        driver = Mock()
        driver.wait_for_element.side_effect = [fields[0], fields[0], fields[1], fields[1]]
        with patch.object(auth.time, "sleep") as sleep:
            field = auth._fill_field(driver, ("#otp",), "123456")
        self.assertIs(field, fields[1])
        self.assertEqual(fields[1].typed, ["123456"])
        sleep.assert_called_once_with(0.5)


if __name__ == "__main__":
    unittest.main()


class CaptchaRoundsTests(unittest.TestCase):
    def test_a_captcha_that_never_clears_fails_after_the_last_round(self):
        driver = Mock()
        with (
            patch.object(auth, "submit_captcha") as submit,
            patch.object(auth, "wait_for_step", return_value="captcha") as wait,
        ):
            with self.assertRaises(LoginFailed) as raised:
                auth.pass_captcha(driver, "captcha")
        self.assertEqual(raised.exception.reason, "captcha")
        self.assertEqual(submit.call_count, auth.MAX_CAPTCHA_ROUNDS)
        self.assertEqual(wait.call_count, auth.MAX_CAPTCHA_ROUNDS)

    def test_a_captcha_cleared_by_a_click_goes_on_to_the_next_step(self):
        with (
            patch.object(auth, "submit_captcha") as submit,
            patch.object(auth, "wait_for_step", side_effect=["captcha", "otp"]),
        ):
            self.assertEqual(auth.pass_captcha(Mock(), "captcha"), "otp")
        self.assertEqual(submit.call_count, 2)

    def test_another_step_is_returned_untouched(self):
        with patch.object(auth, "submit_captcha") as submit:
            self.assertEqual(auth.pass_captcha(Mock(), "panel"), "panel")
        submit.assert_not_called()

    def test_login_stuck_on_the_captcha_fails_and_closes_the_browser(self):
        driver = Mock()
        with (
            patch.dict("os.environ", {"JURISYNC_BROWSER_MODE": "in-process"}),
            patch("seleniumbase.Driver", return_value=driver),
            patch.object(auth, "_first_element", return_value=Mock()),
            patch.object(auth, "_fill_field", return_value=Mock()),
            patch.object(auth, "has", return_value=True),
            patch.object(auth, "submit_captcha") as submit,
            patch.object(auth, "wait_for_step", return_value="captcha"),
            patch.object(auth.time, "sleep"),
        ):
            with self.assertRaises(LoginFailed) as raised:
                auth.login("usuario", "senha", {"type": "totp"}, portal="jfsc")
        self.assertEqual(raised.exception.reason, "captcha")
        self.assertEqual(submit.call_count, auth.MAX_CAPTCHA_ROUNDS)
        driver.quit.assert_called_once()

    def test_otp_followed_by_a_captcha_that_never_clears_fails(self):
        driver = Mock()
        with (
            patch.object(auth, "_fill_field", return_value=Mock()),
            patch.object(auth, "has", return_value=True),
            patch.object(auth, "submit_captcha") as submit,
            patch.object(auth, "wait_for_step", return_value="captcha"),
            patch.object(auth.time, "sleep"),
        ):
            with self.assertRaises(LoginFailed):
                auth._submit_otp(driver, "123456")
        self.assertEqual(submit.call_count, auth.MAX_CAPTCHA_ROUNDS)
