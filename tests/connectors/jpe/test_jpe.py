"""TJMG JPe (Themis) connector, offline.

Two fixtures are real public answers captured on 19/11/2026 with GET only: ``portal_principal.html`` (the login page
with its three logins) and ``sso_redirect_uri.html`` (what the PDPJ SSO answers when the JPe button sends a browser
to it: HTTP 400 "Parâmetro inválido: redirect_uri"). Every ``synthetic_*`` fixture is built from the public manual's
screenshots, because no authenticated page has been seen; their markup, names and numbers are invented.
"""

import asyncio
import os
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from jurisync import portals
from jurisync.connectors.jpe import client, parsers, process, server
from jurisync.core.http import UnsafeUrlError
from jurisync.core.session_pool import LoginRejected

FIXTURES = Path(__file__).parent / "fixtures"
HOST = "https://pe.tjmg.jus.br"
ENTRY = "/rupe/portaljus/intranet/principal.rupe"
SSO = "https://sso.cloud.pje.jus.br"
SSO_AUTH = (
    f"{SSO}/auth/realms/pje/protocol/openid-connect/auth?response_type=code&client_id=jpe-tjmg-2g"
    "&redirect_uri=https://pe.tjmg.jus.br/rupe/loginSsoKeycloakServlet/callback&scope=openid%20profile%20email"
)
OTP_SECRET = "JBSWY3DPEHPK3PXP"  # the public example secret, not a real one
OWN_ENV = {"TJMG_JPE_2G_LOGIN": "advogada.exemplo", "TJMG_JPE_2G_LOGIN_PASSWORD": "synthetic-password"}
SSO_ENV = {
    "TJMG_THEMIS_2G_USERNAME": "000.000.001-91",
    "TJMG_THEMIS_2G_PASSWORD": "synthetic-password",
    "TJMG_THEMIS_2G_2FA_DATA": f"otpauth://totp/PDPJ?secret={OTP_SECRET}",
}
PDF = b"%PDF-1.4\n% synthetic\n"
N_PENDING, N_FREE = "0000101-11.2014.8.13.0000", "0000202-22.2015.8.13.0000"


def fixture(name):
    return (FIXTURES / name).read_bytes()


class Headers(dict):
    """Case-insensitive, like curl_cffi's."""

    def __init__(self, values):
        super().__init__({key.lower(): value for key, value in values.items()})

    def get(self, key, default=None):
        return super().get(key.lower(), default)


class Response:
    def __init__(self, status=200, body=b"", content_type="text/html; charset=UTF-8", headers=None, url=""):
        self.status_code = status
        self.content = body
        self.headers = Headers({"content-type": content_type, **(headers or {})})
        self.text = body.decode("utf-8", "replace")
        self.url = url

    def iter_content(self, chunk_size=65536):
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start : start + chunk_size]

    def close(self):
        pass


def redirect(location):
    return Response(302, b"", headers={"Location": location})


class FakeHttp:
    """Routes ``(METHOD, url without query or full url)`` to answers; a list answers in turn. Records requests."""

    def __init__(self, routes):
        self.routes = {key: list(value) if isinstance(value, list) else value for key, value in routes.items()}
        self.requests = []

    def request(self, method, url, data=None, headers=None, **_):
        self.requests.append(
            {"method": method, "url": url, "data": parse_qs(data, keep_blank_values=True) if data is not None else None}
        )
        parts = urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}{parts.path}"
        for key in ((method, url), (method, base)):
            if key in self.routes:
                answer = self.routes[key]
                answer = answer.pop(0) if isinstance(answer, list) else answer
                answer.url = url
                return answer
        raise AssertionError(f"unexpected request {method} {url}")

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def close(self):
        pass

    def posted(self):
        return [item for item in self.requests if item["method"] == "POST"]


def home_routes():
    return {
        ("GET", HOST + ENTRY): Response(body=fixture("synthetic_home.html")),
        ("GET", HOST + "/rupe/portaljus/jpe/comunicacoes.rupe?situacao=PL"): Response(
            body=fixture("synthetic_pendentes_leitura.html")
        ),
        ("GET", HOST + "/rupe/portaljus/jpe/comunicacoes.rupe?situacao=L"): Response(
            body=fixture("synthetic_lidas.html")
        ),
        ("GET", HOST + "/rupe/portaljus/jpe/consulta.rupe"): Response(body=fixture("synthetic_consulta.html")),
        ("POST", HOST + "/rupe/portaljus/jpe/consulta.rupe"): Response(body=fixture("synthetic_processo.html")),
        ("GET", HOST + "/rupe/portaljus/jpe/documento.rupe"): Response(body=PDF, content_type="application/pdf"),
    }


def logged_in(routes=None):
    http = FakeHttp(routes or home_routes())
    home = client.Page(HOST + ENTRY, fixture("synthetic_home.html").decode())
    return client.Session(http, portals.jpe(client.PORTAL), "jpe", home, {"home_url": HOST + ENTRY}), http


