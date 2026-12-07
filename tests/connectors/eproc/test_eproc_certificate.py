import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from jurisync import portals
from jurisync.connectors.eproc import certificate
from jurisync.core.http import UnsafeUrlError
from jurisync.core.session_pool import LoginFailed, MissingLogin

LOGIN = "https://eproc-sso.trf4.jus.br/realms/eproc/protocol/openid-connect/auth?scope=openid&state=s"
BUTTON = "<button onclick=\"document.location.host = 'eproc-sso-certificado.trf4.jus.br';\"></button>"


class CertificateLoginTest(unittest.TestCase):
    def setUp(self):
        self.config = portals.eproc("trf4-2g")

    def test_certificate_url_keeps_the_login_page_and_swaps_the_host(self):
        url = certificate._certificate_url(BUTTON, LOGIN, self.config)
        self.assertEqual(url, LOGIN.replace("eproc-sso.", "eproc-sso-certificado."))
        with self.assertRaisesRegex(RuntimeError, "no certificate option"):
            certificate._certificate_url("<html></html>", LOGIN, self.config)

    def test_login_redirects_stay_on_the_portal_sso_and_broker(self):
        for url in (
            "https://eproc.trf4.jus.br/eproc2trf4/index.php",
            LOGIN,
            "https://eproc-sso-certificado.trf4.jus.br/realms/eproc",
            "https://sso.cloud.pje.jus.br/auth/realms/pje",
        ):
            certificate.require_login_url(self.config, url)
        for url in (
            "https://evil.example/collect",
            "https://eproc-sso.evil.example/x",
            "https://eproc-sso.trf4.jus.br.evil.example/x",
            "http://eproc.trf4.jus.br/eproc2trf4/",
        ):
            with self.subTest(url=url), self.assertRaises(UnsafeUrlError):
                certificate.require_login_url(self.config, url)

    def test_sso_host_is_a_whole_word_under_the_portals_own_court(self):
        accepted = {
            "trf4-2g": ("eproc-sso.trf4.jus.br", "eproc-sso-certificado.trf4.jus.br", "sso.trf4.jus.br"),
            # The TRF4 and TRF2 sections share their tribunal's SSO.
            "trf4-1g-sc": ("eproc-sso.trf4.jus.br", "eproc-sso-certificado.trf4.jus.br", "sso.jfsc.jus.br"),
            "trf4-1g-rs": ("eproc-sso.trf4.jus.br",),
            "trf4-1g-pr": ("eproc-sso-certificado.trf4.jus.br",),
            "trf2-1g-rj": ("sso.trf2.jus.br", "sso-eproc.jfrj.jus.br"),
            "tjsc-1g": ("cert-sso.tjsc.jus.br", "sso.tjsc.jus.br"),
            "tjsp-1g": ("certificado-sso.tjsp.jus.br",),
            "tjrs-1g": ("keycloak-eks.tjrs.jus.br", "sso.eproc.tjrs.jus.br"),
            "tnu": ("sso.cjf.jus.br", "eproc-sso.trf4.jus.br", "eproc-sso-certificado.trf4.jus.br"),
        }
        for portal, hosts in accepted.items():
            config = portals.eproc(portal)
            for host in (*hosts, config.host, certificate.BROKER_HOST):
                with self.subTest(portal=portal, host=host):
                    certificate.require_login_url(config, f"https://{host}/realms/eproc")
        rejected = (
            "processo.trf4.jus.br",  # "sso" as a substring only: the old check accepted it
            "www.processo.trf4.jus.br",
            "assessoria.trf4.jus.br",
            "eproc.sso.trf4.jus.br",  # the SSO word must be in the first label
            "cert-sso.tjsc.jus.br",  # another court's SSO
            "sso.tjsp.jus.br",
            "sso.jus.br",
            "sso.trf4.jus.br.evil.example",
            "sso.trf4.jus.com",
            "sso-trf4.jus.br",
            "trf4.jus.br",
            "",
        )
        for host in rejected:
            with self.subTest(host=host):
                self.assertFalse(certificate.is_sso_host(self.config, host))
                with self.assertRaises(UnsafeUrlError):
                    certificate.require_login_url(self.config, f"https://{host}/realms/eproc")

    def test_certificate_host_named_by_the_login_page_must_be_an_sso_host(self):
        button = BUTTON.replace("eproc-sso-certificado.trf4.jus.br", "processo.exemplo.jus.br")
        with self.assertRaises(UnsafeUrlError):
            certificate._certificate_url(button, LOGIN, self.config)

    def test_tjms_certificate_login_stays_on_its_keycloak_hosts(self):
        config = portals.eproc("tjms-eproc-1g")
        certificate.require_login_url(config, "https://certificado-sso-eproc.tjms.jus.br/realms/eproc/protocol/x")
        with self.assertRaises(UnsafeUrlError):
            certificate.require_login_url(config, "https://mtls.tjms.jus.br/priv/login_cert.php?state=example")

    def test_forms_are_read_with_their_hidden_fields(self):
        html = '<form id="kc-x509-login-info" action="/auth?a=1"><input name="login" value="x"><input></form>'
        action, fields = certificate._form(html, LOGIN, self.config, "kc-x509-login-info")
        self.assertEqual((action, fields), ("https://eproc-sso.trf4.jus.br/auth?a=1", {"login": "x"}))
        self.assertEqual(certificate._form(html, LOGIN, self.config, "other"), (None, {}))

    def test_local_certificate_and_otp_do_not_release_device(self):
        config = portals.eproc("tjmg-2g")
        page = SimpleNamespace(
            status_code=200,
            url=config.login_url,
            headers={},
            text='<form id="frmLogin"><input name="hdnAcao" type="hidden" value="login"></form>'
            '<input id="destino_v2_cert" value="externo_controlador.php?acao=login_cert">',
        )
        otp = SimpleNamespace(
            status_code=200,
            url=config.url("externo_controlador.php?acao=2fa_codigo"),
            headers={},
            text='<form id="frmLogin" action="index.php">'
            '<input id="txtAcessoCodigo" name="txtAcessoCodigo">'
            '<input name="hdnAcao" type="hidden" value="2fa_codigo">'
            '<input name="chkLiberarDispositivo" type="checkbox" value="1" checked>'
            '<input name="chkLiberarDispositivo" type="hidden" value="1">'
            '<button id="btnValidar" onclick="Submit(\'2fa_validar\')">Validar</button></form>',
        )
        panel = SimpleNamespace(
            status_code=200,
            url=config.url("controlador.php?acao=painel_adv_listar"),
            headers={},
            text='<form id="frmPainelAdvogado"></form>',
        )
        session = mock.Mock()
        session.get.return_value = page
        session.post.side_effect = [otp, panel]
        session.cookies.jar = [SimpleNamespace(name="PHPSESSID")]
        with (
            mock.patch.object(certificate, "client_certificate") as pem,
            mock.patch.object(certificate, "totp") as code,
        ):
            pem.return_value.__enter__.return_value = ("cert.pem", "key.pem")
            code.return_value.now.return_value = "123456"
            self.assertEqual(
                certificate._local_certificate_login(session, config, None, None, [], {}),
                (session, panel.text, panel.url),
            )
        self.assertEqual(session.post.call_count, 2)
        submitted = session.post.call_args_list[1].kwargs["data"]
        self.assertEqual(submitted, {"hdnAcao": "2fa_validar", "txtAcessoCodigo": "123456"})
        self.assertNotIn("chkLiberarDispositivo", submitted)

    def test_a_portal_opts_into_the_certificate_with_its_own_flag(self):
        a1 = {"PJE_A1_P12": "/a1.p12", "PJE_A1_PIN": "1234"}
        with mock.patch.dict("os.environ", {**a1, "TRF4_2G_CERT": "true"}, clear=True):
            self.assertTrue(self.config.uses_certificate())
        with mock.patch.dict("os.environ", {"PJE_A1_P12": "/a1.p12", "TRF4_2G_CERT": "true"}, clear=True):
            self.assertFalse(self.config.uses_certificate())  # the file without its PIN cannot log in
        with mock.patch.dict("os.environ", {"TRF4_2G_CERT": "true"}, clear=True):
            self.assertFalse(self.config.uses_certificate())
        with mock.patch.dict("os.environ", {"PJE_A1_P12": "/a1.p12"}, clear=True):
            self.assertFalse(self.config.uses_certificate())


