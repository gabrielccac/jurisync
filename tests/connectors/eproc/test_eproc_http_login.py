"""Offline checks for the classic eproc login over HTTP (password, A3 at login_cert.php, then TOTP)."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from jurisync.connectors.eproc import client, http_login
from jurisync.core.mtls import Response
from jurisync.core.session_pool import LoginRejected

BASE = "https://eproc1g.tjmg.jus.br/eproc/"
LOGIN_FORM = '<form id="frmLogin"><input name="txtUsuario"><input name="pwdSenha" type="password"></form>'
OTP_FORM = '<form id="frmLogin"><input name="txtAcessoCodigo"><input name="hdnAcao" value="2fa_validar"></form>'
PANEL = BASE + "controlador.php?acao=painel_adv_listar&acao_origem=principal&hash=h"
ACCOUNT = {"type": "totp", "secret": "JBSWY3DPEHPK3PXP"}


def reply(url, status=200, text="", location=None):
    return SimpleNamespace(url=url, status_code=status, text=text, headers={"location": location} if location else {})


def session_with(gets, posts):
    session = Mock()
    session.get.side_effect = gets
    session.post.side_effect = posts
    session.cookies.jar = [SimpleNamespace(name="PHPSESSID", value="p", domain="eproc1g.tjmg.jus.br")]
    return session


class ClassicFormDetection(unittest.TestCase):
    def test_portal_without_the_classic_form_sends_nothing(self):
        session = session_with([reply(BASE, text="<html>bot challenge</html>")], [])
        with patch.object(http_login.requests, "Session", return_value=session):
            with self.assertRaises(http_login.NotClassicLogin):
                http_login.login("u", "p", ACCOUNT, portal="tjmg-1g", signer=Mock())
        session.post.assert_not_called()

    def test_keycloak_page_with_hidden_classic_fields_sends_nothing(self):
        # TRF4 SSO (TRF4 sections, TNU): the Keycloak form plus a hidden frm-login with the classic field names.
        page = (
            '<form id="kc-form-login"><input name="username"><input name="password" type="password"></form>'
            '<form id="frm-login" action="https://eproctnu.cjf.jus.br/eproc/index.php">'
            '<input type="hidden" name="hdnAcao"><input type="hidden" name="txtUsuario">'
            '<input type="hidden" name="pwdSenha"></form>'
        )
        session = session_with([reply("https://eproc-sso.trf4.jus.br/realms/eproc/", text=page)], [])
        with patch.object(http_login.requests, "Session", return_value=session):
            with self.assertRaises(http_login.NotClassicLogin):
                http_login.login("u", "p", ACCOUNT, portal="tnu", signer=Mock())
        session.post.assert_not_called()


@patch("jurisync.core.totp.FRESH_CODE_SECONDS", 0)  # the first code is sent at once, never after a wait
class CertificateFlow(unittest.TestCase):
    def test_password_then_a3_then_totp_reach_the_panel(self):
        cert = Response(
            BASE + "priv/login_cert.php?acao_origem=",
            302,
            [("Location", "../externo_controlador.php?acao=entrar_cert")],
            certificate_sent=True,
        )
        session = session_with(
            gets=[
                reply(BASE, text=LOGIN_FORM),
                reply(
                    BASE + "externo_controlador.php?acao=entrar_cert",
                    302,
                    location="externo_controlador.php?acao=principal",
                ),
                reply(BASE + "externo_controlador.php?acao=principal", text=OTP_FORM),
                reply(
                    BASE + "externo_controlador.php?acao=entrar_cert", 302, location="controlador.php?acao=principal"
                ),
                reply(BASE + "controlador.php?acao=principal", 302, location=PANEL),
                reply(PANEL, text="Painel do Advogado"),
            ],
            posts=[
                reply(
                    BASE + "externo_controlador.php?acao=login_cert", 302, location="priv/login_cert.php?acao_origem="
                ),
                reply(BASE + "index.php", 302, location=BASE + "externo_controlador.php?acao=entrar_cert"),
            ],
        )
        with (
            patch.object(http_login.requests, "Session", return_value=session),
            patch.object(http_login.mtls, "fetch", return_value=cert) as fetch,
        ):
            result = http_login.login("u", "p", ACCOUNT, portal="tjmg-1g", signer=Mock(), certificate=True)
        self.assertEqual(result[2], PANEL)
        self.assertTrue(fetch.call_args.args[0].endswith("/eproc/priv/login_cert.php?acao_origem="))
        password_post, otp_post = session.post.call_args_list
        self.assertTrue(password_post.args[0].endswith("externo_controlador.php?acao=login_cert"))
        self.assertEqual(password_post.kwargs["data"]["hdnAcao"], "login")
        self.assertEqual(otp_post.kwargs["data"]["hdnAcao"], "2fa_validar")
        self.assertEqual(len(otp_post.kwargs["data"]["txtAcessoCodigo"]), 6)

    def test_refused_certificate_is_reported(self):
        cert = Response(
            BASE + "priv/login_cert.php?acao_origem=",
            302,
            [("Location", "../externo_controlador.php?acao=principal&erro=erro_certificado")],
            certificate_sent=True,
        )
        session = session_with(
            gets=[reply(BASE, text=LOGIN_FORM)],
            posts=[
                reply(
                    BASE + "externo_controlador.php?acao=login_cert", 302, location="priv/login_cert.php?acao_origem="
                )
            ],
        )
        with (
            patch.object(http_login.requests, "Session", return_value=session),
            patch.object(http_login.mtls, "fetch", return_value=cert),
        ):
            with self.assertRaisesRegex(RuntimeError, "erro_certificado"):
                http_login.login("u", "p", ACCOUNT, portal="tjmg-1g", signer=Mock(), certificate=True)


@patch("jurisync.core.totp.FRESH_CODE_SECONDS", 0)  # the first code is sent at once, never after a wait
class PasswordFlow(unittest.TestCase):
    """ "Entrar": the password alone goes to index.php, then the TOTP (JFRJ, JFES, TJMG without a token)."""

    def test_password_then_totp_reach_the_panel_without_the_certificate(self):
        session = session_with(
            gets=[
                reply(BASE, text=LOGIN_FORM),
                reply(BASE + "externo_controlador.php?acao=principal", text=OTP_FORM),
                reply(BASE + "controlador.php?acao=principal", 302, location=PANEL),
                reply(PANEL, text="Painel do Advogado"),
            ],
            posts=[
                reply(BASE + "index.php", 302, location="externo_controlador.php?acao=principal"),
                reply(BASE + "index.php", 302, location=BASE + "controlador.php?acao=principal"),
            ],
        )
        with (
            patch.object(http_login.requests, "Session", return_value=session),
            patch.object(http_login.mtls, "fetch") as fetch,
        ):
            result = http_login.login("u", "p", ACCOUNT, portal="tjmg-1g")
        self.assertEqual(result[2], PANEL)
        fetch.assert_not_called()
        password_post, otp_post = session.post.call_args_list
        self.assertEqual(password_post.args[0], BASE + "index.php")
        self.assertEqual(password_post.kwargs["data"]["hdnAcao"], "login")
        self.assertEqual(otp_post.kwargs["data"]["hdnAcao"], "2fa_validar")

    def test_refused_password_is_never_sent_again(self):
        session = session_with(
            gets=[
                reply(BASE, text=LOGIN_FORM),
                reply(BASE + "externo_controlador.php?acao=principal", text=LOGIN_FORM),
            ],
            posts=[reply(BASE + "index.php", 302, location="externo_controlador.php?acao=principal")],
        )
        with patch.object(http_login.requests, "Session", return_value=session):
            with self.assertRaises(LoginRejected):
                http_login.login("u", "p", ACCOUNT, portal="tjmg-1g")
        self.assertEqual(session.post.call_count, 1)

    def test_landing_outside_the_panel_follows_the_panel_link(self):
        cadastro = BASE + "controlador.php?acao=pessoa_alterar&hash=h"
        session = session_with(
            gets=[
                reply(BASE, text=LOGIN_FORM),
                reply(BASE + "externo_controlador.php?acao=principal", text=OTP_FORM),
                reply(cadastro, text='<a href="controlador.php?acao=painel_adv_listar&amp;hash=h">Painel</a>'),
                reply(PANEL, text="Painel do Advogado"),
            ],
            posts=[
                reply(BASE + "index.php", 302, location="externo_controlador.php?acao=principal"),
                reply(BASE + "index.php", 302, location=cadastro),
            ],
        )
        with patch.object(http_login.requests, "Session", return_value=session):
            result = http_login.login("u", "p", ACCOUNT, portal="tjmg-1g")
        self.assertEqual(result[2], PANEL)
        self.assertEqual(session.post.call_count, 2)

    def test_registration_update_page_without_a_panel_link_is_explained(self):
        cadastro = BASE + "controlador.php?acao=pessoa_alterar&hash=h"
        session = session_with(
            gets=[
                reply(BASE, text=LOGIN_FORM),
                reply(BASE + "externo_controlador.php?acao=principal", text=OTP_FORM),
                reply(cadastro, text="<title>Alterar Cadastro</title>"),
            ],
            posts=[
                reply(BASE + "index.php", 302, location="externo_controlador.php?acao=principal"),
                reply(BASE + "index.php", 302, location=cadastro),
            ],
        )
        with patch.object(http_login.requests, "Session", return_value=session):
            with self.assertRaisesRegex(RuntimeError, "holds the login on its registration update page"):
                http_login.login("u", "p", ACCOUNT, portal="tjmg-1g")

    def test_account_that_needs_the_certificate_says_how_to_log_in(self):
        session = session_with(
            gets=[reply(BASE, text=LOGIN_FORM)],
            posts=[reply(BASE + "index.php", 302, location="priv/login_cert.php?acao_origem=")],
        )
        with (
            patch.object(http_login.requests, "Session", return_value=session),
            patch.object(http_login.mtls, "fetch") as fetch,
        ):
            with self.assertRaisesRegex(RuntimeError, "TJMG_1G_AUTH=a3"):
                http_login.login("u", "p", ACCOUNT, portal="tjmg-1g")
        fetch.assert_not_called()


class ClientRouting(unittest.TestCase):
    def test_falls_back_to_the_browser_only_before_credentials_are_sent(self):
        with (
            patch.object(client, "uses_a3", return_value=False),
            patch.object(client.portals, "eproc", return_value=SimpleNamespace(uses_certificate=lambda: False)),
            patch.object(client, "_credentials", return_value=("u", "p")),
            patch.object(client, "portal_totp_account", return_value=ACCOUNT),
            patch.object(http_login, "login", side_effect=http_login.NotClassicLogin("no form")),
            patch.object(client, "login", return_value="browser") as browser,
        ):
            self.assertEqual(client.authenticate("trf6-1g"), "browser")
        browser.assert_called_once()

    def test_password_route_unless_the_customer_logs_in_with_the_token(self):
        for a3, expected in ((False, False), (True, True)):
            with (
                patch.object(client, "uses_a3", return_value=a3),
                patch.object(client, "_credentials", return_value=("u", "p")),
                patch.object(client, "portal_totp_account", return_value=ACCOUNT),
                patch.dict("os.environ", {"TRF2_1G_RJ_USERNAME": "u", "TRF2_1G_RJ_PASSWORD": "p"}),
                patch.object(http_login, "login", return_value="http") as http,
            ):
                self.assertEqual(client.authenticate("trf2-1g-rj"), "http")
            self.assertIs(http.call_args.kwargs["certificate"], expected)

    def test_token_without_a_password_keeps_the_keycloak_certificate_login(self):
        from jurisync.connectors.eproc import a3

        with (
            patch.object(client, "uses_a3", return_value=True),
            patch.dict("os.environ", {"TJRS_1G_USERNAME": "", "TJRS_1G_PASSWORD": ""}),
            patch.object(a3, "login", return_value="a3") as token_login,
            patch.object(http_login, "login") as http,
        ):
            self.assertEqual(client.authenticate("tjrs-1g"), "a3")
        token_login.assert_called_once()
        http.assert_not_called()


TJTO = "https://eproc1.tjto.jus.br/eprocV2_prod_1grau/"
TJTO_CAPTCHA_URL = TJTO + "externo_controlador.php?acao=principal&acao_retorno=login"
# Sanitized TJTO captcha screen: the picture is a placeholder data URI.
TJTO_CAPTCHA = (
    '<form id="frmLogin" action="index.php"><input type="hidden" id="hdnStrTela" value="captcha">'
    '<div id="divInfraCaptcha"><label id="lblInfraCaptcha"><img src="data:image/png;base64,UElD"></label>'
    '<input name="txtInfraCaptcha" maxlength="4"><input type="hidden" name="hdnInfraCaptcha" value="0"></div>'
    '<input type="hidden" name="hdnAcao" value="login"><input type="hidden" name="hdnDebug" value=""></form>'
)
TJTO_PANEL = TJTO + "controlador.php?acao=painel_adv_listar&hash=h"


def tjto_session(gets, posts):
    session = session_with(gets, posts)
    session.cookies.jar = [SimpleNamespace(name="PHPSESSID", value="p", domain="eproc1.tjto.jus.br")]
    return session


@patch("jurisync.core.totp.FRESH_CODE_SECONDS", 0)  # the first code is sent at once, never after a wait
class InfraCaptchaFlow(unittest.TestCase):
    def login(self, session, answers):
        solve = Mock(side_effect=answers)
        with (
            patch.object(http_login.requests, "Session", return_value=session),
            patch.object(http_login.image_captcha, "solve", solve),
        ):
            return http_login.login("TO001234", "p", ACCOUNT, portal="tjto-1g"), solve

    def test_password_to_index_then_captcha_redraw_and_answer_then_totp(self):
        session = tjto_session(
            gets=[
                reply(TJTO, text=LOGIN_FORM),
                reply(TJTO_CAPTCHA_URL, text=TJTO_CAPTCHA),  # after the password
                reply(TJTO_CAPTCHA_URL, text=TJTO_CAPTCHA),  # redrawn after an unreadable picture
                reply(TJTO_CAPTCHA_URL, text=TJTO_CAPTCHA),  # a wrong code draws a new picture
                reply(TJTO + "externo_controlador.php?acao=principal", text=OTP_FORM),
                reply(TJTO_PANEL, text="Painel do Advogado"),
            ],
            posts=[
                reply(TJTO + "index.php", 302, location="externo_controlador.php?acao=principal&acao_retorno=login"),
                reply(TJTO + "index.php", 302, location="externo_controlador.php?acao=principal&acao_retorno=login"),
                reply(TJTO + "index.php", 302, location="externo_controlador.php?acao=principal"),
                reply(TJTO + "index.php", 302, location=TJTO_PANEL),
            ],
        )
        unreadable = http_login.image_captcha.UnreadableCaptcha("no code")
        result, solve = self.login(session, [unreadable, ("aB3x", "local"), ("Zz99", "model")])
        self.assertEqual(result[2], TJTO_PANEL)
        self.assertEqual([c.kwargs["attempt"] for c in solve.call_args_list], [0, 0, 1])
        self.assertEqual(solve.call_args.args[0], b"PIC")
        password, wrong, right, otp = session.post.call_args_list
        self.assertTrue(password.args[0].endswith("/eprocV2_prod_1grau/index.php"))  # not acao=login_cert
        self.assertEqual(password.kwargs["data"]["hdnAcao"], "login")
        self.assertEqual(
            right.kwargs["data"],
            {"txtInfraCaptcha": "Zz99", "hdnInfraCaptcha": "1", "hdnAcao": "login", "hdnDebug": ""},
        )
        self.assertEqual(wrong.kwargs["data"]["txtInfraCaptcha"], "aB3x")
        self.assertEqual(otp.kwargs["data"]["hdnAcao"], "2fa_validar")

    def test_refused_password_after_the_captcha_is_reported(self):
        refused = TJTO + "externo_controlador.php?acao=principal&msg=Senha+ou+usu%E1rio+Inv%E1lidos"
        session = tjto_session(
            gets=[
                reply(TJTO, text=LOGIN_FORM),
                reply(TJTO_CAPTCHA_URL, text=TJTO_CAPTCHA),
                reply(refused, text=LOGIN_FORM),
            ],
            posts=[
                reply(TJTO + "index.php", 302, location=TJTO_CAPTCHA_URL),
                reply(TJTO + "index.php", 302, location=refused),
            ],
        )
        with self.assertRaisesRegex(
            http_login.LoginRejected, "refused the user or password.*Senha ou usuário Inválidos"
        ):
            self.login(session, [("aB3x", "local")])
        self.assertEqual(session.post.call_count, 2)

    def test_the_picture_is_read_from_either_captcha_container(self):
        picture = '<img src="data:image/png;base64,UElD">'
        refused = TJTO + "externo_controlador.php?acao=principal&msg=Senha+ou+usu%E1rio+Inv%E1lidos"
        for container in (
            f'<div id="divInfraCaptcha">{picture}</div>',
            f'<label id="lblInfraCaptcha">{picture}</label>',
        ):
            with self.subTest(container=container):
                screen = f'<form id="frmLogin" action="index.php">{container}<input name="txtInfraCaptcha"></form>'
                session = tjto_session(
                    gets=[
                        reply(TJTO, text=LOGIN_FORM),
                        reply(TJTO_CAPTCHA_URL, text=screen),
                        reply(refused, text=LOGIN_FORM),
                    ],
                    posts=[
                        reply(TJTO + "index.php", 302, location=TJTO_CAPTCHA_URL),
                        reply(TJTO + "index.php", 302, location=refused),
                    ],
                )
                solve = Mock(return_value=("aB3x", "local"))
                with (
                    patch.object(http_login.requests, "Session", return_value=session),
                    patch.object(http_login.image_captcha, "solve", solve),
                    self.assertRaises(http_login.LoginRejected),
                ):
                    http_login.login("TO001234", "p", ACCOUNT, portal="tjto-1g")
                self.assertEqual(solve.call_args.args[0], b"PIC")

    def test_stops_after_three_wrong_codes(self):
        session = tjto_session(
            gets=[reply(TJTO, text=LOGIN_FORM)] + [reply(TJTO_CAPTCHA_URL, text=TJTO_CAPTCHA)] * 4,
            posts=[reply(TJTO + "index.php", 302, location=TJTO_CAPTCHA_URL)] * 4,
        )
        with self.assertRaisesRegex(RuntimeError, "not accepted after 3 answers"):
            self.login(session, [("aaaa", "local"), ("bbbb", "model"), ("cccc", "model")])
        self.assertEqual(session.post.call_count, 4)  # the password and three codes

    def test_a_username_outside_the_stated_format_is_not_sent(self):
        session = tjto_session(gets=[reply(TJTO, text=LOGIN_FORM)], posts=[])
        with (
            patch.object(http_login.requests, "Session", return_value=session),
            self.assertRaisesRegex(RuntimeError, "UF \\+ OAB.*or the CPF.*TJTO_1G_USERNAME.*nothing was sent"),
        ):
            http_login.login("TO1234", "p", ACCOUNT, portal="tjto-1g")
        session.post.assert_not_called()

    def test_a_cpf_is_a_valid_username(self):
        pattern = http_login.USERNAME_FORMATS["TJTO"][0]
        for username in ("00000000000", "000.000.000-00", "TO001234"):
            self.assertTrue(pattern.fullmatch(username), username)
        for username in ("TO1234", "0000000000", "000.000.000.00", "fulana"):
            self.assertFalse(pattern.fullmatch(username), username)


CLASSIC_PAGE = (
    f'<form id="frmLogin" action="{BASE}index.php" method="post">'
    '<input name="txtUsuario" type="text"><input name="pwdSenha" type="password">'
    '<input type="hidden" name="hdnAcao" value=""><input type="hidden" name="hdnDebug" value="">'
    f'<input type="hidden" id="destino_v2_cert" name="destino_v2_cert" value="{BASE}externo_controlador.php?acao=login_cert">'
    "</form>"
)


@patch("jurisync.core.totp.FRESH_CODE_SECONDS", 0)  # the first code is sent at once, never after a wait
class CertificateOnlyFlow(unittest.TestCase):
    """ "Certificado Digital" without a user or password (an A3 customer): the form goes as ``SubmitCert()`` sends it."""

    def cert(self, location="../externo_controlador.php?acao=entrar_cert"):
        return Response(BASE + "priv/login_cert.php?acao_origem=", 302, [("Location", location)], certificate_sent=True)

    def test_the_form_goes_empty_to_the_certificate_address_then_the_token_and_the_code(self):
        session = session_with(
            gets=[
                reply(BASE, text=CLASSIC_PAGE),
                reply(BASE + "externo_controlador.php?acao=entrar_cert", text=OTP_FORM),
                reply(BASE + "controlador.php?acao=principal", 302, location=PANEL),
                reply(PANEL, text="Painel do Advogado"),
            ],
            posts=[
                reply(
                    BASE + "externo_controlador.php?acao=login_cert", 302, location="priv/login_cert.php?acao_origem="
                ),
                reply(BASE + "index.php", 302, location=BASE + "controlador.php?acao=principal"),
            ],
        )
        with (
            patch.object(http_login.requests, "Session", return_value=session),
            patch.object(http_login.mtls, "fetch", return_value=self.cert()) as fetch,
        ):
            result = http_login.login(None, None, ACCOUNT, portal="tjmg-1g", signer=Mock(), certificate=True)
        self.assertEqual(result[2], PANEL)
        fetch.assert_called_once()
        certificate_post, otp_post = session.post.call_args_list
        self.assertEqual(certificate_post.args[0], BASE + "externo_controlador.php?acao=login_cert")
        sent = certificate_post.kwargs["data"]
        self.assertEqual((sent["txtUsuario"], sent["pwdSenha"]), ("", ""))
        self.assertIn("destino_v2_cert", sent)  # the form's own fields, untouched
        self.assertEqual(otp_post.kwargs["data"]["hdnAcao"], "2fa_validar")

    def test_without_the_certificate_button_nothing_is_sent(self):
        session = session_with([reply(BASE, text=LOGIN_FORM)], [])
        with patch.object(http_login.requests, "Session", return_value=session):
            with self.assertRaises(http_login.NotClassicLogin):
                http_login.login(None, None, ACCOUNT, portal="tjmg-1g", signer=Mock(), certificate=True)
        session.post.assert_not_called()

    def test_a_certificate_address_on_another_host_sends_nothing(self):
        page = CLASSIC_PAGE.replace(
            f'value="{BASE}externo_controlador.php?acao=login_cert"',
            'value="https://evil.example.com/externo_controlador.php?acao=login_cert"',
        )
        session = session_with([reply(BASE, text=page)], [])
        with patch.object(http_login.requests, "Session", return_value=session):
            with self.assertRaises(Exception):  # noqa: B017 - refused before anything is posted
                http_login.login(None, None, ACCOUNT, portal="tjmg-1g", signer=Mock(), certificate=True)
        session.post.assert_not_called()

    def test_the_password_route_still_needs_both(self):
        with self.assertRaises(ValueError):
            http_login.login("u", None, ACCOUNT, portal="tjmg-1g", signer=Mock())

    def test_a_refused_certificate_is_reported(self):
        session = session_with(
            gets=[reply(BASE, text=CLASSIC_PAGE)],
            posts=[
                reply(
                    BASE + "externo_controlador.php?acao=login_cert", 302, location="priv/login_cert.php?acao_origem="
                )
            ],
        )
        with (
            patch.object(http_login.requests, "Session", return_value=session),
            patch.object(
                http_login.mtls,
                "fetch",
                return_value=self.cert("../externo_controlador.php?acao=principal&erro=erro_certificado"),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "erro_certificado"):
                http_login.login(None, None, ACCOUNT, portal="tjmg-1g", signer=Mock(), certificate=True)


if __name__ == "__main__":
    unittest.main()
