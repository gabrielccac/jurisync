"""TJSE Portal da Advocacia (tjnet) against SYNTHETIC pages.

The login answers follow the public login page's script (30/11/2026). The panel and its lists had not been seen logged
in: the HTML here is invented to exercise the menu choice and the table reading. Names, CPFs and numbers are invented.
"""

import asyncio
import hashlib
import io
import json
import os
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from mcp.server.mcpserver.exceptions import ToolError

from jurisync import portals, registry
from jurisync.connectors.tjnet import client, reads, server
from jurisync.core import ciencia, image_captcha
from jurisync.core.session_pool import LoginRejected, MissingLogin, SessionPool

FIXTURES = Path(__file__).parent / "fixtures"
HOST = "https://www.tjse.jus.br"
CPF = "12345678909"  # a fictitious CPF with valid check digits
PASSWORD = "0senha-exemplo"
ENV = {"TJSE_PORTALADV_USERNAME": "123.456.789-09", "TJSE_PORTALADV_PASSWORD": PASSWORD}
TWO_FACTOR = {"params2FA": "[advogada@exemplo.test, advogada@exemplo.test, invalido],[79900000000]"}


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def picture():
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGBA", (200, 50), (0, 0, 0, 0)).save(buffer, format="PNG")
    return buffer.getvalue()


class Response:
    def __init__(self, status=200, text="", content=None, headers=None):
        self.status_code = status
        self.text = text
        self.content = content if content is not None else text.encode("utf-8")
        self.headers = headers or {}


class FakeHttp:
    """Routes ``(METHOD, path)`` to answers (a list answers in turn) and records every request."""

    def __init__(self, routes):
        self.routes = {key: list(value) if isinstance(value, list) else value for key, value in routes.items()}
        self.requests = []
        self.closed = False

    def request(self, method, url, headers=None, data=None, **_):
        if self.closed:
            raise RuntimeError("SessionClosed: the HTTP session was used after close")
        path = urlsplit(url).path
        self.requests.append({"method": method, "url": url, "path": path, "data": data})
        answer = self.routes.get((method, path))
        if answer is None:
            raise AssertionError(f"unexpected request {method} {path}")
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        return answer

    def posts(self, path=None):
        return [item for item in self.requests if item["method"] == "POST" and (path is None or item["path"] == path)]

    def close(self):
        self.closed = True


def routes(extra=None):
    base = {
        ("GET", client.ENTRY): Response(text=fixture("synthetic_login.html")),
        ("POST", client.LOGIN): Response(text=json.dumps({"validaToken": "0"})),
        ("GET", client.HOME): Response(text=fixture("synthetic_painel.html")),
        ("POST", client.GENERATE): Response(text=json.dumps({"tokenIdentificacaoEmail": "tok-exemplo"})),
        ("POST", client.VALIDATE): Response(text=""),
        ("GET", "/tjnet/portaladv/relintimacoes.wsp"): Response(text=fixture("synthetic_intimacoes.html")),
        ("GET", "/tjnet/portaladv/meusprocessos.wsp"): Response(text=fixture("synthetic_meus_processos.html")),
    }
    base.update(extra or {})
    return base


def solved(http, portal):
    return "123456"