PROFILE_PAGE = """
<script>function acaoLogar(id){
  document.getElementById('frmEscolherUsuario').action = 'controlador.php?acao=pessoa_usuario_logar&acao_origem=entrar_sso' + '&id_usuario=' + id + '';
}</script>
<form id="frmEscolherUsuario" action="controlador.php?acao=&acao_origem=entrar_sso" method="post">
<button id="tr0" onclick="acaoLogar('111');" data-descricao="GO051632 / ADVOGADO"><div>GO051632</div></button>
<button id="tr1" onclick="acaoLogar('222');" data-descricao="SP552571 / ADVOGADO"><div>SP552571</div></button>
<input type="hidden" name="lista_processos" value="">
</form>
"""
PANEL = "https://eproc1g.tjsp.jus.br/eproc/controlador.php?acao=painel_adv_listar&hash=x"
TJMG_LOGIN = """
<form id="frmLogin" action="index.php" method="post">
<input type="text" name="txtUsuario"><input type="password" name="pwdSenha">
<input type="button" value="Certificado Digital" onclick="SubmitCert()">
<input type="hidden" name="hdnAcao" value="login"></form>
<input type="hidden" id="destino_v2_cert" name="destino_v2_cert"
 value="https://eproc1g.tjmg.jus.br/eproc/externo_controlador.php?acao=login_cert">
"""
TJMG_CODE = """
<form id="frmLogin" action="index.php" method="post">
<input type="text" name="txtAcessoCodigo"><input type="checkbox" name="chkLiberarDispositivo" value="S">
<input type="hidden" name="hdnAcao" value="2fa_codigo"><input type="hidden" name="hdnStrTela" value="2fa_codigo">
</form>
"""


def page(url, text="", status=200):
    return mock.Mock(status_code=status, url=url, text=text, content=text.encode(), headers={})