class RegistryTests(unittest.TestCase):
    def test_portal(self):
        portal = portals.jpe("tjmg-jpe-2g")
        self.assertEqual((portal.system, portal.tribunal, portal.instance), ("jpe", "TJMG", "2g"))
        self.assertEqual((portal.env_prefix, portal.legacy_env_prefixes), ("TJMG_JPE_2G", ("TJMG_THEMIS_2G",)))
        self.assertEqual(portal.login_url, HOST + ENTRY + "?contexto=jpe")
        self.assertIs(portals.for_host("jpe.tjmg.jus.br"), portal)
        self.assertNotIn(portal, portals.for_process(N_FREE))  # a number alone never points here

    def test_route_is_configuration(self):
        portal = portals.jpe(client.PORTAL)
        with mock.patch.dict(os.environ, OWN_ENV, clear=True):
            self.assertEqual(client.auth_route(portal), "jpe")
        with mock.patch.dict(os.environ, SSO_ENV, clear=True):  # legacy TJMG_THEMIS_2G names
            self.assertEqual(client.auth_route(portal), "sso")
        with mock.patch.dict(os.environ, {**SSO_ENV, **OWN_ENV}, clear=True):
            self.assertEqual(client.auth_route(portal), "jpe")
        with mock.patch.dict(os.environ, {**SSO_ENV, **OWN_ENV, "TJMG_JPE_2G_AUTH": "pdpj"}, clear=True):
            self.assertEqual(client.auth_route(portal), "sso")
        with mock.patch.dict(os.environ, {"TJMG_JPE_2G_USERNAME": "advogada.exemplo"}, clear=True):
            with self.assertRaisesRegex(client.MissingCredentials, "not a CPF"):
                client.auth_route(portal)
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaises(client.MissingCredentials):
            client.auth_route(portal)


class PublicPageTests(unittest.TestCase):
    def test_real_login_page(self):
        html = fixture("portal_principal.html").decode("iso-8859-1")
        self.assertTrue(parsers.is_login_page(html))
        self.assertFalse(parsers.is_authenticated(html))
        self.assertEqual(parsers.login_form(html)["action"], "/rupe/j_security_check")
        self.assertEqual(parsers.sso_form(html)["action"], "/rupe/loginSsoKeycloakServlet")
        names = {element.get("name") for element in parsers.login_form(html).find_all("input")}
        self.assertTrue({"j_username", "j_password"} <= names)

    def test_real_sso_refusal(self):
        self.assertEqual(
            parsers.sso_refusal(fixture("sso_redirect_uri.html").decode()), "Parâmentro inválido: redirect_uri"
        )
        self.assertEqual(parsers.sso_refusal(fixture("portal_principal.html").decode("iso-8859-1")), "")


