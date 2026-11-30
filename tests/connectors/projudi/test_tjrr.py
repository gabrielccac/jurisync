"""TJRR: TJPR's Keycloak login and lawyer desk, with TJAM's ``add_menu`` menu and its own desk filters (shapes observed
live on 2026-11-30, synthetic content)."""

import dataclasses
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from jurisync import portals
from jurisync.connectors.projudi import base, keycloak, server, tjpr

KEY = "tjrr-1g"
APP = "https://projudi.tjrr.jus.br/projudi/"
SSO = "https://keycloak.tjrr.jus.br/realms/projudi/"
ENTRY = APP + "tjpr/autenticacao.do?_tj=abc123"
HOME = """<ul class="acessos" style="margin-left: 0px;">
<li class="interno" onclick="javascript:location.href='/projudi/tjpr/autenticacao.do?_tj=abc123';">
<span class="tipoAcesso">Acesso via SSO</span></li></ul>"""
MENU = """<script>add_menu("Início", "/usuario/mesaAdvogado.do?_tj=1");
add_menu("A&ccedil;&otilde;es 1&ordm; Grau");
add_menu("Processos Ativos", "/processosAdvogado.do?_tj=2");
add_menu("Intimações");
add_menu("Novas (Aguardando Leitura)", "/processo/intimacaoAdvogado.do?_tj=3");</script>"""
LOGIN = f'<form id="kc-form-login" action="{SSO}login-actions/authenticate?x=1"><input name="username"></form>'
# A themed authenticator page: no kc-otp-login-form id, only the "otp" field.
OTP = f'<form action="{SSO}login-actions/authenticate?x=2" method="post"><input name="otp"></form>'
ENV = {"TJRR_1G_USERNAME": "00000000000", "TJRR_1G_PASSWORD": "x", "TJRR_PROJUDI_2FA_DATA": "JBSWY3DPEHPK3PXP"}


def response(status=200, text="", location=""):
    return SimpleNamespace(
        status_code=status, headers={"Location": location} if location else {}, text=text, content=text.encode(), url=""
    )


class Wired(unittest.TestCase):
    """TJRR stays unwired (files end the session); its adapter is tested as it would run."""

    def setUp(self):
        wired = dataclasses.replace(portals.PORTALS[KEY], wired=True)
        patcher = mock.patch.dict(portals.PORTALS, {KEY: wired})
        patcher.start()
        self.addCleanup(patcher.stop)


class Session:
    def __init__(self, home=HOME):
        self.home, self.calls, self.posts, self.logged = home, [], [], False

    def _answer(self, method, url, data=None):
        self.calls.append((method, url))
        if method == "POST":
            self.posts.append(sorted(data))
            if "otp" in data:
                self.logged = True
                result = response(302, location=APP + "tjpr/autenticacao.do?code=C&state=S")
            else:
                result = response(200, OTP)
        elif url == ENTRY:
            # Live: the callback sends back to the home page's link, which then shows the menu.
            result = (
                response(200, MENU) if self.logged else response(302, location=SSO + "protocol/openid-connect/auth")
            )
        elif url.startswith(SSO):
            result = response(200, LOGIN)
        elif url.startswith(APP + "tjpr/autenticacao.do?code="):
            result = response(302, location=ENTRY)
        elif url == APP + tjpr.tjam.DESK:
            result = response(200, '<a href="usuario/logon.do?actionType=logout">Sair</a>')
        elif url in (APP, APP + "home.do"):
            result = response(200, self.home)
        else:
            raise AssertionError(f"unexpected {method} {url}")
        result.url = url
        return result

    def get(self, url, **_kwargs):
        return self._answer("GET", url)

    def post(self, url, data=None, **_kwargs):
        return self._answer("POST", url, data)


class LoginTest(Wired):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)

    def test_the_home_link_carries_the_page_token_and_tjpr_s_servant_link_is_never_taken(self):
        config = portals.projudi(KEY)
        self.assertEqual(tjpr.entry_link(HOME, config), "/projudi/tjpr/autenticacao.do?_tj=abc123")
        tjpr_home = (
            '<li class="interno" onclick="document.location.href=\'/projudi/tjpr/autenticacao.do?_tj=999\';">'
            '<li class="externo" onclick="document.location.href=\'/projudi/autenticacao.do?_tj=abc\';">'
        )
        self.assertEqual(
            tjpr.entry_link(tjpr_home, portals.projudi("tjpr-projudi-1g")), "/projudi/autenticacao.do?_tj=abc"
        )
        self.assertIsNone(tjpr.entry_link("<p>manutenção</p>", config))

    def test_login_posts_password_then_one_code_and_keeps_the_add_menu(self):
        session = Session()
        tjpr.ADAPTER.login(KEY, session=session)
        self.assertIn(("GET", ENTRY), session.calls)
        self.assertEqual(session.posts, [["password", "username"], ["otp"]])  # never "remember me"
        self.assertEqual(
            tjpr.ADAPTER._entries(session, KEY),
            [
                ("", "Início", "/usuario/mesaAdvogado.do?_tj=1"),
                ("Ações 1º Grau", "Processos Ativos", "/processosAdvogado.do?_tj=2"),
                ("Intimações", "Novas (Aguardando Leitura)", "/processo/intimacaoAdvogado.do?_tj=3"),
            ],
        )

    def test_a_themed_authenticator_page_is_still_the_code_step(self):
        self.assertEqual(keycloak.classify_sso_page(OTP), "otp")
        self.assertEqual(keycloak.classify_sso_page(LOGIN), "login")


FIRST = "0000001-00.2026.8.23.0010"
SECOND = "0000002-00.2026.8.23.0010"