class FakeSession:
    """Answers each request from a list of (method, url prefix, response) in order, and records the bodies."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.calls = []
        self.cookies = mock.Mock(jar=[mock.Mock()])
        self.cookies.jar[0].name = "PHPSESSID"

    def _answer(self, method, url, **options):
        self.calls.append((method, url, options.get("data"), options.get("cert")))
        expected_method, prefix, response = self.steps.pop(0)
        assert (method, url.startswith(prefix)) == (expected_method, True), (method, url)
        return response

    def get(self, url, **options):
        return self._answer("GET", url, **options)

    def post(self, url, **options):
        return self._answer("POST", url, **options)


class ProfileChoiceTest(unittest.TestCase):
    def setUp(self):
        self.config = portals.eproc("tjsp-1g")

    def test_profiles_are_read_from_the_selection_page(self):
        self.assertEqual(
            certificate.profiles(PROFILE_PAGE), [("111", "GO051632 / ADVOGADO"), ("222", "SP552571 / ADVOGADO")]
        )
        self.assertEqual(certificate.profiles("<html></html>"), [])

    def test_the_configured_profile_is_posted(self):
        session = FakeSession([("POST", "https://eproc1g.tjsp.jus.br/eproc/controlador.php", page(PANEL))])
        response = page("https://eproc1g.tjsp.jus.br/eproc/externo_controlador.php?acao=entrar_sso", PROFILE_PAGE)
        with mock.patch.dict("os.environ", {"TJSP_1G_USER_PROFILE": "sp552571"}, clear=True):
            self.assertEqual(certificate._choose_profile(session, self.config, response).url, PANEL)
        method, url, data, _ = session.calls[0]
        self.assertTrue(url.endswith("acao=pessoa_usuario_logar&acao_origem=entrar_sso&id_usuario=222"))
        self.assertEqual(data, {"lista_processos": ""})

    def test_several_lawyer_profiles_without_a_setting_stop_with_the_choices(self):
        response = page("https://eproc1g.tjsp.jus.br/eproc/externo_controlador.php?acao=entrar_sso", PROFILE_PAGE)
        with (
            mock.patch.dict("os.environ", {}, clear=True),
            self.assertRaisesRegex(certificate.LoginRejected, "GO051632 / ADVOGADO, SP552571.*TJSP_1G_USER_PROFILE"),
        ):
            certificate._choose_profile(FakeSession([]), self.config, response)

    def test_a_single_lawyer_profile_is_picked_without_a_setting(self):
        single = PROFILE_PAGE.replace('ADVOGADO"><div>SP552571', 'PERITO"><div>SP552571')
        session = FakeSession([("POST", "https://eproc1g.tjsp.jus.br/eproc/controlador.php", page(PANEL))])
        response = page("https://eproc1g.tjsp.jus.br/eproc/externo_controlador.php?acao=entrar_sso", single)
        with mock.patch.dict("os.environ", {}, clear=True):
            certificate._choose_profile(session, self.config, response)
        self.assertTrue(session.calls[0][1].endswith("id_usuario=111"))

    def test_tjpr_profiles_match_the_exact_oab_and_never_send_the_default_or_device_choice(self):
        config = portals.eproc("tjpr-1g")
        tjpr = (
            '<form id="frmEscolherUsuario" action="controlador.php?acao=&acao_origem=entrar_sso">'
            '<input type="hidden" name="lista_processos" value="">'
            '<input type="checkbox" name="usuarioPadrao" checked>'
            '<input type="hidden" name="chkLiberarDispositivo" value="1">'
            '<button onclick="acaoLogar(41);">ADVOGADO GO000123</button>'
            '<button onclick="acaoLogar(43);">ADVOGADO GO0001234</button>'
            '<button onclick="acaoLogar(42);">ADVOGADO TITULAR SP000456</button></form>'
        )
        landed = "https://eproc1g.tjpr.jus.br/eproc/externo_controlador.php?acao=entrar_sso"
        panel = "https://eproc1g.tjpr.jus.br/eproc/controlador.php?acao=painel_adv_listar"
        with (
            mock.patch.dict("os.environ", {}, clear=True),
            self.assertRaisesRegex(certificate.LoginRejected, "TJPR_1G_USER_PROFILE"),
        ):
            certificate._choose_profile(FakeSession([]), config, page(landed, tjpr))
        session = FakeSession([("POST", "https://eproc1g.tjpr.jus.br/eproc/controlador.php", page(panel))])
        with mock.patch.dict("os.environ", {"TJPR_1G_USER_PROFILE": "GO123"}, clear=True):
            certificate._choose_profile(session, config, page(landed, tjpr))
        _, url, data, _ = session.calls[0]
        self.assertTrue(url.endswith("acao=pessoa_usuario_logar&id_usuario=41"), url)
        self.assertEqual(data, {"lista_processos": ""})

    def test_a_page_without_the_selection_is_returned_as_is(self):
        response = page(PANEL, "<html></html>")
        self.assertIs(certificate._choose_profile(FakeSession([]), self.config, response), response)


class LoginFlowTest(unittest.TestCase):
    def run_login(self, portal, steps, env):
        session = FakeSession(steps)
        environ = {"PJE_A1_PIN": "pin", **env}
        with (
            mock.patch.dict("os.environ", environ, clear=True),
            mock.patch.object(certificate, "portal_totp_account", return_value={"secret": "JBSWY3DPEHPK3PXP"}),
            mock.patch("jurisync.core.totp.fresh_code", return_value="123456"),
            mock.patch.object(certificate, "load_configured", return_value=("key", "cert", [])),
            mock.patch.object(certificate, "client_certificate") as pem,
        ):
            pem.return_value.__enter__.return_value = "/tmp/a1.pem"
            result = certificate.cert_login(portal, session=session)
        return session, result

    def test_classic_login_posts_the_form_to_login_cert_then_the_code(self):
        panel = "https://eproc1g.tjmg.jus.br/eproc/controlador.php?acao=painel_adv_listar&hash=x"
        session, result = self.run_login(
            "tjmg-1g",
            [
                ("GET", "https://eproc1g.tjmg.jus.br/eproc/", page("https://eproc1g.tjmg.jus.br/eproc/", TJMG_LOGIN)),
                (
                    "POST",
                    "https://eproc1g.tjmg.jus.br/eproc/externo_controlador.php?acao=login_cert",
                    page("https://eproc1g.tjmg.jus.br/eproc/index.php?acao=principal", TJMG_CODE),
                ),
                ("POST", "https://eproc1g.tjmg.jus.br/eproc/index.php", page(panel)),
            ],
            {},
        )
        self.assertEqual(result[2], panel)
        _, _, login_data, login_cert = session.calls[1]
        self.assertEqual(login_data, {"txtUsuario": "", "pwdSenha": "", "hdnAcao": "login"})
        self.assertEqual(login_cert, "/tmp/a1.pem")
        _, _, code_data, code_cert = session.calls[2]
        self.assertEqual(
            code_data, {"txtAcessoCodigo": "123456", "hdnAcao": "2fa_validar", "hdnStrTela": "2fa_codigo"}
        )  # the unchecked "trust this device" box is not sent
        self.assertIsNone(code_cert)

    def test_a_refused_classic_certificate_is_a_rejection(self):
        config = portals.eproc("tjmg-1g")
        target = config.url("externo_controlador.php?acao=login_cert")
        for error, detail in (
            ("erro_certificado", "erro=erro_certificado"),
            ("valor-ficticio", "erro parameter in redirect"),
        ):
            with self.subTest(error=error):
                with self.assertRaises(certificate.LoginRejected) as raised:
                    self.run_login(
                        config.key,
                        [
                            ("GET", config.login_url, page(config.login_url, TJMG_LOGIN)),
                            ("POST", target, page(config.url(f"index.php?erro={error}&token=token-ficticio"))),
                        ],
                        {},
                    )
                self.assertEqual(raised.exception.reason, "certificate_refused")
                self.assertEqual(
                    str(raised.exception),
                    f"{config.key}: eproc did not accept the A1 certificate at the classic login ({detail})",
                )

    def test_a_cpf_the_portal_does_not_know_is_not_a_certificate_refusal(self):
        # TJBA, 26/11/2026: the certificate is accepted and the portal offers the lawyer's registration; the notice
        # sits in UTF-8 in a hidden textarea of a page read as Latin-1
        base = "https://eproc1g.tjba.jus.br/eproc/"
        body = (
            '<textarea id="txaInfraMsg" style="display:none">Não foi localizado usuário com este CPF (000).</textarea>'
        )
        notice = page(base + "externo_controlador.php?acao=principal", body.encode().decode("iso-8859-1"))
        notice.content = body.encode()
        with self.assertRaisesRegex(certificate.LoginRejected, "no user for this certificate's CPF") as raised:
            self.run_login(
                "tjba-eproc-1g",
                [
                    ("GET", base, page(base, TJMG_LOGIN.replace("tjmg", "tjba"))),
                    (
                        "POST",
                        base + "externo_controlador.php?acao=login_cert",
                        notice,
                    ),
                ],
                {},
            )
        self.assertEqual(raised.exception.reason, "not_registered")

    def test_keycloak_that_asks_the_code_right_after_the_certificate(self):
        login = "https://sso.tjpr.jus.br/auth/realms/eproc/protocol/openid-connect/auth?client_id=eproc1g"
        button = "<button onclick=\"document.location.host = 'certificado-sso.tjpr.jus.br';\"></button>"
        otp_form = '<form id="kc-otp-login-form" action="https://sso.tjpr.jus.br/auth/realms/eproc/login-actions/authenticate?s=1"></form>'
        panel = "https://eproc1g.tjpr.jus.br/eproc/controlador.php?acao=painel_adv_listar&hash=x"
        session, result = self.run_login(
            "tjpr-1g",
            [
                ("GET", "https://eproc1g.tjpr.jus.br/eproc/", page(login, button)),
                (
                    "GET",
                    "https://certificado-sso.tjpr.jus.br/",
                    page(login.replace("sso.", "certificado-sso."), otp_form),
                ),
                ("POST", "https://sso.tjpr.jus.br/auth/realms/eproc/login-actions/authenticate", page(panel)),
            ],
            {},
        )
        self.assertEqual(result[2], panel)
        self.assertEqual(session.calls[2][2], {"otp": "123456", "login": "Sign In"})

    def test_tjsc_starts_at_the_sso_entry_and_ignores_the_classic_form(self):
        sso = "https://sso.tjsc.jus.br/realms/eproc/protocol/openid-connect/auth?client_id=eproc-tjsc-2g"
        button = "<button onclick=\"document.location.host = 'cert-sso.tjsc.jus.br';\"></button>"
        otp_form = '<form id="kc-otp-login-form" action="https://sso.tjsc.jus.br/realms/eproc/login-actions/authenticate?s=1"></form>'
        panel = "https://eproc2g.tjsc.jus.br/eproc/controlador.php?acao=painel_adv_listar&hash=x"
        session, result = self.run_login(
            "tjsc-2g",
            [
                ("GET", "https://eproc2g.tjsc.jus.br/eproc/externo_controlador.php?acao=SSO/login", page(sso, button)),
                ("GET", "https://cert-sso.tjsc.jus.br/", page(sso.replace("sso.", "cert-sso."), otp_form)),
                ("POST", "https://sso.tjsc.jus.br/realms/eproc/login-actions/authenticate", page(panel)),
            ],
            {},
        )
        self.assertEqual(result[2], panel)
        self.assertEqual(
            session.calls[0][1], "https://eproc2g.tjsc.jus.br/eproc/externo_controlador.php?acao=SSO/login"
        )
        self.assertEqual(session.calls[2][2], {"otp": "123456", "login": "Sign In"})

    def test_tjsc_never_takes_the_classic_login_cert_form(self):
        for portal in ("tjsc-1g", "tjsc-2g"):
            config = portals.eproc(portal)
            self.assertIsNone(certificate._classic_certificate_url(page(config.login_url, TJMG_LOGIN), config))

    def test_trf4_starts_at_sso_and_ignores_the_classic_certificate_form(self):
        login = "https://eproc-sso.exemplo.jus.br/realms/eproc/protocol/openid-connect/auth?state=ficticio"
        button = BUTTON.replace("trf4.jus.br", "exemplo.jus.br")
        classic = TJMG_LOGIN.replace(
            "https://eproc1g.tjmg.jus.br/eproc/externo_controlador.php", "externo_controlador.php"
        )
        for portal in ("trf4-1g-sc", "trf4-1g-rs", "trf4-1g-pr", "trf4-2g"):
            with self.subTest(portal=portal):
                config = replace(portals.eproc(portal), host="eproc.exemplo.jus.br")
                entry = config.url(certificate.SSO_ENTRY)
                stale_page = page(entry, classic)
                sso_page = page(login, button)
                session = FakeSession([("GET", entry, stale_page), ("GET", config.login_url, sso_page)])
                self.assertIs(certificate._login_page(session, config), sso_page)
                self.assertIsNone(certificate._classic_certificate_url(stale_page, config))

    def test_tjmg_second_instance_dispatches_to_the_local_certificate_form(self):
        session = object()
        with (
            mock.patch.object(certificate, "portal_totp_account", return_value={}),
            mock.patch.object(certificate, "load_configured", return_value=(None, None, [])),
            mock.patch.object(certificate, "_local_certificate_login", return_value="authenticated") as local,
        ):
            self.assertEqual(certificate.cert_login("tjmg-2g", pin="example", session=session), "authenticated")
        self.assertEqual(local.call_args.args[1].key, "tjmg-2g")


class TjacTests(unittest.TestCase):
    """TJAC: Keycloak SSO on sso.tjac.jus.br, certificate on certificado-sso.tjac.jus.br, one 2FA profile for 1G and 2G."""

    def test_both_instances_are_registered_and_share_the_authenticator_profile(self):
        for key, host in (("tjac-1g", "eproc1g.tjac.jus.br"), ("tjac-2g", "eproc2g.tjac.jus.br")):
            config = portals.eproc(key)
            self.assertEqual((config.host, config.root, config.justice, config.region), (host, "/eproc/", "8", "01"))
            with mock.patch.dict("os.environ", {"TJAC_EPROC_2FA_QR": "/qr.jpg"}, clear=True):
                self.assertEqual(config.env("2FA_QR"), "/qr.jpg")
        self.assertEqual(portals.for_process("0000001-00.2025.8.01.0001")[0].tribunal, "TJAC")

    def test_its_sso_hosts_are_accepted_and_another_courts_are_not(self):
        config = portals.eproc("tjac-1g")
        for host in ("sso.tjac.jus.br", "certificado-sso.tjac.jus.br"):
            certificate.require_login_url(config, f"https://{host}/realms/eproc/protocol/openid-connect/auth")
        with self.assertRaises(UnsafeUrlError):
            certificate.require_login_url(config, "https://certificado-sso.tjal.jus.br/realms/eproc")

    def test_the_panel_url_the_sso_returns_without_the_application_root_is_put_back_under_it(self):
        config = portals.eproc("tjac-1g")
        landed = "https://eproc1g.tjac.jus.br/controlador.php?acao=painel_adv_listar&hash=x"
        self.assertEqual(
            certificate.rooted(config, landed),
            "https://eproc1g.tjac.jus.br/eproc/controlador.php?acao=painel_adv_listar&hash=x",
        )
        already = "https://eproc1g.tjac.jus.br/eproc/controlador.php?acao=painel_adv_listar"
        self.assertEqual(certificate.rooted(config, already), already)
        other = "https://elsewhere.example/controlador.php"
        self.assertEqual(certificate.rooted(config, other), other)


# TJAL (30/11/2026): the Keycloak certificate button is a link to the realm's identity-provider broker, which sends to
# the mutual-TLS realm on certificado-sso.tjal.jus.br.
TJAL_SSO = "https://sso.tjal.jus.br/realms/eproc/protocol/openid-connect/auth?client_id=cnj.jus.br&state=s"
TJAL_BUTTON = (
    '<button type="button" name="loginCertificate" id="kc-login-certificate" '
    "onclick=\"window.location.href='/realms/eproc/broker/certificado/login?client_id=cnj.jus.br&amp;tab_id=t"
    "&amp;session_code=c';\">Certificado Digital</button>"
    '<button id="kc-login-google" onclick="window.location.href=\'/realms/eproc/broker/google/login?x=1\';">G</button>'
)
TJAL_BROKER = (
    "https://sso.tjal.jus.br/realms/eproc/broker/certificado/login?client_id=cnj.jus.br&tab_id=t&session_code=c"
)


class TjalTests(unittest.TestCase):
    """TJAL: Keycloak on sso.tjal.jus.br whose certificate button goes through the broker to certificado-sso.tjal."""

    def test_the_first_instance_is_wired_and_reads_the_shared_authenticator_profile(self):
        config = portals.eproc("tjal-eproc-1g")
        self.assertEqual(
            (config.host, config.root, config.justice, config.region), ("eproc1g.tjal.jus.br", "/eproc/", "8", "02")
        )
        self.assertEqual(config.env_name("2FA_QR"), "TJAL_EPROC_1G_2FA_QR")
        with mock.patch.dict("os.environ", {"TJAL_EPROC_2FA_QR": "/qr.jpg"}, clear=True):
            self.assertEqual(config.env("2FA_QR"), "/qr.jpg")
        self.assertIn("TJAL_EPROC_1G_2FA_QR", config.variable_names("TJAL_EPROC_2FA_QR").split("|"))

    def test_the_certificate_button_is_the_broker_link_on_the_sso_host(self):
        config = portals.eproc("tjal-eproc-1g")
        self.assertEqual(certificate._certificate_url(TJAL_BUTTON, TJAL_SSO, config), TJAL_BROKER)
        self.assertTrue(certificate._has_certificate_option(TJAL_BUTTON, TJAL_SSO, config))
        certificate.require_login_url(config, "https://certificado-sso.tjal.jus.br/realms/certificado/protocol/x")
        foreign = TJAL_BUTTON.replace("'/realms/eproc/broker", "'https://evil.example/realms/eproc/broker")
        with self.assertRaises(UnsafeUrlError):
            certificate._certificate_url(foreign, TJAL_SSO, config)
        google_only = (
            '<button id="kc-login-google" onclick="window.location.href=\'/realms/eproc/broker/google/login\';">'
        )
        self.assertFalse(certificate._has_certificate_option(google_only, TJAL_SSO, config))

    def test_login_follows_the_broker_with_the_certificate_then_answers_the_code(self):
        x509 = (
            '<form id="kc-x509-login-info" action="https://certificado-sso.tjal.jus.br/realms/certificado/'
            'login-actions/authenticate?s=1"><input type="submit" name="login" value="Continuar"></form>'
        )
        otp = (
            '<form id="kc-otp-login-form" action="https://sso.tjal.jus.br/realms/eproc/login-actions/authenticate?s=2">'
            '<input name="otp"></form>'
        )
        panel = "https://eproc1g.tjal.jus.br/controlador.php?acao=painel_adv_listar&hash=x"
        session, result = LoginFlowTest.run_login(
            self,
            "tjal-eproc-1g",
            [
                ("GET", "https://eproc1g.tjal.jus.br/eproc/", page(TJAL_SSO, TJAL_BUTTON)),
                ("GET", TJAL_BROKER, page("https://certificado-sso.tjal.jus.br/realms/certificado/x", x509)),
                ("POST", "https://certificado-sso.tjal.jus.br/realms/certificado/login-actions", page(TJAL_SSO, otp)),
                ("POST", "https://sso.tjal.jus.br/realms/eproc/login-actions/authenticate", page(panel)),
            ],
            {},
        )
        self.assertEqual(session.calls[1][3], "/tmp/a1.pem")  # the certificate goes with the broker request
        self.assertEqual(session.calls[3][2], {"otp": "123456", "login": "Sign In"})
        self.assertEqual(result[2], "https://eproc1g.tjal.jus.br/eproc/controlador.php?acao=painel_adv_listar&hash=x")

    def test_a_gateway_error_during_the_login_is_the_portal_down(self):
        # 30/11/2026 (JURI-36): the PDPJ answered HTTP 502 ("Entrar em PDPJ") and the login was reported as unexpected.
        x509 = (
            '<form id="kc-x509-login-info" action="https://certificado-sso.tjal.jus.br/realms/certificado/'
            'login-actions/authenticate?s=1"><input type="submit" name="login" value="Continuar"></form>'
        )
        otp = (
            '<form id="kc-otp-login-form" action="https://sso.tjal.jus.br/realms/eproc/login-actions/authenticate?s=2">'
            '<input name="otp"></form>'
        )
        entry = ("GET", "https://eproc1g.tjal.jus.br/eproc/", page(TJAL_SSO, TJAL_BUTTON))
        certificate_host = "https://certificado-sso.tjal.jus.br/realms/certificado/"
        down = "<html><head><title>Entrar em PDPJ</title></head></html>"
        for status in (502, 503, 504):
            flows = {
                "at the certificate": [entry, ("GET", TJAL_BROKER, page(TJAL_SSO, down, status))],
                "after the code": [
                    entry,
                    ("GET", TJAL_BROKER, page(certificate_host + "x", x509)),
                    ("POST", certificate_host + "login-actions", page(TJAL_SSO, otp)),
                    ("POST", "https://sso.tjal.jus.br/realms/eproc/login-actions/authenticate", page(TJAL_SSO, down, status)),
                ],
            }  # fmt: skip
            for where, steps in flows.items():
                with self.subTest(status=status, where=where), self.assertRaises(certificate.LoginFailed) as raised:
                    LoginFlowTest.run_login(self, "tjal-eproc-1g", steps, {})
                self.assertNotIsInstance(raised.exception, certificate.LoginRejected)
                self.assertEqual(raised.exception.reason, "portal_unavailable")

    def test_tjms_first_instance_now_takes_the_keycloak_flow(self):
        self.assertNotIn("tjms-eproc-1g", certificate.LOCAL_CERTIFICATE)
        sso = "https://sso-eproc.tjms.jus.br/realms/eproc/protocol/openid-connect/auth?client_id=cnj.jus.br"
        button = "<button onclick=\"document.location.host = 'certificado-sso-eproc.tjms.jus.br';\"></button>"
        self.assertTrue(
            certificate._certificate_url(button, sso, portals.eproc("tjms-eproc-1g")).startswith(
                "https://certificado-sso-eproc.tjms.jus.br/realms/eproc/"
            )
        )


# TJTO (16/11/2026): the page's certificate address stays on the portal, which answers 302 to a separate mTLS host.
TJTO_ROOT = "https://eproc1.tjto.jus.br/eprocV2_prod_1grau/"
TJTO_MTLS = "https://mtls.tjto.jus.br/eprocV2_prod_1grau/"
TJTO_LOGIN = TJMG_LOGIN.replace("https://eproc1g.tjmg.jus.br/eproc/", TJTO_ROOT)


def redirect(url, location):
    response = page(url, status=302)
    response.headers = {"Location": location}
    return response


class TjtoCertificateHostTest(unittest.TestCase):
    def test_mtls_host_is_bound_to_the_portal_root_login_pages(self):
        config = portals.eproc("tjto-1g")
        for url in (
            TJTO_MTLS + "externo_controlador.php?acao=login_cert&host=eproc1.tjto.jus.br",
            TJTO_MTLS + "priv/login_cert.php",
        ):
            certificate.require_login_url(config, url)
        for url in (
            TJTO_MTLS.replace("https:", "http:") + "priv/login_cert.php",
            TJTO_MTLS + "controlador.php?acao=painel_adv_listar",
            "https://mtls.tjto.jus.br/eprocV2_prod_2grau/priv/login_cert.php",  # the other instance's root
            "https://mtls.tjto.jus.br/priv/login_cert.php",
        ):
            with self.subTest(url=url), self.assertRaises(UnsafeUrlError):
                certificate.require_login_url(config, url)
        for other in ("tjmg-1g", "trf4-2g"):
            with self.subTest(portal=other), self.assertRaises(UnsafeUrlError):
                certificate.require_login_url(portals.eproc(other), TJTO_MTLS + "priv/login_cert.php")

    def test_classic_login_follows_the_mtls_host_with_the_certificate(self):
        panel = TJTO_ROOT + "controlador.php?acao=painel_adv_listar&hash=x"
        session, result = LoginFlowTest.run_login(
            LoginFlowTest(),
            "tjto-1g",
            [
                ("GET", TJTO_ROOT, page(TJTO_ROOT, TJTO_LOGIN)),
                (
                    "POST",
                    TJTO_ROOT + "externo_controlador.php?acao=login_cert",
                    redirect(
                        TJTO_ROOT + "externo_controlador.php?acao=login_cert",
                        TJTO_MTLS + "externo_controlador.php?acao=login_cert&host=eproc1.tjto.jus.br",
                    ),
                ),
                (
                    "GET",
                    TJTO_MTLS + "externo_controlador.php",
                    redirect(TJTO_MTLS + "externo_controlador.php", TJTO_MTLS + "priv/login_cert.php"),
                ),
                (
                    "GET",
                    TJTO_MTLS + "priv/login_cert.php",
                    redirect(TJTO_MTLS + "priv/login_cert.php", TJTO_ROOT + "index.php?acao=principal"),
                ),
                ("GET", TJTO_ROOT + "index.php", page(TJTO_ROOT + "index.php?acao=principal", TJMG_CODE)),
                ("POST", TJTO_ROOT + "index.php", page(panel)),
            ],
            {},
        )
        self.assertEqual(result[2], panel)
        self.assertEqual([call[3] for call in session.calls[1:4]], ["/tmp/a1.pem"] * 3)
        self.assertIsNone(session.calls[5][3])

    def test_mtls_404_stops_the_login_as_portal_unavailable(self):
        for portal in ("tjto-1g", "tjto-2g"):
            config = portals.eproc(portal)
            entry = config.url("externo_controlador.php?acao=login_cert")
            mtls = f"https://mtls.tjto.jus.br{config.root}externo_controlador.php?acao=login_cert&host={config.host}"
            steps = [
                ("GET", config.login_url, page(config.login_url, TJTO_LOGIN.replace(TJTO_ROOT, config.login_url))),
                ("POST", entry, redirect(entry, mtls)),
                ("GET", mtls, page(mtls, TJMG_CODE, status=404)),
            ]
            with self.subTest(portal=portal):
                with self.assertRaisesRegex(LoginFailed, "returned HTTP 404") as raised:
                    LoginFlowTest.run_login(LoginFlowTest(), portal, steps, {})
                self.assertEqual(raised.exception.reason, "portal_unavailable")
                self.assertNotIsInstance(raised.exception, certificate.LoginRejected)

    def test_unpublished_mtls_host_is_reported_plainly(self):
        from curl_cffi.requests.exceptions import DNSError

        class Unresolved(FakeSession):
            def get(self, url, **options):
                if url.startswith(TJTO_MTLS):
                    raise DNSError("Failed to perform, curl: (6) Could not resolve host: mtls.tjto.jus.br")
                return super().get(url, **options)

        steps = [
            ("GET", TJTO_ROOT, page(TJTO_ROOT, TJTO_LOGIN)),
            (
                "POST",
                TJTO_ROOT + "externo_controlador.php?acao=login_cert",
                redirect(
                    TJTO_ROOT + "externo_controlador.php?acao=login_cert",
                    TJTO_MTLS + "externo_controlador.php?acao=login_cert&host=eproc1.tjto.jus.br",
                ),
            ),
        ]
        with (
            mock.patch.object(certificate.requests, "Session", return_value=Unresolved(steps)),
            mock.patch.dict("os.environ", {"PJE_A1_PIN": "pin"}, clear=True),
            mock.patch.object(certificate, "portal_totp_account", return_value={}),
            mock.patch.object(certificate, "load_configured", return_value=("key", "cert", [])),
            mock.patch.object(certificate, "client_certificate") as pem,
            self.assertRaisesRegex(RuntimeError, "mtls.tjto.jus.br does not resolve"),
        ):
            pem.return_value.__enter__.return_value = "/tmp/a1.pem"
            certificate.cert_login("tjto-1g")


# TRF6 (19/11/2026): the eproc entry answers HTTP clients with an F5 JavaScript challenge; the SSO hosts do not.
TRF6_SSO = "https://sso-eproc.trf6.jus.br/realms/eproc/protocol/openid-connect/auth?client_id=eproc1g&state=s"
TRF6_BUTTON = (
    '<button id="kc-login-certificate" onclick="document.location.host = \'certificado-sso-eproc.trf6.jus.br\';">'
    "Certificado Digital</button>"
)
TRF6_X509 = (
    '<form id="kc-x509-login-info" action="https://sso-eproc.trf6.jus.br/realms/eproc/login-actions/authenticate?s=1">'
    '<input type="submit" name="login" value="Continuar"></form>'
)
TRF6_OTP = (
    '<form id="kc-otp-login-form" action="https://sso-eproc.trf6.jus.br/realms/eproc/login-actions/authenticate?s=2">'
    '<input name="otp"><input type="checkbox" name="saveDevice" checked><input type="submit" name="login"></form>'
)
TRF6_PANEL = "https://eproc1g.trf6.jus.br/eproc/controlador.php?acao=painel_adv_listar&hash=x"
CHALLENGE = '<script>window["bobcmn"]="1"</script>'


class FakeDriver:
    def __init__(self, sources, url=TRF6_SSO, cookies=None):
        self.sources = list(sources)
        self.url = url
        self.cookies = cookies or []
        self.opened = []
        self.quit_called = False

    @property
    def page_source(self):
        return self.sources.pop(0) if len(self.sources) > 1 else self.sources[0]

    def get(self, url):
        self.opened.append(url)

    def get_current_url(self):
        return self.url

    def execute_cdp_cmd(self, command, params):
        assert command == "Network.getAllCookies"
        return {"cookies": self.cookies}

    def quit(self):
        self.quit_called = True


class Trf6BrowserEntryTest(unittest.TestCase):
    def setUp(self):
        self.config = portals.eproc("trf6-1g")

    def browse(self, driver):
        from curl_cffi import requests

        session = requests.Session()
        module = SimpleNamespace(Driver=lambda **options: driver)
        with mock.patch.dict("sys.modules", {"seleniumbase": module}), mock.patch.object(certificate.time, "sleep"):
            return session, certificate._browser_login_page(session, self.config)

    def test_the_browser_waits_past_the_challenge_and_hands_every_cookie_over(self):
        cookies = [
            {"name": "TS6b115ce5029", "value": "bot", "domain": "eproc1g.trf6.jus.br", "path": "/", "expires": -1,
             "session": True},
            {"name": "AUTH_SESSION_ID", "value": "kc", "domain": "sso-eproc.trf6.jus.br", "path": "/",
             "expires": 4102444800.5, "session": False},
        ]  # fmt: skip
        driver = FakeDriver([CHALLENGE, TRF6_BUTTON], cookies=cookies)
        session, result = self.browse(driver)
        self.assertEqual(driver.opened, [self.config.login_url])
        self.assertTrue(driver.quit_called)
        self.assertEqual((result.url, result.text), (TRF6_SSO, TRF6_BUTTON))
        jar = {cookie.name: cookie for cookie in session.cookies.jar}
        self.assertEqual(
            {name: cookie.value for name, cookie in jar.items()}, {"TS6b115ce5029": "bot", "AUTH_SESSION_ID": "kc"}
        )
        self.assertIsNone(jar["TS6b115ce5029"].expires)  # a browser-session cookie stays a session cookie
        self.assertEqual(jar["AUTH_SESSION_ID"].expires, 4102444800)
        target = certificate._certificate_url(result.text, result.url, self.config)
        self.assertTrue(target.startswith("https://certificado-sso-eproc.trf6.jus.br/realms/eproc/"), target)

    def test_a_challenge_that_never_clears_stops_as_captcha_and_closes_the_browser(self):
        driver = FakeDriver([CHALLENGE])
        with (
            mock.patch.object(certificate, "BROWSER_ENTRY_TIMEOUT", -1),
            self.assertRaisesRegex(LoginFailed, "did not open in the browser: the portal's bot challenge") as caught,
        ):
            self.browse(driver)
        self.assertEqual(caught.exception.reason, "captcha")
        self.assertIn("https://sso-eproc.trf6.jus.br/realms/eproc/protocol/openid-connect/auth", str(caught.exception))
        self.assertNotIn("state=", str(caught.exception))  # the address shape only
        self.assertTrue(driver.quit_called)

    def test_the_f5_refusal_stops_at_once_without_another_entry(self):
        refused = "<html><title>Request Rejected</title>The requested URL was rejected. Your support ID is: 1</html>"
        driver = FakeDriver([refused])
        with self.assertRaisesRegex(LoginFailed, "refused the browser at its bot check") as caught:
            self.browse(driver)
        self.assertEqual((caught.exception.reason, driver.opened), ("captcha", [self.config.login_url]))
        self.assertTrue(driver.quit_called)

    def test_the_challenge_page_support_id_is_not_a_refusal(self):
        challenge = CHALLENGE + "<noscript>Please enable JavaScript. Your support ID is: 1.</noscript>"
        driver = FakeDriver([challenge, TRF6_BUTTON])
        self.assertEqual(self.browse(driver)[1].text, TRF6_BUTTON)

    def test_a_page_without_challenge_nor_certificate_goes_to_the_sso_entry_once(self):
        home = "<html><title>eproc</title><input id='txtUsuario'></html>"
        driver = FakeDriver([home, home, TRF6_BUTTON])
        with mock.patch.object(certificate, "BROWSER_SETTLE", 0):
            _, result = self.browse(driver)
        self.assertEqual(driver.opened, [self.config.login_url, self.config.url(certificate.SSO_ENTRY)])
        self.assertEqual(result.text, TRF6_BUTTON)
        stuck = FakeDriver([home])
        with (
            mock.patch.object(certificate, "BROWSER_SETTLE", 0),
            mock.patch.object(certificate, "BROWSER_ENTRY_TIMEOUT", 0.01),
            self.assertRaisesRegex(LoginFailed, "answered no login page") as caught,
        ):
            self.browse(stuck)
        self.assertEqual((caught.exception.reason, len(stuck.opened)), ("portal_unavailable", 2))

    def test_the_home_still_carrying_the_challenge_script_goes_to_the_sso_entry(self):
        home = '<script src="/TSPD/08f?type=9"></script><form id="frmLogin" action="index.php"></form>'
        driver = FakeDriver([home, home, TRF6_BUTTON])
        with mock.patch.object(certificate, "BROWSER_SETTLE", 0):
            _, result = self.browse(driver)
        self.assertEqual(driver.opened, [self.config.login_url, self.config.url(certificate.SSO_ENTRY)])
        self.assertEqual(result.text, TRF6_BUTTON)

    def test_an_entry_that_does_not_load_is_portal_unavailable(self):
        driver = FakeDriver([""])
        driver.get = mock.Mock(side_effect=TimeoutError("page load"))
        with self.assertRaisesRegex(LoginFailed, "entry did not load in the browser") as caught:
            self.browse(driver)
        self.assertEqual(caught.exception.reason, "portal_unavailable")
        self.assertTrue(driver.quit_called)

    def test_a_browser_sent_off_the_court_hands_nothing_over(self):
        driver = FakeDriver([TRF6_BUTTON], url="https://sso-eproc.trf6.example/realms/eproc")
        with self.assertRaises(UnsafeUrlError):
            self.browse(driver)
        self.assertTrue(driver.quit_called)

    def test_certificate_continue_and_code_go_over_http_without_releasing_the_device(self):
        authenticate = "https://sso-eproc.trf6.jus.br/realms/eproc/login-actions/authenticate"
        session = FakeSession(
            [
                ("GET", "https://certificado-sso-eproc.trf6.jus.br/realms/eproc/", page(TRF6_SSO, TRF6_X509)),
                ("POST", authenticate + "?s=1", page(TRF6_SSO, TRF6_OTP)),
                ("POST", authenticate + "?s=2", page(TRF6_PANEL)),
            ]
        )
        entry = mock.Mock(return_value=page(TRF6_SSO, TRF6_BUTTON))
        with (
            mock.patch.dict("os.environ", {"PJE_A1_PIN": "pin"}, clear=True),
            mock.patch.object(certificate, "_browser_login_page", entry),
            mock.patch.object(certificate, "_login_page", side_effect=AssertionError("no HTTP entry")),
            mock.patch.object(certificate, "portal_totp_account", return_value={"secret": "JBSWY3DPEHPK3PXP"}),
            mock.patch("jurisync.core.totp.fresh_code", return_value="123456"),
            mock.patch.object(certificate, "load_configured", return_value=("key", "cert", [])),
            mock.patch.object(certificate, "client_certificate") as pem,
        ):
            pem.return_value.__enter__.return_value = "/tmp/a1.pem"
            result = certificate.cert_login("trf6-1g", session=session)
        entry.assert_called_once_with(session, self.config)
        self.assertEqual(result[2], TRF6_PANEL)
        self.assertEqual(session.calls[0][3], "/tmp/a1.pem")  # only the certificate host gets the A1
        self.assertIsNone(session.calls[2][3])
        self.assertEqual(session.calls[2][2], {"otp": "123456", "login": "Sign In"})  # never saveDevice


class TjseTests(unittest.TestCase):
    """TJSE: PDPJ broker to TJSE's Keycloak (sso-cloud.tjse.jus.br), certificate on port 8443 of that host."""

    LOGIN = "https://sso-cloud.tjse.jus.br/realms/eproc/protocol/openid-connect/auth?client_id=cnj.jus.br&state=s"
    BUTTON = "<button onclick=\"document.location.host = 'sso-cloud.tjse.jus.br:8443';\"></button>"

    def test_both_instances_are_registered(self):
        for key, host in (("tjse-1g", "eproc1g.tjse.jus.br"), ("tjse-2g", "eproc2g.tjse.jus.br")):
            config = portals.eproc(key)
            self.assertEqual((config.host, config.root, config.justice, config.region), (host, "/eproc/", "8", "25"))
            self.assertEqual(config.auth, "certificate_totp")
        self.assertEqual(portals.for_process("0000001-00.2025.8.25.0001")[0].tribunal, "TJSE")

    def test_certificate_button_keeps_the_host_and_moves_to_its_port(self):
        config = portals.eproc("tjse-1g")
        url = certificate._certificate_url(self.BUTTON, self.LOGIN, config)
        self.assertEqual(url, self.LOGIN.replace("sso-cloud.tjse.jus.br", "sso-cloud.tjse.jus.br:8443"))

    def test_the_extra_port_is_only_tjses_and_only_on_its_sso(self):
        certificate.require_login_url(portals.eproc("tjse-2g"), "https://sso-cloud.tjse.jus.br:8443/realms/eproc")
        refused = (
            (portals.eproc("tjse-1g"), "https://eproc1g.tjse.jus.br:8443/eproc/"),
            (portals.eproc("tjse-1g"), "https://sso-cloud.tjse.jus.br:8444/realms/eproc"),
            (portals.eproc("tjac-1g"), "https://sso.tjac.jus.br:8443/realms/eproc"),
        )
        for config, url in refused:
            with self.subTest(url=url), self.assertRaises(UnsafeUrlError):
                certificate.require_login_url(config, url)

    def run_without_authenticator(self, steps):
        """The login with no authenticator configured: reading it raises, as ``configured_account`` does."""
        session = FakeSession(steps)
        missing = MissingLogin("The portal asks for a TOTP code: set TJSE_1G_2FA_DATA")
        with (
            mock.patch.dict("os.environ", {"PJE_A1_PIN": "pin"}, clear=True),
            mock.patch.object(certificate, "portal_totp_account", side_effect=missing) as account,
            mock.patch.object(certificate, "load_configured", return_value=("key", "cert", [])),
            mock.patch.object(certificate, "client_certificate") as pem,
        ):
            pem.return_value.__enter__.return_value = "/tmp/a1.pem"
            result = certificate.cert_login("tjse-1g", session=session)
        return result, account

    def test_a_court_that_opens_the_panel_after_the_certificate_needs_no_authenticator(self):
        # TJSE opens the panel with the A1 alone: the authenticator is never read, so none has to be configured.
        panel = "https://eproc1g.tjse.jus.br/eproc/controlador.php?acao=painel_adv_listar&hash=x"
        proceed = (
            '<form id="kc-x509-login-info" action="https://sso-cloud.tjse.jus.br:8443/realms/eproc/login-actions/'
            'authenticate?s=1"><input type="hidden" name="login" value="Continuar"></form>'
        )
        steps = [
            ("GET", "https://eproc1g.tjse.jus.br/eproc/", page(self.LOGIN, self.BUTTON)),
            (
                "GET",
                "https://sso-cloud.tjse.jus.br:8443/",
                page(self.LOGIN.replace(".jus.br/", ".jus.br:8443/"), proceed),
            ),
            ("POST", "https://sso-cloud.tjse.jus.br:8443/realms/eproc/login-actions/authenticate", page(panel)),
        ]
        result, account = self.run_without_authenticator(steps)
        self.assertEqual(result[2], panel)
        account.assert_not_called()

    def test_the_panel_right_after_the_certificate_is_a_login_not_a_refusal(self):
        panel = "https://eproc1g.tjse.jus.br/eproc/controlador.php?acao=painel_adv_listar&hash=x"
        steps = [
            ("GET", "https://eproc1g.tjse.jus.br/eproc/", page(self.LOGIN, self.BUTTON)),
            ("GET", "https://sso-cloud.tjse.jus.br:8443/", page(panel)),
        ]
        result, account = self.run_without_authenticator(steps)
        self.assertEqual(result[2], panel)
        account.assert_not_called()

    def test_a_code_asked_without_an_authenticator_names_the_missing_variable(self):
        otp_form = (
            '<form id="kc-otp-login-form" action="https://sso-cloud.tjse.jus.br/realms/eproc/login-actions/'
            'authenticate?s=1"></form>'
        )
        steps = [
            ("GET", "https://eproc1g.tjse.jus.br/eproc/", page(self.LOGIN, self.BUTTON)),
            (
                "GET",
                "https://sso-cloud.tjse.jus.br:8443/",
                page(self.LOGIN.replace(".jus.br/", ".jus.br:8443/"), otp_form),
            ),
        ]
        with self.assertRaisesRegex(MissingLogin, "TJSE_1G_2FA_DATA"):
            self.run_without_authenticator(steps)

    def test_a_certificate_without_a_user_in_the_realm_is_not_registered(self):
        for apostrophe in ("'", "&#39;", "&#x27;", "&apos;"):
            with self.subTest(apostrophe=apostrophe):
                self._unknown_user(apostrophe)

    def _unknown_user(self, apostrophe):
        refusal = (
            '<div class="alert alert-error"><span class="kc-feedback-text">'
            f"X509 certificate authentication{apostrophe}s failed. Invalid user</span></div>"
            '<form id="kc-form-login" action="https://sso-cloud.tjse.jus.br/realms/eproc/login-actions/authenticate">'
            "</form>"
        )
        steps = [
            ("GET", "https://eproc1g.tjse.jus.br/eproc/", page(self.LOGIN, self.BUTTON)),
            (
                "GET",
                "https://sso-cloud.tjse.jus.br:8443/",
                page(self.LOGIN.replace(".jus.br/", ".jus.br:8443/"), refusal),
            ),
        ]
        with self.assertRaises(certificate.LoginRejected) as raised:
            LoginFlowTest.run_login(self, "tjse-1g", steps, {})
        self.assertEqual(raised.exception.reason, "not_registered")