class LoginTests(unittest.TestCase):
    def test_sso_redirect_uri_refusal_sends_no_credential(self):
        http = FakeHttp(
            {
                ("GET", HOST + ENTRY): Response(body=fixture("portal_principal.html"), content_type="text/html"),
                ("POST", HOST + "/rupe/loginSsoKeycloakServlet"): redirect(SSO_AUTH),
                ("GET", SSO + "/auth/realms/pje/protocol/openid-connect/auth"): Response(
                    400, fixture("sso_redirect_uri.html")
                ),
            }
        )
        with mock.patch.dict(os.environ, SSO_ENV, clear=True):
            with self.assertRaises(client.SsoRefused) as raised:
                client.login(http_factory=lambda: http)
        self.assertIn("o JPe recusou o login pelo PDPJ do lado do tribunal", str(raised.exception))
        self.assertIn("jpe-tjmg-2g", str(raised.exception))
        self.assertIsInstance(raised.exception, LoginRejected)  # the pool never retries it
        self.assertEqual(raised.exception.reason, "portal_unavailable")  # the court's SSO, not the account
        # No username or password; origemURL is the page address, as the page's script fills it (the servlet builds
        # the redirect_uri from it).
        posted = [item["data"] for item in http.posted()]
        self.assertEqual(len(posted), 1)
        self.assertEqual(list(posted[0]), ["origemURL"])
        self.assertTrue(posted[0]["origemURL"][0].startswith(HOST + ENTRY))

    def test_sso_login_sends_cpf_digits_on_pdpj_theme(self):
        login_page = (
            b'<form id="kc-form-login" action="https://sso.cloud.pje.jus.br/auth/realms/pje/login-actions/authenticate'
            b'?session_code=x"><input name="username"/><input name="password"/></form>'
        )
        otp_page = (
            b'<form id="kc-otp-login-form" action="https://sso.cloud.pje.jus.br/auth/realms/pje/login-actions/'
            b'authenticate?step=otp"><input name="otp"/></form>'
        )
        authenticate = SSO + "/auth/realms/pje/login-actions/authenticate"
        callback = HOST + "/rupe/loginSsoKeycloakServlet/callback?code=x"
        http = FakeHttp(
            {
                ("GET", HOST + ENTRY): [
                    Response(body=fixture("portal_principal.html"), content_type="text/html"),
                ],
                ("POST", HOST + "/rupe/loginSsoKeycloakServlet"): redirect(SSO_AUTH),
                ("GET", SSO + "/auth/realms/pje/protocol/openid-connect/auth"): Response(body=login_page),
                ("POST", authenticate): [Response(body=otp_page), redirect(callback)],
                ("GET", HOST + "/rupe/loginSsoKeycloakServlet/callback"): redirect(
                    HOST + "/rupe/portaljus/jpe/inicio.rupe"
                ),
                ("GET", HOST + "/rupe/portaljus/jpe/inicio.rupe"): Response(body=fixture("synthetic_home.html")),
            }
        )
        with mock.patch.dict(os.environ, SSO_ENV, clear=True):
            session = client.login(http_factory=lambda: http, clock=lambda: 1_000_000_005.0, sleep=lambda _: None)
        self.assertEqual(session.route, "sso")
        credentials, code = http.posted()[1]["data"], http.posted()[2]["data"]
        self.assertEqual(credentials["username"], ["00000000191"])
        self.assertTrue(code["otp"][0].isdigit())
        self.assertEqual(session.cache["home_url"], HOST + "/rupe/portaljus/jpe/inicio.rupe")

    def sso_routes(self, otp_page, after_code):
        login_page = (
            b'<form id="kc-form-login" action="https://sso.cloud.pje.jus.br/auth/realms/pje/login-actions/authenticate'
            b'?session_code=x"><input name="username"/><input name="password"/></form>'
        )
        return FakeHttp(
            {
                ("GET", HOST + ENTRY): [Response(body=fixture("portal_principal.html"), content_type="text/html")],
                ("POST", HOST + "/rupe/loginSsoKeycloakServlet"): redirect(SSO_AUTH),
                ("GET", SSO + "/auth/realms/pje/protocol/openid-connect/auth"): Response(body=login_page),
                ("POST", SSO + "/auth/realms/pje/login-actions/authenticate"): [Response(body=otp_page), after_code],
                ("GET", HOST + "/rupe/loginSsoKeycloakServlet/callback"): redirect(
                    HOST + "/rupe/portaljus/jpe/inicio.rupe"
                ),
                ("GET", HOST + "/rupe/portaljus/jpe/inicio.rupe"): Response(body=fixture("synthetic_home.html")),
            }
        )

    def test_sso_code_answered_by_a_redirect_is_followed_even_with_the_form_in_its_body(self):
        # The HTTP status decides after the code: a 302 is accepted whatever its body carries.
        otp_page = (
            b'<form id="kc-otp-login-form" action="https://sso.cloud.pje.jus.br/auth/realms/pje/login-actions/'
            b'authenticate?step=otp"><input name="otp"/></form>'
        )
        accepted = Response(302, otp_page, headers={"Location": HOST + "/rupe/loginSsoKeycloakServlet/callback?code=x"})
        http = self.sso_routes(otp_page, accepted)
        with mock.patch.dict(os.environ, SSO_ENV, clear=True):
            session = client.login(http_factory=lambda: http, clock=lambda: 1_000_000_005.0, sleep=lambda _: None)
        self.assertEqual(session.route, "sso")
        self.assertEqual(len(http.posted()), 3)

    def test_jpe_error_page_after_the_pdpj_callback_is_not_registered(self):
        # Seen 12/12/2026: the SSO accepts the code and the callback answers JPe's own error page.
        otp_page = (
            b'<form id="kc-otp-login-form" action="https://sso.cloud.pje.jus.br/auth/realms/pje/login-actions/'
            b'authenticate?step=otp"><input name="otp"/></form>'
        )
        http = self.sso_routes(otp_page, redirect(HOST + "/rupe/loginSsoKeycloakServlet/callback?code=x"))
        error_page = (
            "<html><head><title>Sistema RUPE</title></head><body>ERRO! Ocorreu um erro ao executar a funcionalidade "
            "solicitada. Número de protocolo: 123456 Caso necessário, contate o administrador.</body></html>"
        ).encode()
        http.routes[("GET", HOST + "/rupe/loginSsoKeycloakServlet/callback")] = Response(body=error_page)
        with mock.patch.dict(os.environ, SSO_ENV, clear=True), self.assertRaises(LoginRejected) as raised:
            client.login(http_factory=lambda: http, clock=lambda: 1_000_000_005.0, sleep=lambda _: None)
        self.assertEqual(raised.exception.reason, "not_registered")
        self.assertIn("protocol 123456", str(raised.exception))
        self.assertIn("TJMG_JPE_2G_LOGIN", str(raised.exception))

    def test_sso_code_form_to_another_host_is_refused_before_any_code_is_made(self):
        otp_page = b'<form id="kc-otp-login-form" action="https://elsewhere.example/otp"><input name="otp"/></form>'
        http = self.sso_routes(otp_page, redirect(HOST + "/rupe/loginSsoKeycloakServlet/callback?code=x"))
        with (
            mock.patch.dict(os.environ, SSO_ENV, clear=True),
            mock.patch.object(client, "fresh_code", side_effect=AssertionError("code made")) as fresh,
            self.assertRaises(UnsafeUrlError),
        ):
            client.login(http_factory=lambda: http, clock=lambda: 1_000_000_005.0, sleep=lambda _: None)
        fresh.assert_not_called()
        self.assertEqual(len(http.posted()), 2)

    def test_sso_login_follows_the_http_bounce_of_the_jpe_host_on_https(self):
        # Seen live 30/11/2026: after the callback the servlet redirects to http:// on its own host.
        login_page = (
            b'<form id="kc-form-login" action="https://sso.cloud.pje.jus.br/auth/realms/pje/login-actions/authenticate'
            b'?session_code=x"><input name="username"/><input name="password"/></form>'
        )
        otp_page = (
            b'<form id="kc-otp-login-form" action="https://sso.cloud.pje.jus.br/auth/realms/pje/login-actions/'
            b'authenticate?step=otp"><input name="otp"/></form>'
        )
        callback = HOST + "/rupe/loginSsoKeycloakServlet/callback"

        def routes(bounce):
            return {
                ("GET", HOST + ENTRY): [
                    Response(body=fixture("portal_principal.html"), content_type="text/html"),
                    Response(body=fixture("synthetic_home.html")),
                ],
                ("POST", HOST + "/rupe/loginSsoKeycloakServlet"): redirect(SSO_AUTH),
                ("GET", SSO + "/auth/realms/pje/protocol/openid-connect/auth"): Response(body=login_page),
                ("POST", SSO + "/auth/realms/pje/login-actions/authenticate"): [
                    Response(body=otp_page),
                    redirect(callback + "?code=x"),
                ],
                ("GET", callback): redirect(bounce),
            }

        http = FakeHttp(routes("http://pe.tjmg.jus.br" + ENTRY))
        with mock.patch.dict(os.environ, SSO_ENV, clear=True):
            session = client.login(http_factory=lambda: http, clock=lambda: 1_000_000_005.0, sleep=lambda _: None)
        self.assertEqual((session.route, session.cache["home_url"]), ("sso", HOST + ENTRY))
        self.assertFalse([item["url"] for item in http.requests if item["url"].startswith("http://")])
        # Another host, another port or credentials in the address are still refused, and never requested.
        for bounce in (
            "http://elsewhere.example" + ENTRY,
            "http://pe.tjmg.jus.br:8080" + ENTRY,
            "http://user@pe.tjmg.jus.br" + ENTRY,
            "http://pe.tjmg.jus.br/outro/",
        ):
            http = FakeHttp(routes(bounce))
            with (
                self.subTest(bounce=bounce),
                mock.patch.dict(os.environ, SSO_ENV, clear=True),
                self.assertRaises(UnsafeUrlError),
            ):
                client.login(http_factory=lambda http=http: http, clock=lambda: 1_000_000_005.0, sleep=lambda _: None)
            self.assertEqual(http.requests[-1]["url"].split("?")[0], callback)

    def test_own_login(self):
        http = FakeHttp(
            {
                ("GET", HOST + ENTRY): Response(body=fixture("portal_principal.html"), content_type="text/html"),
                ("POST", HOST + "/rupe/j_security_check"): redirect(HOST + "/rupe/portaljus/jpe/inicio.rupe"),
                ("GET", HOST + "/rupe/portaljus/jpe/inicio.rupe"): Response(body=fixture("synthetic_home.html")),
            }
        )
        with mock.patch.dict(os.environ, OWN_ENV, clear=True):
            session = client.login(http_factory=lambda: http)
        self.assertEqual(session.route, "jpe")
        self.assertEqual(
            http.posted()[0]["data"], {"j_username": ["advogada.exemplo"], "j_password": ["synthetic-password"]}
        )

    def test_own_login_skips_malformed_frame_before_home(self):
        shell = HOST + "/rupe/portaljus/jpe/inicio.rupe"
        home = "/rupe/portaljus/jpe/home.rupe"
        http = FakeHttp(
            {
                ("GET", HOST + ENTRY): Response(body=fixture("portal_principal.html")),
                ("POST", HOST + "/rupe/j_security_check"): redirect(shell),
                ("GET", shell): Response(
                    body=f'<iframe src="https://["></iframe><iframe src="{home}"></iframe>'.encode()
                ),
                ("GET", HOST + home): Response(body=fixture("synthetic_home.html")),
            }
        )
        with mock.patch.dict(os.environ, OWN_ENV, clear=True):
            session = client.login(http_factory=lambda: http)
        self.assertEqual(session.home.url, HOST + home)

    def test_own_login_refused(self):
        http = FakeHttp(
            {
                ("GET", HOST + ENTRY): [
                    Response(body=fixture("portal_principal.html"), content_type="text/html"),
                    Response(body=fixture("portal_principal.html"), content_type="text/html"),
                ],
                ("POST", HOST + "/rupe/j_security_check"): redirect(HOST + ENTRY + "?contexto=jpe"),
            }
        )
        with mock.patch.dict(os.environ, OWN_ENV, clear=True), self.assertRaises(LoginRejected):
            client.login(http_factory=lambda: http)
        self.assertEqual(len(http.posted()), 1)