class Base(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, ENV, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        client._pending.clear()
        self.addCleanup(client._pending.clear)
        self.portal = portals.get(client.PORTAL)

    def login(self, http, **options):
        return client.login(http_factory=lambda: http, solve=solved, **options)


class PortalTests(Base):
    def test_registered_once(self):
        self.assertEqual(self.portal.system, "tjnet")
        self.assertEqual(self.portal.login_url, HOST + "/portaldoadvogado/")
        self.assertEqual(self.portal.env_name("USERNAME"), "TJSE_PORTALADV_USERNAME")
        self.assertEqual(registry.of_portal(client.PORTAL).name, "tjnet")
        self.assertNotIn(self.portal, portals.for_process("0000101-11.2025.8.25.0001"))

    def test_password_is_the_pages_md5(self):
        self.assertEqual(client.password_hash(PASSWORD), hashlib.md5(PASSWORD.encode()).hexdigest())

    def test_emails_as_the_page_reads_them(self):
        self.assertEqual(client.emails_of(TWO_FACTOR["params2FA"]), ("advogada@exemplo.test",))
        self.assertEqual(client.masked_email("advogada@exemplo.test"), "a***@exemplo.test")

    def test_guard(self):
        allowed = (
            ("GET", HOST + "/portaldoadvogado/"),
            ("GET", HOST + "/tjnet/Captcha.jpg"),
            ("GET", HOST + "/tjnet/portaladv/relintimacoes.wsp?tmp.tipo=1"),
            ("POST", HOST + client.LOGIN),
            ("POST", HOST + client.VALIDATE),
        )
        for method, url in allowed:
            self.assertEqual(client.guard(self.portal, method, url), url)
        refused = (
            ("GET", "https://www.exemplo.test/tjnet/portaladv/index.wsp"),
            ("GET", "http://www.tjse.jus.br/tjnet/portaladv/index.wsp"),
            ("GET", HOST + ":8443/tjnet/portaladv/index.wsp"),
            ("GET", HOST + "/tjnet/portaladv/logout.wsp"),
            ("GET", HOST + "/tjnet/portaladv/alterarsenha.wsp"),
            ("GET", HOST + "/tjnet/portaladv/peticionamento.wsp"),
            ("GET", HOST + "/tjnet/portaladv/darciencia.wsp"),
            ("GET", HOST + "/tjnet/portaladv/intimacoes.wsp?tmp.acao=tomar%20ci%C3%AAncia"),
            ("GET", HOST + "/tjnet/portaladv/visualizarintimacao.wsp?id=1"),
            ("GET", HOST + "/tjnet/portaladv/abrirprocesso.wsp"),
            ("GET", HOST + "/tjnet/portaladv/ler.wsp"),
            ("GET", HOST + "/tjnet/portaladv/marcarlida.wsp"),
            ("GET", HOST + "/tjnet/portaladv/intimacao.wsp?tmp.lida=S"),
            ("GET", HOST + "/portal/consultas/x.wsp"),
            ("POST", HOST + "/tjnet/portaladv/index.wsp"),
            ("PUT", HOST + client.LOGIN),
        )
        for method, url in refused:
            with self.subTest(url=url), self.assertRaises(client.UnsafeRequest):
                client.guard(self.portal, method, url)


class LoginTests(Base):
    def test_login_without_second_factor_posts_the_password_once(self):
        http = FakeHttp(routes())
        session = self.login(http)
        (posted,) = http.posts()
        self.assertEqual(posted["path"], client.LOGIN)
        self.assertEqual(
            posted["data"],
            {"tmp.cpf": CPF, "tmp.senha": hashlib.md5(PASSWORD.encode()).hexdigest(), "tmp.valorcaptcha": "123456"},
        )
        self.assertIn("Meus Processos", session.home.html)

    def test_mailed_code_is_awaited_without_sending_the_password_again(self):
        http = FakeHttp(routes({("POST", client.LOGIN): Response(text=json.dumps(TWO_FACTOR))}))
        with self.assertRaises(client.CodeRequired) as raised:
            self.login(http)
        self.assertEqual(raised.exception.reason, "code_required")
        self.assertIn("a***@exemplo.test", str(raised.exception))
        self.assertNotIn("advogada@", str(raised.exception))
        self.assertEqual(
            json.loads(http.posts(client.GENERATE)[0]["data"]),
            {"listaEmails": ["advogada@exemplo.test"], "listaNumeroCelular": []},
        )
        self.assertFalse(http.closed)
        with self.assertRaises(client.CodeRequired):
            self.login(http)  # no code yet: nothing is sent
        self.assertEqual(len(http.posts()), 2)
        client.submit_code(" 4321 ")
        session = self.login(http)
        self.assertEqual(len(http.posts(client.LOGIN)), 1)
        self.assertEqual(
            json.loads(http.posts(client.VALIDATE)[0]["data"]),
            {"tokenIdentificacao": "tok-exemplo", "tokenValidacao": "4321", "cpf": CPF},
        )
        self.assertIn("Meus Processos", session.home.html)
        with self.assertRaises(ValueError):
            client.submit_code("4321")  # nothing waits any more

    def test_terminal_login_asks_the_code(self):
        http = FakeHttp(routes({("POST", client.LOGIN): Response(text=json.dumps(TWO_FACTOR))}))
        asked = []
        session = self.login(http, ask_code=lambda emails: asked.append(emails) or "9876")
        self.assertEqual(asked, [("a***@exemplo.test",)])
        self.assertEqual(json.loads(http.posts(client.VALIDATE)[0]["data"])["tokenValidacao"], "9876")
        self.assertEqual(session.home.url, HOST + client.HOME)

    def test_a_wrong_code_ends_the_waiting_login(self):
        http = FakeHttp(
            routes(
                {
                    ("POST", client.LOGIN): Response(text=json.dumps(TWO_FACTOR)),
                    ("POST", client.VALIDATE): Response(401),
                }
            )
        )
        with self.assertRaises(client.CodeRequired):
            self.login(http)
        client.submit_code("0000")
        with self.assertRaises(LoginRejected) as raised:
            self.login(http)
        self.assertEqual(raised.exception.reason, "otp_refused")
        self.assertTrue(http.closed)
        self.assertEqual(client._pending, {})

    def test_an_expired_code_is_reported_and_only_the_next_call_logs_in_again(self):
        now = [1000.0]
        first = FakeHttp(routes({("POST", client.LOGIN): Response(text=json.dumps(TWO_FACTOR))}))
        with self.assertRaises(client.CodeRequired):
            self.login(first, clock=lambda: now[0])
        now[0] += client.CODE_TTL + 1
        with self.assertRaises(client.CodeExpired) as late:
            client.submit_code("4321", clock=lambda: now[0])
        self.assertIn("código expirado", str(late.exception))
        self.assertTrue(first.closed)
        with self.assertRaises(ValueError):
            client.submit_code("4321", clock=lambda: now[0])  # nothing waits any more
        second = FakeHttp(routes({("POST", client.LOGIN): Response(text=json.dumps(TWO_FACTOR))}))
        with self.assertRaises(client.CodeRequired) as again:
            self.login(second, clock=lambda: now[0])
        self.assertNotIsInstance(again.exception, client.CodeExpired)
        self.assertEqual((len(first.posts(client.LOGIN)), len(second.posts(client.LOGIN))), (1, 1))

    def test_an_expired_code_on_a_read_does_not_log_in(self):
        now = [1000.0]
        http = FakeHttp(routes({("POST", client.LOGIN): Response(text=json.dumps(TWO_FACTOR))}))
        with self.assertRaises(client.CodeRequired):
            self.login(http, clock=lambda: now[0])
        now[0] += client.CODE_TTL + 1
        with self.assertRaises(client.CodeExpired) as raised:
            client.login(http_factory=lambda: self.fail("no new login on the expired call"), clock=lambda: now[0])
        self.assertIn("código expirado", str(raised.exception))
        self.assertEqual(raised.exception.reason, "code_required")

    def test_the_session_stays_open_after_every_kind_of_login(self):
        cases = (
            ("no code", routes(), {}),
            (
                "terminal",
                routes({("POST", client.LOGIN): Response(text=json.dumps(TWO_FACTOR))}),
                {"ask_code": lambda e: "9876"},
            ),
        )
        for name, answers, options in cases:
            with self.subTest(name):
                http = FakeHttp(answers)
                session = self.login(http, **options)
                self.assertFalse(http.closed)
                self.assertEqual(reads.list_processes(session)["returned"], 3)
        http = FakeHttp(routes({("POST", client.LOGIN): Response(text=json.dumps(TWO_FACTOR))}))
        with self.assertRaises(client.CodeRequired):
            self.login(http)
        client.submit_code("4321")
        session = self.login(http)
        self.assertFalse(http.closed)
        self.assertEqual(reads.list_intimacoes(session)["returned"], 2)

    def test_refusals_are_not_retried(self):
        cases = (
            ({"dados_incorretos": True, "msg": "CPF ou senha inválidos"}, "credentials_refused"),
            ({"dados_incorretos": True, "msg": "Captcha inválido"}, "captcha"),
            ({"msg_oab_suspensa": "suspensa", "msg": "x"}, "blocked"),
            ({"erro": "falha no CPF 123.456.789-09"}, "credentials_refused"),
        )
        for answer, reason in cases:
            with self.subTest(reason=reason):
                http = FakeHttp(routes({("POST", client.LOGIN): Response(text=json.dumps(answer))}))
                with self.assertRaises(LoginRejected) as raised:
                    self.login(http)
                self.assertEqual(raised.exception.reason, reason)
                self.assertNotIn("456.789", str(raised.exception))
                self.assertEqual(len(http.posts()), 1)
                self.assertTrue(http.closed)

    def test_missing_login_sends_nothing(self):
        with mock.patch.dict(os.environ, {"TJSE_PORTALADV_PASSWORD": ""}), self.assertRaises(MissingLogin):
            client.login(http_factory=lambda: self.fail("no request without a login"))

    def test_captcha_is_answered_only_when_two_readings_agree(self):
        http = FakeHttp({("GET", client.CAPTCHA): Response(content=picture())})
        model = iter(["111111", "222222", "333333", "333333"])
        code = client.read_captcha(
            http, self.portal, read_locally=lambda png, length: None, read_with_model=lambda png, length: next(model)
        )
        self.assertEqual(code, "333333")
        self.assertEqual(len(http.requests), 2)

    def test_captcha_never_agreeing_sends_no_password(self):
        http = FakeHttp({("GET", client.CAPTCHA): Response(content=picture())})
        model = iter(str(number) * 6 for number in range(9))
        with self.assertRaises(image_captcha.UnreadableCaptcha):
            client.read_captcha(
                http,
                self.portal,
                read_locally=lambda png, length: None,
                read_with_model=lambda png, length: next(model),
            )
        self.assertEqual(len(http.requests), client.CAPTCHA_PICTURES)
        self.assertEqual(http.posts(), [])

    def test_captcha_picture_gets_a_white_background(self):
        from PIL import Image

        image = Image.open(io.BytesIO(client.captcha_png(picture())))
        self.assertEqual(image.mode, "RGB")
        self.assertEqual(image.getpixel((0, 0)), (255, 255, 255))


class ReadTests(Base):
    def session(self):
        http = FakeHttp(routes())
        return self.login(http), http

    def test_panel_lists_only_entries_the_guard_accepts(self):
        session, _ = self.session()
        labels = [entry["label"] for entry in reads.home(session)["menu"]]
        self.assertIn("Meus Processos", labels)
        for refused in (
            "Sair",
            "Alterar Senha",
            "Peticionamento Eletrônico",
            "Link externo",
            "Ajuda",
            "Tomar Ciência das Intimações",
            "Visualizar Intimação Pendente",
            "Intimações em aberto",  # its URL gives ciência
        ):
            self.assertNotIn(refused, labels)
        panel = json.dumps(reads.home(session))
        self.assertNotIn("12345678909", panel)
        self.assertIn('"/tjnet/portaladv/relintimacoes.wsp"', panel)

    def test_intimacoes_are_listed_never_opened(self):
        session, http = self.session()
        before = len(http.requests)
        result = reads.list_intimacoes(session)
        self.assertEqual([item["path"] for item in http.requests[before:]], ["/tjnet/portaladv/relintimacoes.wsp"])
        self.assertEqual(result["returned"], 2)
        self.assertEqual(
            [item["processNumber"] for item in result["intimacoes"]],
            ["0000101-11.2025.8.25.0001", "0000202-22.2024.8.25.0002"],
        )
        self.assertNotIn("456.789", json.dumps(result, ensure_ascii=False))
        self.assertEqual(result["ciencia"]["estado"], ciencia.PENDING)
        self.assertEqual(len(result["ciencia"]["intimacoes"]), 2)

    def test_processes_filtered_by_party(self):
        session, _ = self.session()
        result = reads.list_processes(session)
        self.assertEqual((result["returned"], result["recognized"]), (3, True))
        found = reads.list_processes(session, "joao ficticio")
        self.assertEqual([item["processNumber"] for item in found["processes"]], ["0000202-22.2024.8.25.0002"])
        self.assertEqual(reads.list_processes(session, "0303")["returned"], 1)

    def test_a_panel_without_the_entry_says_what_it_has(self):
        session, _ = self.session()
        session.home = client.Page(session.home.url, '<a href="/tjnet/portaladv/outro.wsp">Outro</a>')
        with self.assertRaises(reads.NotRecognized) as raised:
            reads.list_intimacoes(session)
        self.assertIn("Outro", str(raised.exception))

    def test_back_to_the_login_page_is_an_expired_session(self):
        session, http = self.session()
        http.routes[("GET", client.HOME)] = Response(302, headers={"location": "/portaldoadvogado/"})
        self.assertIsNone(client.refresh(client.PORTAL, session))


class ServerTests(Base):
    def test_a_read_that_needs_the_code_says_so_and_the_code_finishes_it(self):
        http = FakeHttp(routes({("POST", client.LOGIN): Response(text=json.dumps(TWO_FACTOR))}))
        pool = SessionPool(
            login=lambda portal: client.login(portal, http_factory=lambda: http, solve=solved),
            refresh=client.refresh,
            close=lambda session: session.close(),
        )
        with mock.patch.object(server, "sessions", pool):
            app = server.create_server()
            with self.assertRaises(ToolError) as raised:
                asyncio.run(app.call_tool("tjnet_list_intimacoes", {}))
            self.assertIn("[code_required]", str(raised.exception))
            asyncio.run(app.call_tool("tjnet_verify_login_code", {"code": "4321"}))
            result = asyncio.run(app.call_tool("tjnet_list_intimacoes", {}))
        self.assertFalse(result.is_error)
        self.assertEqual(len(http.posts(client.LOGIN)), 1)
        self.assertEqual(result.structured_content["ciencia"]["estado"], ciencia.PENDING)


if __name__ == "__main__":
    unittest.main()
