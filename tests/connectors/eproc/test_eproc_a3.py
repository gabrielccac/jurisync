"""Offline checks for the eproc A3 login (Keycloak X.509 host)."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from jurisync.connectors.eproc import a3
from jurisync.connectors.eproc.client import uses_a3
from jurisync.core.mtls import Response

PANEL = "https://eproc1g.tjrs.jus.br/eproc/controlador.php?acao=painel_adv_listar"


def page(url, text):
    return SimpleNamespace(url=url, text=text, status_code=200, headers={})


class SelectionChecks(unittest.TestCase):
    def test_a3_is_opt_in(self):
        with patch.dict(os.environ, {"EPROC_AUTH": "", "TJRS_1G_AUTH": "a3", "TJSC_1G_AUTH": ""}):
            self.assertTrue(uses_a3("tjrs-1g"))
            self.assertFalse(uses_a3("tjsc-1g"))
        with patch.dict(os.environ, {"EPROC_AUTH": "A3", "TJRS_1G_AUTH": "", "TJSC_1G_AUTH": ""}):
            self.assertTrue(uses_a3("tjsc-1g"))


class MessageChecks(unittest.TestCase):
    def test_eproc_msg_query_is_decoded(self):
        url = "https://eproc1g.tjsc.jus.br/eproc/externo_controlador.php?acao=principal&msg=N%E3o+foi+localizado"
        self.assertEqual(a3.eproc_message(url, ""), "Não foi localizado")

    def test_maintenance_notices_are_not_reported_as_the_error(self):
        text = '<div class="alert alert-warning">Manutenção programada</div><span id="input-error">Invalid user</span>'
        self.assertEqual(a3.eproc_message("https://sso.tjsc.jus.br/x", text), "Invalid user")


@patch("jurisync.core.totp.FRESH_CODE_SECONDS", 0)  # the first code is sent at once, never after a wait
class KeycloakFlowChecks(unittest.TestCase):
    def test_certificate_host_must_be_a_sibling_court_host(self):
        login_page = page("https://keycloak-eks.tjrs.jus.br/realms/eproc/protocol/openid-connect/auth?x=1", "")
        with self.assertRaisesRegex(RuntimeError, "Unexpected certificate host"):
            a3._keycloak_x509(Mock(), login_page, "evil.example.com", Mock())

    def test_x509_confirmation_then_otp_reach_the_panel(self):
        login_page = page(
            "https://keycloak-eks.tjrs.jus.br/realms/eproc/protocol/openid-connect/auth?x=1",
            '<button id="kc-login-certificate" onclick="document.location.host = \'keycloak-httpd-mtls.tjrs.jus.br\'">',
        )
        confirm = Response(
            "https://keycloak-httpd-mtls.tjrs.jus.br/realms/eproc/protocol/openid-connect/auth?x=1",
            200,
            [("Set-Cookie", "KC_RESTART=r; Path=/")],
            b'<form id="kc-x509-login-info" action="https://keycloak-eks.tjrs.jus.br/realms/eproc/login-actions/'
            b'authenticate?session_code=s"></form>',
            certificate_sent=True,
        )
        otp = page(
            "https://keycloak-eks.tjrs.jus.br/realms/eproc/login-actions/authenticate",
            '<form id="kc-otp-login-form" action="/realms/eproc/login-actions/authenticate?execution=e"></form>',
        )
        panel = page(PANEL, "painel")
        session = Mock()
        session.get.return_value = login_page
        session.post.side_effect = [otp, panel]
        session.cookies.jar = [SimpleNamespace(name="PHPSESSID", value="p", domain="eproc1g.tjrs.jus.br")]
        with (
            patch.object(a3.requests, "Session", return_value=session),
            patch.object(a3.mtls, "fetch", return_value=confirm) as fetch,
            patch.object(a3, "portal_totp_account", return_value={"type": "totp", "secret": "JBSWY3DPEHPK3PXP"}),
        ):
            result = a3.login("tjrs-1g", signer=Mock())
        self.assertEqual(result[2], PANEL)
        self.assertEqual(fetch.call_args.args[0].split("/")[2], "keycloak-httpd-mtls.tjrs.jus.br")
        confirm_post, otp_post = session.post.call_args_list
        self.assertIn("login-actions/authenticate?session_code=s", confirm_post.args[0])
        self.assertEqual(len(otp_post.kwargs["data"]["otp"]), 6)

    def test_the_profile_page_after_the_otp_is_answered_as_in_the_a1_login(self):
        from tests.connectors.eproc.test_eproc_certificate import PROFILE_PAGE

        login_page = page(
            "https://sso.tjsp.jus.br/realms/eproc/protocol/openid-connect/auth?x=1",
            '<button id="kc-login-certificate" onclick="document.location.host = \'certificado-sso.tjsp.jus.br\'">',
        )
        confirm = Response(
            "https://certificado-sso.tjsp.jus.br/realms/eproc/x",
            302,
            [("Location", "https://sso.tjsp.jus.br/otp")],
            b"",
            certificate_sent=True,
        )
        landed = page("https://eproc1g.tjsp.jus.br/eproc/externo_controlador.php?acao=entrar_sso", PROFILE_PAGE)
        session = Mock()
        session.get.return_value = login_page
        session.cookies.jar = [SimpleNamespace(name="PHPSESSID", value="p", domain="eproc1g.tjsp.jus.br")]
        with (
            patch.object(a3.requests, "Session", return_value=session),
            patch.object(a3.mtls, "fetch", return_value=confirm),
            patch.object(a3, "_submit_otp", return_value=landed),
            patch.object(a3, "_choose_profile", return_value=page(PANEL.replace("tjrs", "tjsp"), "painel")) as choose,
        ):
            result = a3.login("tjsp-1g", signer=Mock())
        self.assertIs(choose.call_args.args[2], landed)
        self.assertIn("painel", result[1])

    def test_a_login_that_stops_elsewhere_says_where(self):
        login_page = page(
            "https://sso.tjsp.jus.br/realms/eproc/protocol/openid-connect/auth?x=1",
            '<button id="kc-login-certificate" onclick="document.location.host = \'certificado-sso.tjsp.jus.br\'">',
        )
        confirm = Response(
            "https://certificado-sso.tjsp.jus.br/realms/eproc/x",
            302,
            [("Location", "https://sso.tjsp.jus.br/otp")],
            b"",
            certificate_sent=True,
        )
        elsewhere = page(
            "https://eproc1g.tjsp.jus.br/eproc/externo_controlador.php?acao=termo", "<title>Termo de uso</title>"
        )
        session = Mock()
        session.get.return_value = login_page
        session.cookies.jar = []
        with (
            patch.object(a3.requests, "Session", return_value=session),
            patch.object(a3.mtls, "fetch", return_value=confirm),
            patch.object(a3, "_submit_otp", return_value=elsewhere),
            self.assertRaisesRegex(RuntimeError, "did not reach the panel: .*Termo de uso"),
        ):
            a3.login("tjsp-1g", signer=Mock())


SSO_HOST = "keycloak-eks.tjrs.jus.br"
OTP_AT = f"https://{SSO_HOST}/realms/eproc/login-actions/authenticate"


@patch("jurisync.core.totp.FRESH_CODE_SECONDS", 0)
class CodeStepChecks(unittest.TestCase):
    def submit(self, first, answers):
        session = Mock()
        session.post.side_effect = answers
        with (
            patch.object(a3, "portal_totp_account", return_value={"type": "totp", "secret": "JBSWY3DPEHPK3PXP"}),
            patch("jurisync.core.totp.next_code", return_value="222222"),
            patch("jurisync.core.totp.time.sleep"),
        ):
            try:
                return a3._submit_otp(session, first, "tjrs-1g", sso_host=SSO_HOST)
            finally:
                self.posted = [call.args[0] for call in session.post.call_args_list]

    def test_an_action_escaped_twice_reaches_the_post_unescaped(self):
        form = page(OTP_AT, '<form id="kc-otp-login-form" action="/realms/eproc/x?a=1&amp;amp;b=2"></form>')
        self.submit(form, [page(PANEL, "painel")])
        self.assertEqual(self.posted, [f"https://{SSO_HOST}/realms/eproc/x?a=1&b=2"])

    def test_a_form_without_action_after_both_codes_is_otp_refused(self):
        from jurisync.core.session_pool import LoginRejected

        form = page(OTP_AT, '<form id="kc-otp-login-form" action="/realms/eproc/x"></form>')
        bare = page(OTP_AT, '<form id="kc-otp-login-form"></form>')
        with self.assertRaises(LoginRejected) as raised:
            self.submit(form, [form, bare])
        self.assertEqual(raised.exception.reason, "otp_refused")
        self.assertEqual(len(self.posted), 2)

    def test_the_code_goes_only_to_the_sso_host_the_login_started_on(self):
        from jurisync.core.http import UnsafeUrlError

        for action in ("https://elsewhere.example/realms/eproc/x", "http://keycloak-eks.tjrs.jus.br/realms/eproc/x"):
            form = page(OTP_AT, f'<form id="kc-otp-login-form" action="{action}"></form>')
            with self.subTest(action=action), self.assertRaises(UnsafeUrlError):
                self.submit(form, [page(PANEL, "painel")])
            self.assertEqual(self.posted, [])

    def test_an_empty_action_posts_the_code_to_the_page_itself(self):
        form = page(OTP_AT + "?execution=e", '<form id="kc-otp-login-form" action=""></form>')
        self.assertEqual(self.submit(form, [page(PANEL, "painel")]).url, PANEL)
        self.assertEqual(self.posted, [OTP_AT + "?execution=e"])

    def test_an_empty_action_shown_again_after_both_codes_is_otp_refused(self):
        from jurisync.core.session_pool import LoginRejected

        form = page(OTP_AT, '<form id="kc-otp-login-form" action=""></form>')
        with self.assertRaises(LoginRejected) as raised:
            self.submit(form, [form, form])
        self.assertEqual(raised.exception.reason, "otp_refused")
        self.assertEqual(self.posted, [OTP_AT, OTP_AT])

    def test_the_code_post_does_not_follow_redirects_by_itself(self):
        form = page(OTP_AT, '<form id="kc-otp-login-form" action="/realms/eproc/x"></form>')
        session = Mock()
        session.post.return_value = page(PANEL, "painel")
        with (
            patch.object(a3, "portal_totp_account", return_value={"type": "totp", "secret": "JBSWY3DPEHPK3PXP"}),
            patch("jurisync.core.totp.time.sleep"),
        ):
            a3._submit_otp(session, form, "tjrs-1g", sso_host=SSO_HOST)
        self.assertIs(session.post.call_args.kwargs["allow_redirects"], False)

    def test_a_redirect_after_the_code_to_another_host_is_not_followed(self):
        from jurisync.core.http import UnsafeUrlError

        form = page(OTP_AT, '<form id="kc-otp-login-form" action="/realms/eproc/x"></form>')
        moved = SimpleNamespace(
            url=f"https://{SSO_HOST}/realms/eproc/x", status_code=307, headers={"Location": "https://evil.example/x"}
        )
        session = Mock()
        session.post.return_value = moved
        with (
            patch.object(a3, "portal_totp_account", return_value={"type": "totp", "secret": "JBSWY3DPEHPK3PXP"}),
            patch("jurisync.core.totp.time.sleep"),
            self.assertRaises(UnsafeUrlError),
        ):
            a3._submit_otp(session, form, "tjrs-1g", sso_host=SSO_HOST)
        self.assertEqual(session.post.call_count, 1)
        session.get.assert_not_called()

    def test_redirects_after_the_code_on_the_court_hosts_reach_the_panel(self):
        form = page(OTP_AT, '<form id="kc-otp-login-form" action="/realms/eproc/x"></form>')
        moved = SimpleNamespace(url=f"https://{SSO_HOST}/realms/eproc/x", status_code=302, headers={"Location": PANEL})
        session = Mock()
        session.post.return_value = moved
        session.get.return_value = page(PANEL, "painel")
        with (
            patch.object(a3, "portal_totp_account", return_value={"type": "totp", "secret": "JBSWY3DPEHPK3PXP"}),
            patch("jurisync.core.totp.time.sleep"),
        ):
            self.assertEqual(a3._submit_otp(session, form, "tjrs-1g", sso_host=SSO_HOST).url, PANEL)
        self.assertEqual(session.get.call_args.args[0], PANEL)
        self.assertIs(session.get.call_args.kwargs["allow_redirects"], False)

    def code_session(self, *answers):
        session = Mock()
        session.post.side_effect = list(answers)
        session.get.return_value = page(PANEL, "painel")
        return session

    def post_code(self, session):
        form = page(OTP_AT, '<form id="kc-otp-login-form" action="/realms/eproc/x"></form>')
        with (
            patch.object(a3, "portal_totp_account", return_value={"type": "totp", "secret": "JBSWY3DPEHPK3PXP"}),
            patch("jurisync.core.totp.time.sleep"),
        ):
            return a3._submit_otp(session, form, "tjrs-1g", sso_host=SSO_HOST)

    def test_a_307_or_308_on_the_sso_keeps_the_post_and_its_body(self):
        for status in (307, 308):
            moved = SimpleNamespace(
                url=f"https://{SSO_HOST}/realms/eproc/x", status_code=status, headers={"Location": "/realms/eproc/y"}
            )
            session = self.code_session(moved, page(PANEL, "painel"))
            with self.subTest(status=status):
                self.assertEqual(self.post_code(session).url, PANEL)
                first, second = session.post.call_args_list
                self.assertEqual(second.args[0], f"https://{SSO_HOST}/realms/eproc/y")
                self.assertEqual(second.kwargs["data"], first.kwargs["data"])
                self.assertEqual(second.kwargs["data"]["otp"], first.kwargs["data"]["otp"])
                self.assertIs(second.kwargs["allow_redirects"], False)
                session.get.assert_not_called()

    def test_a_307_to_the_portal_is_refused_without_resending_the_code(self):
        from jurisync.core.http import UnsafeUrlError

        moved = SimpleNamespace(url=f"https://{SSO_HOST}/realms/eproc/x", status_code=307, headers={"Location": PANEL})
        session = self.code_session(moved)
        with self.assertRaises(UnsafeUrlError):
            self.post_code(session)
        self.assertEqual(session.post.call_count, 1)
        session.get.assert_not_called()

    def test_a_301_302_or_303_after_the_code_becomes_a_get(self):
        for status in (301, 302, 303):
            moved = SimpleNamespace(
                url=f"https://{SSO_HOST}/realms/eproc/x", status_code=status, headers={"Location": "/realms/eproc/y"}
            )
            session = self.code_session(moved)
            with self.subTest(status=status):
                self.assertEqual(self.post_code(session).url, PANEL)
                self.assertEqual(session.post.call_count, 1)
                self.assertEqual(session.get.call_args.args[0], f"https://{SSO_HOST}/realms/eproc/y")

    def test_a_code_form_without_the_action_attribute_fails_and_sends_nothing(self):
        bare = page(OTP_AT, '<form id="kc-otp-login-form"></form>')
        session = Mock()
        with (
            patch.object(a3, "portal_totp_account", return_value={"type": "totp", "secret": "JBSWY3DPEHPK3PXP"}),
            self.assertRaisesRegex(RuntimeError, "code form has no action") as raised,
        ):
            a3._submit_otp(session, bare, "tjrs-1g", sso_host=SSO_HOST)
        from jurisync.core.session_pool import login_reason

        self.assertEqual(login_reason(raised.exception), "unexpected")
        session.post.assert_not_called()


class EntryChecks(unittest.TestCase):
    """What the A3 login does with a login page that is not Keycloak's: nothing is sent before the choice."""

    def test_a_classic_page_takes_the_certificate_button_without_a_password(self):
        from tests.connectors.eproc.test_eproc_http_login import CLASSIC_PAGE

        session = Mock()
        session.get.return_value = page("https://eproc1g.tjmg.jus.br/eproc/", CLASSIC_PAGE)
        account = {"type": "totp", "secret": "JBSWY3DPEHPK3PXP"}
        signer = Mock()
        with (
            patch.object(a3.requests, "Session", return_value=session),
            patch.object(a3, "portal_totp_account", return_value=account),
            patch("jurisync.connectors.eproc.http_login.login", return_value=("s", "painel", PANEL)) as classic,
        ):
            self.assertEqual(a3.login("tjmg-1g", signer=signer), ("s", "painel", PANEL))
        classic.assert_called_once_with(None, None, account, portal="tjmg-1g", signer=signer, certificate=True)
        session.post.assert_not_called()

    def test_with_a_password_or_another_host_the_classic_button_is_not_taken(self):
        from tests.connectors.eproc.test_eproc_http_login import CLASSIC_PAGE

        elsewhere = CLASSIC_PAGE.replace(
            "https://eproc1g.tjmg.jus.br/eproc/externo", "https://evil.example.com/externo"
        )
        for text, options in ((CLASSIC_PAGE, {"classic": False}), (elsewhere, {})):
            session = Mock()
            session.get.return_value = page("https://eproc1g.tjmg.jus.br/eproc/", text)
            with (
                patch.object(a3.requests, "Session", return_value=session),
                patch("jurisync.connectors.eproc.http_login.login") as classic,
            ):
                with self.assertRaises(a3.NoKeycloakCertificate):
                    a3.login("tjmg-1g", signer=Mock(), **options)
            classic.assert_not_called()
            session.post.assert_not_called()

    def test_a_bot_challenge_is_passed_in_the_browser_only_for_its_portals(self):
        challenge = page("https://eproc1g.trf6.jus.br/eproc/", "<script>bobcmn TSPD</script>")
        keycloak_page = page(
            "https://sso-eproc.trf6.jus.br/realms/eproc/protocol/openid-connect/auth?x=1",
            "<button onclick=\"document.location.host = 'certificado-sso-eproc.trf6.jus.br'\">",
        )
        session = Mock()
        session.get.return_value = challenge
        with (
            patch.object(a3.requests, "Session", return_value=session),
            patch.object(a3, "_browser_login_page", return_value=keycloak_page) as browser,
            patch.object(a3, "_keycloak_x509", side_effect=RuntimeError("stop here")) as x509,
        ):
            with self.assertRaisesRegex(RuntimeError, "stop here"):
                a3.login("trf6-1g", signer=Mock())
        browser.assert_called_once()
        self.assertEqual(x509.call_args.args[1:3], (keycloak_page, "certificado-sso-eproc.trf6.jus.br"))

        session.get.return_value = page("https://eproc1g.tjrs.jus.br/eproc/", "<script>bobcmn TSPD</script>")
        with (
            patch.object(a3.requests, "Session", return_value=session),
            patch.object(a3, "_browser_login_page") as browser,
        ):
            with self.assertRaises(a3.NoKeycloakCertificate):
                a3.login("tjrs-1g", signer=Mock())
        browser.assert_not_called()
        session.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