class ReadTests(unittest.TestCase):
    def test_counters(self):
        session, _ = logged_in()
        result = process.counters(session)
        self.assertEqual(result["communications"], {"pendingReading": 1, "pendingManifestation": 2})
        self.assertEqual(result["processes"]["active"], {"activePole": 3, "passivePole": 1})
        self.assertEqual(result["processes"]["notFiled"], {"activePole": 0, "passivePole": None})

    def test_incomplete_home_counters_are_flagged(self):
        session, _ = logged_in()
        partial = {"communications": {"pendingReading": 1}, "processes": {}}
        with (
            mock.patch.object(parsers, "counters", return_value=partial),
            mock.patch.object(parsers, "toggle_panels", return_value={}),
        ):
            self.assertFalse(process.counters(session)["complete"])

    def test_communications_are_listed_never_opened(self):
        session, http = logged_in()
        result = process.communications(session, "pendentes_leitura")
        self.assertEqual((result["count"], result["total"], result["complete"]), (1, 1, True))
        item = result["communications"][0]
        self.assertEqual(
            (item["number"], item["tjNumber"], item["urgent"]), (N_PENDING, "1.0000.14.000101-1/000", False)
        )
        self.assertEqual(item["court"], "1ª CÂMARA CÍVEL")
        self.assertEqual(http.posted(), [])
        self.assertEqual(process.communications(session, "lidas")["count"], 0)

    def test_list_processes(self):
        session, http = logged_in()
        result = process.list_processes(session)
        self.assertEqual([item["number"] for item in result["processes"]], [N_PENDING, N_FREE])
        self.assertTrue(result["complete"])
        self.assertEqual(process.list_processes(session, "000202")["count"], 1)
        self.assertEqual(http.posted(), [])

    def test_get_process_clicks_only_the_view_control(self):
        session, http = logged_in()
        result = process.get_process(session, N_FREE)
        (posted,) = http.posted()
        self.assertEqual(posted["url"], HOST + "/rupe/portaljus/jpe/consulta.rupe")  # jsessionid left to the cookie
        self.assertIn("formConsulta:tabela:1:visualizar", posted["data"])
        self.assertEqual(posted["data"]["AJAXREQUEST"], ["_viewRoot"])
        self.assertEqual(posted["data"]["javax.faces.ViewState"], ["j_id4"])
        self.assertNotIn("formConsulta:tabela:0:peticionar", posted["data"])
        self.assertEqual(result["details"]["Comarca"], "BELO HORIZONTE")
        self.assertEqual(result["details"]["Relator"], "DES. RELATOR EXEMPLO")
        self.assertEqual(result["movements"][0], {"date": "03/10/2026 10:00", "description": "Conclusos ao relator"})
        self.assertEqual([item["documentId"] for item in result["documents"]], ["123401", "123402"])
        self.assertEqual(result["parties"][0], {"name": "PARTE AUTORA EXEMPLO", "type": "Apelante"})
        self.assertNotIn("acesso de terceiros", result["tabs"])

    def test_unknown_process_is_not_opened(self):
        session, http = logged_in()
        with self.assertRaises(process.ProcessNotFound):
            process.get_process(session, "0000303-33.2016.8.13.0000")
        self.assertEqual(http.posted(), [])

    def test_third_party_prompt_stops(self):
        routes = home_routes()
        routes[("POST", HOST + "/rupe/portaljus/jpe/consulta.rupe")] = Response(
            body=fixture("synthetic_justificativa.html")
        )
        session, http = logged_in(routes)
        with self.assertRaises(client.ThirdPartyAccess):
            process.get_process(session, N_FREE)
        self.assertEqual(len(http.posted()), 1)

    def test_document_read_skips_unrelated_ajax_tabs(self):
        session, _ = logged_in()
        tabs = parsers.tabs

        def with_extra_tab(html):
            found = tabs(html)
            found[parsers.MOVEMENT_TAB] = ({"onclick": "A4J.AJAX.Submit()"}, None)
            return found

        with (
            mock.patch.object(parsers, "tabs", with_extra_tab),
            mock.patch.object(client, "click", wraps=client.click) as click,
        ):
            process.read_documents(session, N_FREE, ["123401"])
        self.assertFalse(any(call.kwargs.get("kind") == "tab" for call in click.call_args_list))

    def test_read_document_of_a_free_process(self):
        session, http = logged_in()
        number, documents, ciencia = process.read_documents(session, N_FREE, ["123401"])
        self.assertEqual(number, N_FREE)
        self.assertEqual(ciencia, {"estado": "nenhuma"})
        self.assertEqual(documents[0]["format"], "pdf")
        self.assertEqual(http.requests[-1]["url"], HOST + "/rupe/portaljus/jpe/documento.rupe?idDocumento=123401")

    def test_read_of_a_process_pending_reading_reports_the_ciencia(self):
        routes = home_routes()
        session, _ = logged_in(routes)
        _, _, ciencia = process.read_documents(session, N_PENDING, ["123401"])
        self.assertEqual(ciencia["estado"], "dada")
        self.assertEqual(ciencia["intimacoes"][0]["number"], N_PENDING)
        self.assertIn("ciência", ciencia["aviso"])

    def test_read_of_an_unchecked_list_is_desconhecida(self):
        routes = home_routes()
        routes[("GET", HOST + "/rupe/portaljus/jpe/comunicacoes.rupe?situacao=PL")] = Response(500, b"erro")
        session, _ = logged_in(routes)
        _, _, ciencia = process.read_documents(session, N_FREE, ["123401"])
        self.assertEqual(ciencia["estado"], "desconhecida")
        self.assertIn("could not be read", ciencia["motivo"])
        self.assertNotIn("intimacoes", ciencia)

    def test_download_reports_the_ciencia(self):
        session, _ = logged_in()
        with mock.patch.object(process, "save_document", return_value="saved.pdf"):
            result = process.download_document(session, N_FREE, "123401")
        self.assertEqual(result["ciencia"], {"estado": "nenhuma"})
        self.assertTrue(result["saved"])

    def test_forbidden_controls_are_refused(self):
        session, http = logged_in()
        page = client.Page(HOST + "/rupe/portaljus/jpe/consulta.rupe", fixture("synthetic_consulta.html").decode())
        soup = parsers.soup_of(page.html)
        for title in ("Peticionamento recursal, incidental e intermediário", "Cadastrar advogado"):
            control = soup.find("img", title=title).find_parent("a")
            with self.assertRaises(client.UnsafeAction):
                client.click(session, page, control, kind="view_process")
        comunicacoes = parsers.soup_of(fixture("synthetic_pendentes_leitura.html").decode())
        for title in ("Dados da comunicação", "Documentos da comunicação"):
            with self.assertRaises(client.UnsafeAction):
                client.click(session, page, comunicacoes.find("img", title=title).find_parent("a"), kind="download")
        with self.assertRaises(client.UnsafeAction):
            client.open_menu(session, "peticionamento")
        self.assertEqual(http.requests, [])

    def test_expired_session(self):
        routes = home_routes()
        routes[("GET", HOST + "/rupe/portaljus/jpe/consulta.rupe")] = Response(
            body=fixture("portal_principal.html"), content_type="text/html"
        )
        session, _ = logged_in(routes)
        with self.assertRaises(client.JpeSessionExpired):
            process.list_processes(session)