def desk_page(rows, total, *, lidas=None, citations=False):
    """The TJRR Mesa do advogado tab: intimações filter by ``lidas`` only, citações have no filter."""
    radios = (
        ""
        if citations
        else f'<input type="radio" name="lidas" value="false" {"checked" if lidas == "false" else ""}>'
        f'<input type="radio" name="lidas" value="true" {"checked" if lidas == "true" else ""}>'
    )
    header = (
        "<th>Processo/Recurso<br>Parte</th><th>Tipo<br>Data Envio</th><th>Prazo Leitura Autom.</th>"
        if citations
        else "<th>Processo/Recurso<br>Parte</th><th>Evento<br>Prazo</th><th>Data Envio<br>Último Dia</th>"
    )
    body = "".join(rows) or '<tr><td colspan="5">Nenhum registro encontrado</td></tr>'
    return f"""<html><form name="mesaAdvogadoForm" action="/projudi/usuario/mesaAdvogado.do?actionType=listaInicio">
<input type="hidden" name="selectedIcon" value="tabIntimacoes">{radios}
<table class="resultTable"><thead><tr>{header}<th>Inicio Prazo<br>Final Prazo</th><th></th></tr></thead>
<tbody>{body}</tbody></table><div class="navLeft">{total} registro(s) encontrado(s)</div></form></html>"""


def row(number, second, third, start="", end=""):
    return f"""<tr><td><a href="/projudi/processo.do?_tj=0a1b2c3d4e5f"> {number} </a><br><strong>PARTE</strong><br>
Vara</td><td>{second}</td><td>{third}</td><td>{start}<br>{end}</td>
<td><a href="/projudi/processo/intimacao.do?_tj=9f8e7d6c">Ver</a></td></tr>"""


class DeskTest(Wired):
    def routes(self):
        pages = {
            "false": desk_page([], 0, lidas="false"),
            "true": desk_page(
                [row(FIRST, "DECISÃO (15 dias úteis)", "18/11/2026<br>30/11/2026", "01/12/2026", "25/01/2027")],
                1,
                lidas="true",
            ),
            None: desk_page(
                [
                    row(SECOND, "Citação 20/11/2026", "30/11/2026"),  # deadline not started: awaiting ciência
                    row(FIRST, "Citação 01/11/2026", "11/11/2026", "12/11/2026", "20/01/2027"),
                ],
                2,
                citations=True,
            ),
        }

        def answer(method, url, **kwargs):
            data = kwargs.get("data") or {}
            return SimpleNamespace(
                status_code=200, headers={}, content=pages[data.get("lidas")].encode("latin-1"), url=url
            )

        session = mock.Mock()
        session.request.side_effect = answer
        return session

    def test_tjrr_reads_its_three_lists_without_a_destination_and_never_opens_one(self):
        session = self.routes()
        with mock.patch.object(tjpr.tjgo_desk, "today", return_value=tjpr.tjgo_desk.parse_date("30/11/2026")):
            result = tjpr.ADAPTER.list_intimations(session, KEY)
        sent = [call.kwargs["data"] for call in session.request.call_args_list]
        self.assertEqual(len(sent), len(tjpr.TJRR_DESK_LISTS))
        self.assertTrue(all("destinoIntimacao" not in data and "lidasCitacoes" not in data for data in sent))
        self.assertTrue(all("intimacao.do" not in call.args[1] for call in session.request.call_args_list))
        self.assertEqual(
            [(i["kind"], i["processNumber"], i["cienciaPendente"], i["situacao"]) for i in result["items"]],
            [
                ("intimação", FIRST, False, "prazo_correndo"),
                ("citação", SECOND, True, "aguardando_ciencia"),
                ("citação", FIRST, False, "prazo_correndo"),
            ],
        )
        self.assertEqual(result["awaitingCiencia"], {"processNumbers": [SECOND], "complete": True})
        self.assertEqual([summary["list"] for summary in result["desk"]], list(tjpr.TJRR_DESK_LISTS))

    def test_the_ciencia_check_counts_only_citacoes_whose_deadline_has_not_started(self):
        session = self.routes()
        with mock.patch.object(tjpr.ADAPTER, "_read_list", return_value={"rows": [], "complete": True}):
            numbers, complete = tjpr.ADAPTER._awaiting(session, KEY)
            self.assertEqual((numbers, complete), ({SECOND}, True))
            self.assertEqual(base.check_ciencia(tjpr.ADAPTER, session, KEY, FIRST)["estado"], "nenhuma")
            self.assertEqual(base.check_ciencia(tjpr.ADAPTER, session, KEY, SECOND)["estado"], "dada")
        # The "Aguardando Cumprimento" intimações are never read for the check.
        lidas = [call.kwargs["data"].get("lidas") for call in session.request.call_args_list]
        self.assertNotIn("true", lidas)

    def test_tjrr_has_every_desk_list_tool(self):
        self.assertIn(KEY, server.DESK)
        self.assertIn(KEY, server.LISTS)
        self.assertEqual(tjpr.desk_lists(KEY), tjpr.TJRR_DESK_LISTS)
        self.assertEqual(tjpr.desk_lists("tjpr-projudi-1g"), tjpr.DESK_LISTS)

    def test_tjrr_files_are_never_requested(self):
        session = mock.Mock()
        with self.assertRaises(tjpr.legacy.DocumentsBlocked):
            tjpr.ADAPTER.download(session, KEY, "54001", "0a1b2c3d4e5f6a7b8c9d")
        session.request.assert_not_called()


class RegistryTest(unittest.TestCase):
    def test_tjrr_stays_unwired_until_a_file_can_be_read(self):
        self.assertFalse(portals.PORTALS[KEY].wired)
        with self.assertRaisesRegex(server.NotSupported, "not implemented yet"):
            server.adapter_for(KEY)


if __name__ == "__main__":
    unittest.main()
