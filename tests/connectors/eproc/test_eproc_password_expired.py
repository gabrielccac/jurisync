"""The eproc "Alterar Senha" page (password expired, change required) stops the login as ``password_expired``.

Seen at TJRJ eproc 1G/2G. The pages below are fictitious reconstructions: no real user, password or process.
"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mcp.client.client import Client

from jurisync.connectors.eproc import a3, auth, http_login, server
from jurisync.core import login_refusals, session_pool
from jurisync.core.mtls import Response
from jurisync.core.session_pool import LoginRejected

BASE = "https://eproc1g.tjmg.jus.br/eproc/"
LOGIN_FORM = '<form id="frmLogin"><input name="txtUsuario"><input name="pwdSenha" type="password"></form>'
OTP_FORM = '<form id="frmLogin"><input name="txtAcessoCodigo"><input name="hdnAcao" value="2fa_validar"></form>'
PANEL = BASE + "controlador.php?acao=painel_adv_listar&acao_origem=principal&hash=h"
CHANGE = BASE + "controlador.php?acao=usuario_alterar_senha&acao_origem=principal&hash=h"
ACCOUNT = {"type": "totp", "secret": "JBSWY3DPEHPK3PXP"}
KEYCLOAK = "https://sso.example.jus.br/auth/realms/pje/login-actions/required-action?execution=UPDATE_PASSWORD&tab_id=t"

# The menu of every logged-in eproc page links to "Alterar Senha": that link alone never means a forced change.
MENU = (
    '<ul id="main-menu"><li><a href="controlador.php?acao=usuario_alterar_senha&amp;hash=h">Alterar Senha</a></li>'
    '<li><a href="controlador.php?acao=painel_adv_listar&amp;hash=h">Painel do Advogado</a></li></ul>'
)
PANEL_PAGE = f"<html><head><title>eproc - Painel do Advogado</title></head><body>{MENU}<table></table></body></html>"
CLASSIC_CHANGE_PAGE = f"""<html><head><title>eproc - Alterar Senha</title></head><body>{MENU}
<div id="divInfraAvisoFundo">Sua senha expirou. É necessário alterar sua senha para continuar.</div>
<form id="frmAlterarSenha" method="post">
<input type="password" name="pwdSenhaAtual" id="pwdSenhaAtual">
<input type="password" name="pwdNovaSenha" id="pwdNovaSenha">
<input type="password" name="pwdConfirmacaoSenha" id="pwdConfirmacaoSenha">
<button type="submit" name="sbmSalvar">Salvar</button></form></body></html>"""
KEYCLOAK_CHANGE_PAGE = """<html><head><title>Atualizar senha</title></head><body>
<div class="alert alert-warning"><span class="kc-feedback-text">Você precisa alterar sua senha.</span></div>
<form id="kc-passwd-update-form" action="https://sso.example.jus.br/auth/realms/pje/login-actions/required-action">
<input type="password" id="password-new" name="password-new">
<input type="password" id="password-confirm" name="password-confirm"></form></body></html>"""


def reply(url, status=200, text="", location=None):
    return SimpleNamespace(url=url, status_code=status, text=text, headers={"location": location} if location else {})


def session_with(gets, posts):
    session = Mock()
    session.get.side_effect = gets
    session.post.side_effect = posts
    session.cookies.jar = [SimpleNamespace(name="PHPSESSID", value="p", domain="eproc1g.tjmg.jus.br")]
    return session


class PasswordChangePageTests(unittest.TestCase):
    def test_the_change_page_is_recognized_in_each_shape(self):
        cases = {
            "eproc action in the address": (CHANGE, "<html></html>"),
            "Keycloak required action in the address": (KEYCLOAK, "<html></html>"),
            "Keycloak update form": (BASE + "x", KEYCLOAK_CHANGE_PAGE),
            "eproc change form": (BASE + "controlador.php?acao=principal", CLASSIC_CHANGE_PAGE),
            "page title": (BASE + "controlador.php", "<title>Alteração de Senha</title>"),
            "expired msg in the address of the login form": (
                BASE + "externo_controlador.php?acao=principal&msg=Sua+senha+expirou",
                LOGIN_FORM,
            ),
            "expired message on the login form": (
                BASE + "externo_controlador.php?acao=principal",
                LOGIN_FORM + '<div class="alert-error">Senha expirada. Altere sua senha.</div>',
            ),
        }
        for name, (url, html) in cases.items():
            with self.subTest(name):
                self.assertTrue(auth.password_change(url, html))

    def test_a_menu_link_or_a_help_line_is_not_the_change_page(self):
        cases = {
            "panel with the menu link": (PANEL, PANEL_PAGE),
            "panel showing the change form markup": (PANEL, CLASSIC_CHANGE_PAGE),
            "landing page with the menu link": (BASE + "controlador.php?acao=principal", f"<body>{MENU}</body>"),
            "notice on a logged-in page": (
                BASE + "controlador.php?acao=principal",
                f'<body>{MENU}<div class="alert">Sua senha expirou ontem? Veja o manual.</div></body>',
            ),
            "help link under the login form": (
                BASE,
                LOGIN_FORM + '<a href="recuperar_senha.php">Senha expirada? Clique aqui</a>',
            ),
            "help link inside an alert box": (
                BASE,
                LOGIN_FORM + '<div class="alert"><a href="recuperar_senha.php">Senha expirada? Clique aqui</a></div>',
            ),
            "help button inside an alert box": (
                BASE,
                LOGIN_FORM + '<div class="alert-error"><button>Sua senha expirou</button></div>',
            ),
            "question inside an alert box": (
                BASE,
                LOGIN_FORM + '<div class="alert">Sua senha expirou? Use o link de recuperação.</div>',
            ),
            "plain login form": (BASE, LOGIN_FORM),
            "registration update page": (
                BASE + "controlador.php?acao=pessoa_alterar",
                "<title>Alterar Cadastro</title>",
            ),
            "registration update page with expired msg": (
                BASE + "controlador.php?acao=pessoa_alterar&msg=Sua+senha+expirou",
                "<title>Alterar Cadastro</title>",
            ),
        }
        for name, (url, html) in cases.items():
            with self.subTest(name):
                self.assertFalse(auth.password_change(url, html))

    def test_the_refusal_is_sanitized_and_names_the_reason(self):
        error = auth.password_expired("tjrj-eproc-1g")
        self.assertIsInstance(error, LoginRejected)
        self.assertEqual(error.reason, "password_expired")
        self.assertIn("Alterar Senha", str(error))
        self.assertTrue(str(error).startswith("tjrj-eproc-1g: "))


@patch("jurisync.core.totp.FRESH_CODE_SECONDS", 0)  # the first code is sent at once, never after a wait
class HttpLoginTests(unittest.TestCase):
    def login(self, session):
        with patch.object(http_login.requests, "Session", return_value=session):
            return http_login.login("u", "p", ACCOUNT, portal="tjmg-1g")

    def test_change_page_right_after_the_password_is_password_expired(self):
        session = session_with(
            gets=[reply(BASE, text=LOGIN_FORM), reply(CHANGE, text=CLASSIC_CHANGE_PAGE)],
            posts=[reply(BASE + "index.php", 302, location=CHANGE)],
        )
        with self.assertRaises(LoginRejected) as raised:
            self.login(session)
        self.assertEqual(raised.exception.reason, "password_expired")
        self.assertEqual(session.post.call_count, 1)  # nothing is filled on the change page
        session.close.assert_called_once()

    def test_change_page_after_the_code_is_password_expired_even_with_a_panel_link(self):
        session = session_with(
            gets=[
                reply(BASE, text=LOGIN_FORM),
                reply(BASE + "externo_controlador.php?acao=principal", text=OTP_FORM),
                reply(BASE + "controlador.php?acao=principal", 302, location=CHANGE),
                reply(CHANGE, text=CLASSIC_CHANGE_PAGE),
            ],
            posts=[
                reply(BASE + "index.php", 302, location="externo_controlador.php?acao=principal"),
                reply(BASE + "index.php", 302, location=BASE + "controlador.php?acao=principal"),
            ],
        )
        with self.assertRaises(LoginRejected) as raised:
            self.login(session)
        self.assertEqual(raised.exception.reason, "password_expired")
        self.assertEqual(session.post.call_count, 2)

    def test_panel_that_redirects_back_to_the_change_page_is_password_expired(self):
        landing = BASE + "controlador.php?acao=principal"
        session = session_with(
            gets=[
                reply(BASE, text=LOGIN_FORM),
                reply(BASE + "externo_controlador.php?acao=principal", text=OTP_FORM),
                reply(landing, text=f"<body>{MENU}</body>"),
                reply(PANEL, 302, location=CHANGE),
                reply(CHANGE, text=f"<title>Alterar Senha</title>{MENU}"),
            ],
            posts=[
                reply(BASE + "index.php", 302, location="externo_controlador.php?acao=principal"),
                reply(BASE + "index.php", 302, location=landing),
            ],
        )
        with self.assertRaises(LoginRejected) as raised:
            self.login(session)
        self.assertEqual(raised.exception.reason, "password_expired")

    def test_expired_message_on_the_login_form_is_password_expired(self):
        refused = BASE + "externo_controlador.php?acao=principal&msg=Sua+senha+expirou"
        session = session_with(
            gets=[reply(BASE, text=LOGIN_FORM), reply(refused, text=LOGIN_FORM)],
            posts=[reply(BASE + "index.php", 302, location=refused)],
        )
        with self.assertRaises(LoginRejected) as raised:
            self.login(session)
        self.assertEqual(raised.exception.reason, "password_expired")

    def test_wrong_password_stays_credentials_refused(self):
        refused = BASE + "externo_controlador.php?acao=principal&msg=Senha+ou+usu%E1rio+Inv%E1lidos"
        session = session_with(
            gets=[reply(BASE, text=LOGIN_FORM), reply(refused, text=LOGIN_FORM)],
            posts=[reply(BASE + "index.php", 302, location=refused)],
        )
        with self.assertRaises(LoginRejected) as raised:
            self.login(session)
        self.assertEqual(raised.exception.reason, "credentials_refused")

    def test_help_link_in_alert_error_stays_credentials_refused(self):
        refused = BASE + "externo_controlador.php?acao=principal"
        html = (
            LOGIN_FORM + '<div class="alert-error"><a href="recuperar_senha.php">Senha expirada? Clique aqui</a></div>'
        )
        session = session_with(
            gets=[reply(BASE, text=LOGIN_FORM), reply(refused, text=html)],
            posts=[reply(BASE + "index.php", 302, location=refused)],
        )
        with self.assertRaises(LoginRejected) as raised:
            self.login(session)
        self.assertEqual(raised.exception.reason, "credentials_refused")

    def test_panel_with_the_menu_link_logs_in(self):
        session = session_with(
            gets=[
                reply(BASE, text=LOGIN_FORM),
                reply(BASE + "externo_controlador.php?acao=principal", text=OTP_FORM),
                reply(PANEL, text=PANEL_PAGE),
            ],
            posts=[
                reply(BASE + "index.php", 302, location="externo_controlador.php?acao=principal"),
                reply(BASE + "index.php", 302, location=PANEL),
            ],
        )
        self.assertEqual(self.login(session)[2], PANEL)


class BrowserLoginTests(unittest.TestCase):
    def driver(self, url, source):
        driver = Mock(page_source=source)
        driver.get_current_url.return_value = url
        return driver

    def test_keycloak_update_password_is_password_expired(self):
        driver = self.driver(KEYCLOAK, KEYCLOAK_CHANGE_PAGE)
        with patch.object(auth, "has", return_value=False), self.assertRaises(LoginRejected) as raised:
            auth.wait_for_step(driver, timeout=2)
        self.assertEqual(raised.exception.reason, "password_expired")
        driver.click.assert_not_called()

    def test_eproc_change_page_after_the_broker_is_password_expired(self):
        # TJRJ: Keycloak (PDPJ broker) and the code pass, then eproc itself holds the login on "Alterar Senha".
        driver = self.driver(CHANGE, CLASSIC_CHANGE_PAGE)
        with patch.object(auth, "has", return_value=False), self.assertRaises(LoginRejected) as raised:
            auth.wait_for_step(driver, timeout=2)
        self.assertEqual(raised.exception.reason, "password_expired")

    def test_the_refusal_crosses_the_whole_browser_login(self):
        driver = self.driver(CHANGE, CLASSIC_CHANGE_PAGE)
        driver.wait_for_element.return_value = Mock()
        with (
            patch("seleniumbase.Driver", return_value=driver),
            patch.object(auth, "has", side_effect=lambda _d, selector, *a, **k: selector in ("#username", "#kc-login")),
            patch.object(auth, "_fill_field", return_value=Mock()),
            patch.object(auth.time, "sleep"),
            self.assertRaises(LoginRejected) as raised,
        ):
            auth._browser_login("u", "p", "tjrj-eproc-1g", False)
        self.assertEqual(raised.exception.reason, "password_expired")
        driver.quit.assert_called_once()

    def test_change_page_with_an_enviar_button_is_not_taken_for_a_captcha(self):
        driver = self.driver(CHANGE, CLASSIC_CHANGE_PAGE + "<button>Enviar</button>")
        with (
            patch.object(auth, "has", side_effect=lambda _d, selector, *a, **k: "Enviar" in selector),
            self.assertRaises(LoginRejected) as raised,
        ):
            auth.wait_for_step(driver, timeout=2)
        self.assertEqual(raised.exception.reason, "password_expired")
        driver.click.assert_not_called()

    def test_classic_form_back_with_an_expired_msg_is_password_expired(self):
        driver = self.driver(BASE + "externo_controlador.php?acao=principal&msg=Sua+senha+expirou", LOGIN_FORM)
        with (
            patch.object(auth, "has", side_effect=lambda _d, selector, *a, **k: selector == "#txtUsuario"),
            self.assertRaises(LoginRejected) as raised,
        ):
            auth.wait_for_step(driver, timeout=2)
        self.assertEqual(raised.exception.reason, "password_expired")

    def test_login_step_whose_error_says_expired_is_password_expired(self):
        cases = (
            (
                LOGIN_FORM + '<div class="alert-error">Sua senha expirou.</div>',
                "Sua senha expirou.",
                "password_expired",
            ),
            (
                LOGIN_FORM + '<div class="alert-error"><button>Sua senha expirou</button></div>',
                "Sua senha expirou",
                "credentials_refused",
            ),
            (LOGIN_FORM + '<div class="alert-error">Senha inválida.</div>', "Senha inválida.", "credentials_refused"),
        )
        for source, hint, reason in cases:
            driver = self.driver(BASE, source)
            driver.wait_for_element.return_value = Mock()
            with (
                self.subTest(hint=hint, reason=reason),
                patch("seleniumbase.Driver", return_value=driver),
                patch.object(
                    auth, "has", side_effect=lambda _d, selector, *a, **k: selector in ("#username", "#kc-login")
                ),
                patch.object(auth, "_fill_field", return_value=Mock()),
                patch.object(auth, "wait_for_step", return_value="login"),
                patch.object(auth, "page_hint", return_value=hint),
                patch.object(auth.time, "sleep"),
                self.assertRaises(LoginRejected) as raised,
            ):
                auth._browser_login("u", "p", "tjrj-eproc-1g", False)
            self.assertEqual(raised.exception.reason, reason)

    def test_panel_with_the_menu_link_is_the_panel(self):
        driver = self.driver(PANEL, PANEL_PAGE)
        with patch.object(auth, "has", side_effect=lambda _d, selector, *a: selector == auth.PANEL_READY):
            self.assertEqual(auth.wait_for_step(driver, timeout=2), "panel")

    def test_landing_with_the_menu_link_still_opens_the_panel(self):
        driver = self.driver(BASE + "controlador.php?acao=principal", f"<body>{MENU}</body>")
        with patch.object(auth, "has", return_value=False):
            self.assertEqual(auth.wait_for_step(driver, timeout=2), "home")


class A3LoginTests(unittest.TestCase):
    def test_update_password_answered_by_the_mtls_host_is_password_expired(self):
        login_page = SimpleNamespace(url="https://keycloak-eks.example.jus.br/realms/eproc/auth?x=1", text="")
        changed = Response(
            "https://keycloak-mtls.example.jus.br/realms/eproc/login-actions/required-action?execution=UPDATE_PASSWORD",
            200,
            [],
            KEYCLOAK_CHANGE_PAGE.encode(),
            certificate_sent=True,
        )
        session = Mock()
        session.cookies.jar = []
        with (
            patch.object(a3.mtls, "fetch", return_value=changed),
            self.assertRaises(LoginRejected) as raised,
        ):
            a3._keycloak_x509(session, login_page, "keycloak-mtls.example.jus.br", Mock())
        self.assertEqual(raised.exception.reason, "password_expired")
        session.post.assert_not_called()


class ServerErrorTests(unittest.TestCase):
    def test_the_tool_answers_password_expired_with_its_next_step(self):
        async def call(srv):
            async with Client(srv) as client:
                return await client.call_tool("eproc_list_intimacoes", {"portal": "tjrj-eproc-1g", "queue": "pending"})

        srv = server.create_server(["tjrj-eproc-1g"])
        with (
            patch.object(session_pool, "refusals", login_refusals.Memory()),
            patch.object(server.sessions, "_login", side_effect=auth.password_expired("tjrj-eproc-1g")) as login,
        ):
            result = asyncio.run(call(srv))
            again = asyncio.run(call(srv))
        server.sessions.close()
        text = result.content[0].text
        self.assertTrue(result.is_error)
        self.assertIn(
            "[password_expired] Eproc: tjrj-eproc-1g: eproc holds the login on its password change page", text
        )
        self.assertIn("senha expirada: o advogado precisa trocar no portal", text)
        self.assertIn("Depois da troca no portal", text)
        self.assertIn("retryable=false", text)
        self.assertTrue(again.is_error)
        self.assertIn("[password_expired]", again.content[0].text)
        login.assert_called_once()  # the pool never sends the expired password again on its own


if __name__ == "__main__":
    unittest.main()