class ServerTests(unittest.TestCase):
    def test_configured_portals(self):
        for env, expected in (
            (OWN_ENV, ("tjmg-jpe-2g",)),
            (SSO_ENV, ("tjmg-jpe-2g",)),
            ({"TJMG_JPE_2G_USERNAME": "000.000.001-91", "TJMG_JPE_2G_PASSWORD": "x"}, ()),  # no authenticator
            ({"TJMG_JPE_2G_USERNAME": "advogada.exemplo", "TJMG_JPE_2G_PASSWORD": "x"}, ()),  # not a CPF
            ({"TJMG_JPE_2G_AUTH": "certificado", "PJE_A1_P12": "/a1.pfx", "PJE_A1_PIN": "synthetic"}, ("tjmg-jpe-2g",)),
            ({"TJMG_JPE_2G_AUTH": "certificado", "PJE_A1_P12": "/a1.pfx"}, ()),  # no PIN
            ({**OWN_ENV, "TJMG_JPE_2G_AUTH": "certificado"}, ()),  # the certificate route never falls back
            ({}, ()),
        ):
            with self.subTest(env=sorted(env)), mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(server.configured_portals(), expected)

    def test_a_certificate_method_declared_in_the_profile_is_configured_by_the_a1(self):
        # JURI-36: an office that logs in with the A1 (certificate_challenge) was left out of the smoke and the setup.
        a1 = {"PJE_A1_P12": "/a1.pfx", "PJE_A1_PIN": "synthetic"}
        with mock.patch.object(client.customers, "declared_method", return_value="certificate_challenge"):
            with mock.patch.dict(os.environ, a1, clear=True):
                self.assertEqual(server.configured_portals(), ("tjmg-jpe-2g",))
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(server.configured_portals(), ())

    def test_tools(self):
        tools = {tool.name: tool for tool in asyncio.run(server.create_server().list_tools())}
        self.assertEqual(
            set(tools),
            {
                "jpe_get_counters", "jpe_list_intimacoes", "jpe_list_processes", "jpe_get_process",
                "jpe_read_documents", "jpe_download_document",
            },
        )  # fmt: skip
        for name in ("jpe_get_counters", "jpe_list_intimacoes", "jpe_list_processes", "jpe_get_process"):
            self.assertTrue(tools[name].annotations.read_only_hint)
        for name in ("jpe_read_documents", "jpe_download_document"):
            self.assertFalse(tools[name].annotations.read_only_hint)
            self.assertNotIn("acknowledgeCiencia", tools[name].input_schema["properties"])
            self.assertNotIn("Refused", tools[name].description)
            self.assertIn("may register a pending ciência", tools[name].description + server.CIENCIA_NOTICE)