TJPR_SSO = "https://sso.tjpr.jus.br/auth/realms/eproc/login-actions/authenticate"


def otp_page(action):
    return page(TJPR_SSO, f'<form id="kc-otp-login-form" action="{action}"><input name="otp"></form>')


class KeycloakCodeStepTest(unittest.TestCase):
    """The A1 Keycloak code step keeps its order: the destination is checked before any code is made or waited for."""

    def step(self, first, answers):
        session = mock.Mock()
        session.post.side_effect = answers
        sleep = mock.Mock()
        with (
            mock.patch("jurisync.core.totp.fresh_code", return_value="111111") as fresh,
            mock.patch("jurisync.core.totp.next_code", return_value="222222") as following,
            mock.patch("jurisync.core.totp.time.sleep", sleep),
        ):
            try:
                return certificate._otp_step(session, portals.eproc("tjpr-1g"), first, {"secret": "x"})
            finally:
                self.made = fresh.call_count + following.call_count
                self.slept = sleep.call_count
                self.posts = session.post.call_count

    def test_a_form_to_another_host_is_refused_before_the_code(self):
        with self.assertRaises(UnsafeUrlError):
            self.step(otp_page("https://elsewhere.example/otp"), [])
        self.assertEqual((self.made, self.posts), (0, 0))

    def test_a_form_shown_again_to_another_host_is_refused_before_the_wait(self):
        with self.assertRaises(UnsafeUrlError):
            self.step(otp_page(TJPR_SSO + "?s=1"), [otp_page("https://elsewhere.example/otp")])
        self.assertEqual((self.made, self.slept, self.posts), (1, 0, 1))

    def test_a_refused_destination_after_both_codes_stays_an_unsafe_url(self):
        answers = [otp_page(TJPR_SSO + "?s=2"), otp_page("https://elsewhere.example/otp")]
        with self.assertRaises(UnsafeUrlError):
            self.step(otp_page(TJPR_SSO + "?s=1"), answers)
        self.assertEqual((self.made, self.posts), (2, 2))