class TenantTests(unittest.TestCase):
    """Two offices on one hosted server: each logs in with its own CPF and authenticator, and keeps its own session."""

    OFFICES = {
        "office-a": ("000.000.001-91", "JBSWY3DPEHPK3PXP"),
        "office-b": ("000.000.002-72", "GEZDGNBVGY3TQOJQ"),
    }
    NOW = 1_000_000_005.0

    def setUp(self):
        self.made = []

        def http():
            login_page = (
                b'<form id="kc-form-login" action="https://sso.cloud.pje.jus.br/auth/realms/pje/login-actions/'
                b'authenticate?session_code=x"><input name="username"/><input name="password"/></form>'
            )
            otp_page = (
                b'<form id="kc-otp-login-form" action="https://sso.cloud.pje.jus.br/auth/realms/pje/login-actions/'
                b'authenticate?step=otp"><input name="otp"/></form>'
            )
            callback = HOST + "/rupe/loginSsoKeycloakServlet/callback?code=x"
            made = FakeHttp(
                {
                    **home_routes(),
                    ("GET", HOST + ENTRY): Response(body=fixture("portal_principal.html"), content_type="text/html"),
                    ("POST", HOST + "/rupe/loginSsoKeycloakServlet"): redirect(SSO_AUTH),
                    ("GET", SSO + "/auth/realms/pje/protocol/openid-connect/auth"): Response(body=login_page),
                    ("POST", SSO + "/auth/realms/pje/login-actions/authenticate"): [
                        Response(body=otp_page),
                        redirect(callback),
                    ],
                    ("GET", HOST + "/rupe/loginSsoKeycloakServlet/callback"): redirect(
                        HOST + "/rupe/portaljus/jpe/inicio.rupe"
                    ),
                    ("GET", HOST + "/rupe/portaljus/jpe/inicio.rupe"): Response(body=fixture("synthetic_home.html")),
                }
            )
            self.made.append(made)
            return made

        login = mock.patch.object(
            server.sessions,
            "_login",
            lambda key: client.login(key, http_factory=http, clock=lambda: self.NOW, sleep=lambda _: None),
        )
        login.start()
        self.addCleanup(login.stop)
        self.addCleanup(server.sessions.close)

    def scope(self, tenant):
        from jurisync.core import credentials

        cpf, secret = self.OFFICES[tenant]
        return credentials.scope(
            tenant,
            {
                "TJMG_JPE_2G_USERNAME": cpf,
                "TJMG_JPE_2G_PASSWORD": f"password-{tenant}",
                "TJMG_JPE_2G_2FA_DATA": f"otpauth://totp/PDPJ?secret={secret}",
            },
        )

    def test_each_office_logs_in_with_its_own_account_and_keeps_its_session(self):
        from jurisync.core.totp import fresh_code

        server_env = {**SSO_ENV, "TJMG_THEMIS_2G_USERNAME": "000.000.003-53"}  # the operator's own, never used
        sessions, expected = {}, {}
        with mock.patch.dict(os.environ, server_env, clear=True):
            for tenant in ("office-a", "office-b", "office-a"):
                with self.scope(tenant):
                    session = server.sessions.run(client.PORTAL, lambda session: session)
                    portal = portals.jpe(client.PORTAL)
                    code = fresh_code(client.otp_account(portal), clock=lambda: self.NOW, sleep=lambda _: None)
                sessions.setdefault(tenant, []).append(session)
                expected[tenant] = code
        self.assertIs(sessions["office-a"][0], sessions["office-a"][1])  # reused, not a second login
        self.assertIsNot(sessions["office-a"][0], sessions["office-b"][0])
        self.assertEqual(len(self.made), 2)
        self.assertNotEqual(expected["office-a"], expected["office-b"])
        for tenant, http in zip(("office-a", "office-b"), self.made, strict=True):
            sent, otp = http.posted()[1]["data"], http.posted()[2]["data"]
            cpf = self.OFFICES[tenant][0].replace(".", "").replace("-", "")
            self.assertEqual((sent["username"], sent["password"]), ([cpf], [f"password-{tenant}"]))
            self.assertEqual(otp["otp"], [expected[tenant]])
            self.assertIs(sessions[tenant][0].http, http)


if __name__ == "__main__":
    unittest.main()


class FakeSigner:
    def __init__(self):
        self.signed = []

    def sign(self, mensagem, key):
        self.signed.append((mensagem, key))
        return b"synthetic-signature"


class CertificateLoginTests(unittest.TestCase):
    """The A1 login as PJeOffice's ``cnj.autenticador`` does it (flow seen live on 30/11/2026)."""

    def run_login(self, after_post):
        signer = FakeSigner()
        http = FakeHttp(
            {
                ("GET", HOST + ENTRY): [
                    Response(body=fixture("portal_principal.html"), content_type="text/html"),
                    after_post,
                ],
                ("GET", HOST + "/rupe/loginCertificado"): [Response(body=b""), Response(body=b"ZGVzYWZpby1leGVtcGxv")],
                ("POST", HOST + "/rupe/loginCertificado"): Response(body=b""),
            }
        )
        env = {"TJMG_JPE_2G_AUTH": "certificado", "PJE_A1_P12": "/a1.pfx", "PJE_A1_PIN": "synthetic"}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(client, "load_configured", return_value=("key", "cert", [])),
            mock.patch.object(client, "sign_mensagem", side_effect=signer.sign),
            mock.patch.object(client, "issuer_path", return_value=["cert"]),
            mock.patch.object(client, "java_pkipath64", return_value="c3ludGhldGljLWNoYWlu"),
        ):
            return client.login(http_factory=lambda: http), http, signer

    def test_route(self):
        portal = portals.jpe(client.PORTAL)
        with mock.patch.dict(os.environ, {**OWN_ENV, "TJMG_JPE_2G_AUTH": "certificado"}, clear=True):
            self.assertEqual(client.auth_route(portal), "certificate")
        with (
            mock.patch.dict(os.environ, OWN_ENV, clear=True),
            mock.patch.object(client.customers, "declared_method", return_value="certificate_challenge"),
        ):
            self.assertEqual(client.auth_route(portal), "certificate")

    def test_signs_the_servlet_challenge_and_posts_signature_and_chain(self):
        session, http, signer = self.run_login(Response(body=fixture("synthetic_home.html")))
        self.assertEqual(session.route, "certificate")
        self.assertEqual(signer.signed, [("ZGVzYWZpby1leGVtcGxv", "key")])
        gets = [item["url"] for item in http.requests if item["method"] == "GET"]
        self.assertEqual(gets[1:3], [HOST + "/rupe/loginCertificado?tipoAssinatura=1",
                                     HOST + "/rupe/loginCertificado?gerarChallenge=true"])  # fmt: skip
        self.assertEqual(
            http.posted()[0]["data"],
            {"assinatura": ["c3ludGhldGljLXNpZ25hdHVyZQ=="], "cadeiaCertificado": ["c3ludGhldGljLWNoYWlu"]},
        )
        self.assertEqual(len(http.posted()), 1)  # no password, no code

    def test_back_on_the_login_page_is_a_refused_certificate(self):
        with self.assertRaises(LoginRejected) as raised:
            self.run_login(Response(body=fixture("portal_principal.html"), content_type="text/html"))
        self.assertEqual(raised.exception.reason, "certificate_refused")
        self.assertEqual(str(raised.exception), "JPe did not accept the A1 certificate login")  # no page text

    def test_both_host_names_are_the_portal(self):
        portal = portals.jpe(client.PORTAL)
        self.assertEqual(portal.host, "pe.tjmg.jus.br")
        self.assertIs(portals.for_host("pe.tjmg.jus.br"), portal)
        self.assertIs(portals.for_host("jpe.tjmg.jus.br"), portal)


class LiveShapeTests(unittest.TestCase):
    """Page shapes seen live on 30/11/2026, rebuilt with invented data."""

    def routes(self):
        routes = home_routes()
        routes[("GET", HOST + "/rupe/portaljus/jpe/consulta.rupe")] = Response(
            body=fixture("synthetic_meus_processos.html")
        )
        routes[("POST", HOST + "/rupe/portaljus/intranet/processo/processos.rupe")] = Response(
            body=fixture("synthetic_meus_processos_p2.html")
        )
        return routes

    def test_process_list_reads_every_page_past_the_caption_row(self):
        session, http = logged_in(self.routes())
        result = process.list_processes(session)
        self.assertEqual((result["count"], result["total"], result["complete"]), (3, 3, True))
        first = result["processes"][0]
        self.assertEqual(first["number"], "0000301-33.2025.8.13.0001")
        self.assertEqual((first["tjNumber"], first["sequence"]), ("1.0000.25.000301-3/001", "1"))
        self.assertEqual((first["activeParty"], first["passiveParty"]), ("MARIA EXEMPLO", "BANCO EXEMPLO S.A."))
        page_field = "formTabelaProcessos:dataTabletabelaProcessos:pagetabelaProcessos"
        self.assertEqual(http.posted()[0]["data"][page_field], ["2"])

    def test_tj_number_with_its_suffix_picks_one_row(self):
        session, http = logged_in(self.routes())
        key = process._key("1.0000.25.000301-3/002")
        self.assertEqual(len(key), 17)
        items, _, _ = process.my_processes(session)
        self.assertEqual(
            [item["class"] for item in items if process._matches(item, key)], ["Embargos de Declaração Cível"]
        )
        self.assertEqual(len([item for item in items if process._matches(item, process._key("1.0000.25.000301-3"))]), 2)

    def test_a_number_of_several_recursos_is_refused_before_opening(self):
        for number in ("0000301-33.2025.8.13.0001", "1.0000.25.000301-3"):
            session, http = logged_in(self.routes())
            with self.assertRaises(process.AmbiguousProcess) as raised:
                process.get_process(session, number)
            self.assertIn("1.0000.25.000301-3/001", str(raised.exception))
            self.assertIn("1.0000.25.000301-3/002", str(raised.exception))
            self.assertFalse(any("visualizar" in key for posted in http.posted() for key in posted["data"]))

    def test_paging_that_does_not_advance_stops_incomplete(self):
        routes = self.routes()
        routes[("POST", HOST + "/rupe/portaljus/intranet/processo/processos.rupe")] = Response(
            body=fixture("synthetic_meus_processos.html")
        )
        session, http = logged_in(routes)
        result = process.list_processes(session)
        self.assertFalse(result["complete"])
        self.assertEqual(len(http.posted()), 1)
        numbers = [item["tjNumber"] for item in result["processes"]]
        self.assertEqual(len(numbers), len(set(numbers)))
        filtered = process.list_processes(session, "000301")
        self.assertGreater(filtered["returned"], 0)
        self.assertIsNone(filtered["total"])
        self.assertEqual(filtered["portalTotal"], 3)
        self.assertIsNone(filtered["next"])

    def test_ajax_tab_switch_sits_on_the_shifted_table(self):
        html = (
            '<table><tr><td id="f:andamentos_cell"><table id="f:andamentos_shifted" onclick="'
            "A4J.AJAX.Submit('f',event,{'similarityGroupingId':'f:andamentos','parameters':{'f:andamentos':'f:andamentos'}});"
            '"><tr><td class="rich-tab-header rich-tab-inactive" id="f:andamentos_lbl">Andamentos</td></tr></table>'
            "</td></tr></table>"
        )
        header, content = parsers.tabs(html)["andamentos"]
        self.assertEqual((header.get("id"), content), ("f:andamentos_shifted", None))
