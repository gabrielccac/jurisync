"""TJSE Portal da Advocacia (tjnet) against SYNTHETIC pages.

The login answers follow the public login page's script (30/11/2026); the frameset, the process search and the API's
JSON follow what was seen logged in on 01/12/2026, rebuilt by hand. Names, CPFs, numbers and tokens are invented.
"""

import asyncio
import base64
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from mcp.server.mcpserver.exceptions import ToolError

from jurisync import portals, registry
from jurisync.connectors.tjnet import client, process, reads, server
from jurisync.core import ciencia, image_captcha
from jurisync.core.errors import InputError, NotFound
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

    def json(self):
        return json.loads(self.text)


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
        self.requests.append({"method": method, "url": url, "path": path, "data": data, "headers": headers or {}})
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
        ("GET", client.HOME): Response(text=fixture("synthetic_frameset.html")),
        ("GET", client.MENU): Response(text=fixture("synthetic_painel.html")),
        ("POST", client.GENERATE): Response(text=json.dumps({"tokenIdentificacaoEmail": "tok-exemplo"})),
        ("POST", client.VALIDATE): Response(text=""),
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
        self.assertNotIn(self.portal, portals.for_process("0000101-00.2025.8.25.0001"))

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
            ("POST", HOST + client.SEARCH + "?tmp_origem=2"),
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
        self.assertIn("downFrame", session.home.html)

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
        self.assertIn("downFrame", session.home.html)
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
                self.assertIn("Meus Processos", [entry["label"] for entry in reads.home(session)["menu"]])
        http = FakeHttp(routes({("POST", client.LOGIN): Response(text=json.dumps(TWO_FACTOR))}))
        with self.assertRaises(client.CodeRequired):
            self.login(http)
        client.submit_code("4321")
        session = self.login(http)
        self.assertFalse(http.closed)
        self.assertTrue(reads.home(session)["menu"])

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

    def test_captcha_unreadable_reply_moves_to_the_next_picture(self):
        http = FakeHttp({("GET", client.CAPTCHA): Response(content=picture())})
        replies = iter(["Não consigo ler", "444444", "444444"])

        def read_with_model(png, length):
            reply = next(replies)
            return image_captcha.parse_reply(reply, length)

        code = client.read_captcha(
            http, self.portal, read_locally=lambda png, length: None, read_with_model=read_with_model
        )
        self.assertEqual(code, "444444")
        self.assertEqual(len(http.requests), 2)
        self.assertEqual(http.posts(), [])

    def test_captcha_unreadable_on_every_picture_sends_no_password(self):
        http = FakeHttp({("GET", client.CAPTCHA): Response(content=picture())})

        def read_with_model(png, length):
            raise image_captcha.UnreadableCaptcha("CAPTCHA model reply is not a 6-character code")

        with self.assertRaises(image_captcha.UnreadableCaptcha):
            client.read_captcha(
                http, self.portal, read_locally=lambda png, length: None, read_with_model=read_with_model
            )
        self.assertEqual(len(http.requests), client.CAPTCHA_PICTURES)
        self.assertEqual(http.posts(), [])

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

    def test_the_menu_is_read_from_the_frame_of_a_frameset_panel(self):
        session, http = self.session()
        before = len(http.requests)
        reads.home(session)
        self.assertEqual([item["path"] for item in http.requests[before:]], [client.MENU])

    def test_a_panel_without_frames_is_its_own_menu(self):
        session, http = self.session()
        session.home = client.Page(session.home.url, '<a href="/tjnet/portaladv/outro.wsp">Outro</a>')
        before = len(http.requests)
        self.assertEqual(reads.home(session)["menu"], [{"label": "Outro", "path": "/tjnet/portaladv/outro.wsp"}])
        self.assertEqual(http.requests[before:], [])

    def test_back_to_the_login_page_is_an_expired_session(self):
        session, http = self.session()
        http.routes[("GET", client.HOME)] = Response(302, headers={"location": "/portaldoadvogado/"})
        self.assertIsNone(client.refresh(client.PORTAL, session))

    def test_refresh_detects_expiry_even_when_index_wsp_answers_200(self):
        for expired in (
            Response(302, headers={"location": "/tjnet/sessaoExpirou.wsp?wi.redirect=EXEMPLO"}),
            Response(403),
        ):
            with self.subTest(status=expired.status_code):
                session, http = self.session()
                http.routes[("GET", client.SEARCH_FORM)] = expired
                with mock.patch.object(client, "forget_session") as forget:
                    self.assertIsNone(client.refresh(client.PORTAL, session))
                forget.assert_called_once_with(client.PORTAL)

    def test_restore_session_drops_disk_file_on_sessao_expirou_and_keeps_it_on_503(self):
        class CookieJarHttp(FakeHttp):
            def __init__(self, answers):
                super().__init__(answers)
                self.cookies = mock.Mock()

        folder = self.enterContext(tempfile.TemporaryDirectory())
        with mock.patch.dict(os.environ, {"TJNET_SESSION_DIR": folder}):
            session_path = client.session_file(self.portal)
            session_path.parent.mkdir(parents=True, exist_ok=True)
            saved = {
                "portal": client.PORTAL,
                "cookies": [
                    {
                        "name": "JSESSIONID",
                        "value": "expirado",
                        "domain": "www.tjse.jus.br",
                        "path": "/",
                        "secure": True,
                    }
                ],
            }
            session_path.write_text(json.dumps(saved), encoding="utf-8")
            expired_http = CookieJarHttp(
                routes({("GET", client.SEARCH_FORM): Response(302, headers={"location": "/tjnet/sessaoExpirou.wsp"})})
            )
            self.assertIsNone(client.restore_session(self.portal, http_factory=lambda: expired_http))
            self.assertFalse(session_path.exists())
            self.assertTrue(expired_http.closed)

            session_path.write_text(json.dumps(saved), encoding="utf-8")
            down_http = CookieJarHttp(routes({("GET", client.SEARCH_FORM): Response(503)}))
            with self.assertRaises(client.TjnetError):
                client.restore_session(self.portal, http_factory=lambda: down_http)
            self.assertTrue(session_path.exists())
            self.assertTrue(down_http.closed)

            ok_http = CookieJarHttp(routes({("GET", client.SEARCH_FORM): Response(text="<form></form>")}))
            restored = client.restore_session(self.portal, http_factory=lambda: ok_http)
            self.assertIsNotNone(restored)
            self.assertEqual(len(ok_http.requests), 2)


NUMBER = "0000101-00.2025.8.25.0001"
API = f"/api/v1/processos/{NUMBER}"
DOCUMENT = "0f0e0d0c-0b0a-4909-8807-060504030201"


def token(exp=4_000_000_000, user="Fulana"):
    """A JWT shaped like the portal's (invented claims); only ``exp`` is read."""

    def part(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    return f"{part({'alg': 'HS256'})}.{part({'exp': exp, 'name': user, 'sub': CPF})}.assinatura-ficticia"


def search_page(jwt):
    return Response(text=fixture("synthetic_busca_processo.html").replace("JWT_PLACEHOLDER", jwt))


def main_page(jwt):
    return Response(text=fixture("synthetic_main.html").replace("JWT_PLACEHOLDER", jwt))


PROCESS = {
    "numeroUnico": NUMBER,
    "classe": {"id": 7, "descricao": "Procedimento Comum Cível"},
    "classeCNJ": {"id": 7, "descricao": "Procedimento Comum Cível"},
    "materia": {"id": 1, "descricao": "Cível"},
    "acao": {"id": 2, "descricao": "Indenização"},
    "assuntos": [{"id": 1, "descricao": "Empréstimo consignado", "assuntoPrincipal": True}],
    "competencia": {"id": 3, "descricao": "1ª Vara Cível de Exemplo", "comarca": {"id": 4, "descricao": "Exemplo"}},
    "ultimoDestino": {"id": 5, "descricao": "Gabinete"},
    "dataDistribuicao": "2025-03-01",
    "dataJulgamento": None,
    "valorCausa": 1000.5,
    "virtual": True,
    "sigiloso": False,
    "processoPartes": [1, 2],
}
PARTIES = {
    1: {
        "tipo": {"id": 1, "descricao": "Autor"},
        "parte": {
            "nome": "MARIA FICTICIA",
            "numeroCpfCnpj": CPF,
            "email": "maria@exemplo.test",
            "dataNascimento": "1970-01-01",
            "nomeMae": "MAE FICTICIA",
        },
        "endereco": {"logradouro": "Rua Exemplo", "numero": "1"},
        "advogados": [{"advogado": {"nome": "ADVOGADA EXEMPLO", "oab": "1234", "ufOab": "SE", "cpf": CPF}}],
    },
    2: {
        "tipo": {"id": 2, "descricao": "Réu"},
        "parte": {"razaoSocial": "BANCO EXEMPLO SA", "numeroCpfCnpj": "11222333000181"},
        "advogados": [],
    },
}
MOVEMENTS = [
    {
        "id": 10,
        "data": "2025-03-01",
        "hora": "09:00:00",
        "texto": "Distribuído",
        "anexos": True,
        "tipoMovimento": {"descricao": "Distribuição"},
        "destino": {"descricao": "Cartório"},
    },
    {
        "id": 11,
        "data": "2025-04-02",
        "hora": "10:30:00",
        "texto": "<b>Despacho</b> proferido",
        "anexos": False,
        "tipoMovimento": {"descricao": "Despacho"},
        "tipoMovimentoCNJ": {"descricao": "Mero expediente"},
    },
]
ATTACHMENTS = [
    {
        "id": 1,
        "hash": DOCUMENT,
        "nomeArquivo": "inicial.pdf",
        "tipo": {"descricao": "Petição Inicial"},
        "data": "2025-03-01",
    }
]


def api_routes(jwt=None, *, main_token=True):
    jwt = jwt or token()
    page = f"<html><body><p>Processo {NUMBER}</p><p>{'Texto da petição inicial. ' * 40}</p></body></html>"
    return routes(
        {
            ("GET", client.MAIN): main_page(jwt if main_token else ""),
            ("GET", client.SEARCH_FORM): Response(text="<form></form>"),
            ("POST", client.SEARCH): search_page(jwt),
            ("GET", API): Response(text=json.dumps(PROCESS)),
            ("GET", f"{API}/partes/1"): Response(text=json.dumps(PARTIES[1])),
            ("GET", f"{API}/partes/2"): Response(text=json.dumps(PARTIES[2])),
            ("GET", f"{API}/movimentos"): Response(text=json.dumps(MOVEMENTS)),
            ("GET", f"{API}/movimentos/10/anexos"): Response(text=json.dumps(ATTACHMENTS)),
            ("GET", f"/v1/documentos/{DOCUMENT}"): Response(text=page, headers={"content-type": "text/html"}),
        }
    )


class ProcessTests(Base):
    def session(self, answers=None):
        http = FakeHttp(answers or api_routes())
        return self.login(http), http

    def test_limited_read_only_fetches_the_newest_attachment_list(self):
        answers = api_routes()
        answers[("GET", f"{API}/movimentos")] = Response(
            text=json.dumps([MOVEMENTS[0], {**MOVEMENTS[1], "anexos": True}])
        )
        answers[("GET", f"{API}/movimentos/11/anexos")] = Response(text=json.dumps(ATTACHMENTS))
        session, http = self.session(answers)
        result = process.get_process(session, NUMBER, True, include_parties=False, max_document_movements=1)
        self.assertNotIn("parties", result)
        self.assertIn("documentsTruncated", result)
        self.assertEqual([item["movementId"] for item in result["documents"]], [11])
        self.assertEqual(sum("/anexos" in item["url"] for item in http.requests), 1)
        self.assertFalse(any("/partes/" in item["url"] for item in http.requests))

    def test_process_parties_and_movements(self):
        session, http = self.session()
        result = process.get_process(session, NUMBER.replace("-", "").replace(".", ""))
        self.assertEqual(result["number"], NUMBER)
        self.assertEqual(
            (result["class"], result["court"], result["district"]),
            ("Procedimento Comum Cível", "1ª Vara Cível de Exemplo", "Exemplo"),
        )
        self.assertEqual(result["subjects"], [{"name": "Empréstimo consignado", "main": True}])
        self.assertEqual(result["flags"], ["electronic"])
        author, defendant = result["parties"]
        self.assertEqual((author["pole"], author["role"], author["taxId"]), ("active", "Autor", "123.***.***-09"))
        self.assertEqual(author["lawyers"], [{"name": "ADVOGADA EXEMPLO", "oab": "1234/SE"}])
        self.assertEqual(
            (defendant["pole"], defendant["name"], defendant["taxId"]),
            ("passive", "BANCO EXEMPLO SA", "11222333000181"),
        )
        self.assertEqual([item["movementId"] for item in result["movements"]], [11, 10])  # newest first
        self.assertEqual(result["movements"][0]["description"], "Despacho proferido")
        self.assertEqual(result["movements"][0]["date"], "2025-04-02T10:30:00")
        self.assertNotIn("documents", result)
        shown = json.dumps(result, ensure_ascii=False)
        for private in ("maria@exemplo.test", "1970-01-01", "MAE FICTICIA", "Rua Exemplo", "456.789", CPF):
            self.assertNotIn(private, shown)
        api = [item for item in http.requests if "jus.br/api" in item["url"]]
        self.assertTrue(api)
        for item in api:
            self.assertTrue(item["headers"]["Authorization"].startswith("Bearer "))

    def test_documents_are_listed_from_the_movements_that_have_files(self):
        session, http = self.session()
        result = process.get_process(session, NUMBER, include_documents=True)
        self.assertEqual(result["documentCount"], 1)
        self.assertEqual(
            result["documents"][0],
            {
                "documentId": DOCUMENT,
                "movementId": 10,
                "name": "inicial.pdf",
                "type": "Petição Inicial",
                "date": "2025-03-01",
            },
        )
        self.assertNotIn(f"{API}/movimentos/11/anexos", [item["path"] for item in http.requests])

    def test_one_main_read_gives_the_token_for_every_read_without_search(self):
        session, http = self.session()
        process.get_process(session, NUMBER)
        process.get_process(session, NUMBER)
        mains = [item for item in http.requests if item["path"] == client.MAIN]
        self.assertEqual(len(mains), 1)
        self.assertEqual(mains[0]["headers"]["Referer"], self.portal.url(client.INDEX2))
        self.assertEqual(http.posts(client.SEARCH), [])

    def test_falls_back_to_search_when_main_has_empty_oauth_token(self):
        session, http = self.session(api_routes(main_token=False))
        process.get_process(session, NUMBER)
        process.get_process(session, NUMBER)
        self.assertEqual(len([item for item in http.requests if item["path"] == client.MAIN]), 1)
        (search,) = http.posts(client.SEARCH)
        self.assertEqual(search["data"]["TMP_NPRO"], NUMBER)
        self.assertEqual(search["data"]["g-recaptcha-response"], "")

    def test_an_expiring_token_is_renewed_before_use(self):
        session, http = self.session(api_routes(token(exp=1000)))
        client.api_token(session, NUMBER, clock=lambda: 0)
        client.api_token(session, NUMBER, clock=lambda: 1000 - client.TOKEN_MARGIN + 1)
        self.assertEqual(len([item for item in http.requests if item["path"] == client.MAIN]), 2)
        self.assertEqual(client.token_expiry("nao-e-um-jwt"), 0.0)

    def test_a_refused_token_gets_one_new_main_read(self):
        first_jwt = token(exp=4_000_000_000, user="Fulana1")
        second_jwt = token(exp=4_000_003_600, user="Fulana2")
        for status in (401, 403):
            with self.subTest(status=status):
                answers = api_routes(first_jwt)
                answers[("GET", client.MAIN)] = [main_page(first_jwt), main_page(second_jwt)]
                answers[("GET", API)] = [Response(status), Response(text=json.dumps(PROCESS))]
                session, http = self.session(answers)
                self.assertEqual(process.get_process(session, NUMBER)["number"], NUMBER)
                self.assertEqual(len([item for item in http.requests if item["path"] == client.MAIN]), 2)
                self.assertEqual(http.posts(client.SEARCH), [])
                api_auths = [item["headers"]["Authorization"] for item in http.requests if item["path"] == API]
                self.assertEqual(api_auths, [f"Bearer {first_jwt}", f"Bearer {second_jwt}"])

    def test_expired_main_token_falls_back_to_search(self):
        fresh_jwt = token(exp=4_000_000_000, user="Valido")
        for exp in (0, 100):
            with self.subTest(exp=exp):
                expired_jwt = token(exp=exp, user="Vencido")
                answers = api_routes(fresh_jwt)
                answers[("GET", client.MAIN)] = main_page(expired_jwt)
                session, http = self.session(answers)
                self.assertEqual(process.get_process(session, NUMBER)["number"], NUMBER)
                self.assertEqual(len(http.posts(client.SEARCH)), 1)
                api_auths = [item["headers"]["Authorization"] for item in http.requests if item["path"] == API]
                self.assertEqual(api_auths, [f"Bearer {fresh_jwt}"])

    def test_repeated_refused_main_token_falls_back_to_search(self):
        stale_jwt = token(exp=4_000_000_000, user="Recusado")
        fallback_jwt = token(exp=4_000_003_600, user="Busca")
        for status in (401, 403):
            with self.subTest(status=status):
                answers = api_routes(fallback_jwt)
                answers[("GET", client.MAIN)] = main_page(stale_jwt)
                answers[("GET", API)] = [Response(status), Response(text=json.dumps(PROCESS))]
                session, http = self.session(answers)
                self.assertEqual(process.get_process(session, NUMBER)["number"], NUMBER)
                self.assertEqual(len([item for item in http.requests if item["path"] == client.MAIN]), 2)
                self.assertEqual(len(http.posts(client.SEARCH)), 1)
                api_auths = [item["headers"]["Authorization"] for item in http.requests if item["path"] == API]
                self.assertEqual(api_auths, [f"Bearer {stale_jwt}", f"Bearer {fallback_jwt}"])

    def test_commented_or_string_oauth_token_in_main_is_ignored(self):
        fake_jwt = token(exp=4_000_000_000, user="Exemplo")
        real_jwt = token(exp=4_000_003_600, user="Real")
        script_with_noise = (
            "<html><head>"
            f"<!-- <script>sessionStorage.setItem(\"OAuth Token\",'{fake_jwt}');</script> -->"
            "<script>"
            f"// sessionStorage.setItem(\"OAuth Token\",'{fake_jwt}');\n"
            f"/* sessionStorage.setItem(\"OAuth Token\",'{fake_jwt}'); */\n"
            f'var ex1 = \'sessionStorage.setItem("OAuth Token", "{fake_jwt}")\';\n'
            f"var ex2 = \"sessionStorage.setItem('OAuth Token', '{fake_jwt}')\";\n"
            f"var ex3 = `sessionStorage.setItem(\"OAuth Token\", '{fake_jwt}')`;\n"
            f'var ex4 = \'quebra \\\n sessionStorage.setItem("OAuth Token", "{fake_jwt}")\';\n'
            f"var ex5 = \"quebra \\\r\n sessionStorage.setItem('OAuth Token', '{fake_jwt}')\";\n"
            "var url = 'https://www.tjse.jus.br';\n"
            f"sessionStorage.setItem(\"OAuth Token\",'{real_jwt}');\n"
            "</script></head><body></body></html>"
        )
        answers = api_routes(token(exp=4_000_007_200, user="Busca"))
        answers[("GET", client.MAIN)] = Response(text=script_with_noise)
        session, http = self.session(answers)
        self.assertEqual(process.get_process(session, NUMBER)["number"], NUMBER)
        self.assertEqual(http.posts(client.SEARCH), [])
        api_auths = [item["headers"]["Authorization"] for item in http.requests if item["path"] == API]
        self.assertEqual(api_auths, [f"Bearer {real_jwt}"])

    def test_malformed_links_in_search_do_not_break_fallback(self):
        real_jwt = token(exp=4_000_003_600, user="Busca")
        answers = api_routes(main_token=False)
        answers[("POST", client.SEARCH)] = Response(
            text=(
                "<html>"
                '<a href="https://[">quebrado</a>'
                f'<a href="https://materializacao-api.tjse.jus.br:99999/app/materializacao/{NUMBER}/">porta</a>'
                f'<a href="https://materializacao-api.tjse.jus.br/app/materializacao/{NUMBER}/{real_jwt}">ok</a>'
                "</html>"
            )
        )
        session, http = self.session(answers)
        self.assertEqual(process.get_process(session, NUMBER)["number"], NUMBER)
        api_auths = [item["headers"]["Authorization"] for item in http.requests if item["path"] == API]
        self.assertEqual(api_auths, [f"Bearer {real_jwt}"])

    def test_a_search_without_the_viewer_link_is_not_found(self):
        answers = api_routes(main_token=False)
        answers[("POST", client.SEARCH)] = Response(text="<html><p>Processo não encontrado</p></html>")
        session, _ = self.session(answers)
        with self.assertRaises(NotFound):
            process.get_process(session, NUMBER)

    def test_a_search_with_an_empty_materializacao_token_is_an_error_not_not_found(self):
        for href in (
            f"https://materializacao-api.tjse.jus.br/app/materializacao/{NUMBER}/",
            f"https://materializacao-api.tjse.jus.br/app/materializacao/{NUMBER}/?origem=2",
            f"https://materializacao-api.tjse.jus.br/app/materializacao/{NUMBER}/#topo",
        ):
            with self.subTest(href=href):
                answers = api_routes(main_token=False)
                answers[("POST", client.SEARCH)] = Response(
                    text=f'<html><a href="{href}">[Processo Materializado]</a></html>'
                )
                session, _ = self.session(answers)
                with self.assertRaises(client.TjnetError):
                    process.get_process(session, NUMBER)

    def test_a_search_answered_with_the_login_page_is_an_expired_session(self):
        cases = (
            (("GET", client.MAIN), Response(302, headers={"location": client.ENTRY})),
            (("GET", client.MAIN), Response(302, headers={"location": "/tjnet/sessaoExpirou.wsp?wi.redirect=X"})),
            (("GET", client.MAIN), Response(403)),
            (
                ("GET", client.MAIN),
                Response(content="<html><body>Sua sessão expirou.</body></html>".encode("latin-1")),
            ),
            (("POST", client.SEARCH), Response(302, headers={"location": client.ENTRY})),
            (("POST", client.SEARCH), Response(302, headers={"location": "/tjnet/sessaoExpirou.wsp?wi.redirect=X"})),
            (("POST", client.SEARCH), Response(403)),
            (("POST", client.SEARCH), Response(text="<html><body>Sua sessão expirou.</body></html>")),
            (
                ("POST", client.SEARCH),
                Response(content="<html><body>Sua sessão expirou.</body></html>".encode("latin-1")),
            ),
            (("POST", client.SEARCH), Response(text="<html><body>Sua sess&atilde;o expirou.</body></html>")),
            (
                ("GET", client.SEARCH_FORM),
                Response(302, headers={"location": "/tjnet/sessaoExpirou.wsp?wi.redirect=X"}),
            ),
            (("GET", client.SEARCH_FORM), Response(403)),
            (
                ("GET", client.SEARCH_FORM),
                Response(content="<html><body>Sua sessão expirou.</body></html>".encode("latin-1")),
            ),
        )
        for route, answer in cases:
            with self.subTest(route=route, status=answer.status_code):
                answers = api_routes(main_token=(route == ("GET", client.MAIN)))
                answers[route] = answer
                session, _ = self.session(answers)
                with (
                    mock.patch.object(client, "forget_session") as forget,
                    self.assertRaises(client.TjnetSessionExpired),
                ):
                    process.get_process(session, NUMBER)
                forget.assert_called_once_with(client.PORTAL)

    def test_redirect_to_another_host_named_sessao_expirou_is_still_refused(self):
        cases = (
            (("GET", client.MAIN), "https://evil.example/tjnet/sessaoExpirou.wsp"),
            (("GET", client.MAIN), "javascript:/tjnet/sessaoExpirou.wsp"),
            (("GET", client.SEARCH_FORM), "https://evil.example/tjnet/sessaoExpirou.wsp"),
            (("GET", client.SEARCH_FORM), "javascript:/tjnet/sessaoExpirou.wsp"),
            (("GET", client.SEARCH_FORM), "https://user:pass@www.tjse.jus.br/tjnet/sessaoExpirou.wsp"),
            (("POST", client.SEARCH), "https://evil.example/tjnet/sessaoExpirou.wsp"),
            (("POST", client.SEARCH), "http://www.tjse.jus.br/tjnet/sessaoExpirou.wsp"),
        )
        for route, location in cases:
            with self.subTest(route=route, location=location):
                answers = api_routes(main_token=(route == ("GET", client.MAIN)))
                answers[route] = Response(302, headers={"location": location})
                session, _ = self.session(answers)
                with self.assertRaises(client.UnsafeRequest):
                    process.get_process(session, NUMBER)

    def test_only_tjse_numbers_are_asked(self):
        session, http = self.session()
        before = len(http.requests)
        for wrong in ("0000101-00.2025.8.26.0001", "123", "0000101-00.2025.4.05.0001"):
            with self.subTest(wrong=wrong), self.assertRaises(InputError):
                process.get_process(session, wrong)
        with self.assertRaises(InputError):
            process.read_documents(session, NUMBER, ["../etc/passwd"])
        self.assertEqual(len(http.requests), before)

    def test_api_guard(self):
        allowed = (
            f"{client.LEGACY_API}/processos/{NUMBER}",
            f"{client.LEGACY_API}/processos/{NUMBER}/movimentos",
            f"{client.LEGACY_API}/processos/{NUMBER}/movimentos/12/anexos",
            f"{client.LEGACY_API}/processos/{NUMBER}/partes/3",
            f"{client.DOCUMENT_API}/documentos/{DOCUMENT}",
        )
        for url in allowed:
            self.assertEqual(client.api_guard(url), url)
        refused = (
            f"http://integracao-legado.tjse.jus.br/api/v1/processos/{NUMBER}",
            f"https://materializacao-api.tjse.jus.br/v1/materializacoes/{NUMBER}",
            f"{client.LEGACY_API}/processos/{NUMBER}/movimentos/12/integras",
            f"{client.LEGACY_API}/processos/0000101-00.2025.8.26.0001",
            f"{client.LEGACY_API}/processos/{NUMBER}?x=1",
            f"{client.DOCUMENT_API}/documentos/{DOCUMENT}/../x",
            f"https://exemplo.test/api/v1/processos/{NUMBER}",
        )
        for url in refused:
            with self.subTest(url=url), self.assertRaises(client.UnsafeRequest):
                client.api_guard(url)

    def test_documents_are_read_and_saved_with_the_ciencia_block(self):
        session, _ = self.session()
        folder = self.enterContext(tempfile.TemporaryDirectory())
        with mock.patch.dict(os.environ, {"JURISYNC_DOCUMENTS_DIR": folder}):
            number, (read,), block = process.read_documents(session, NUMBER, [DOCUMENT])
            self.assertEqual((number, read["documentId"], read["format"]), (NUMBER, DOCUMENT, "html"))
            self.assertIn("Texto da petição inicial", read["text"])
            self.assertEqual(block["estado"], ciencia.UNKNOWN)
            self.assertIn("DJEN", block["aviso"])
            saved = process.download_document(session, NUMBER, DOCUMENT)
            self.assertEqual((saved["saved"], saved["savedAs"]), (True, "00001010020258250001_0f0e0d0c.html"))
            self.assertEqual(saved["ciencia"]["estado"], ciencia.UNKNOWN)
            self.assertTrue((Path(folder) / saved["savedAs"]).is_file())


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
                asyncio.run(app.call_tool("tjnet_get_panel", {}))
            self.assertIn("[code_required]", str(raised.exception))
            asyncio.run(app.call_tool("tjnet_verify_login_code", {"code": "4321"}))
            result = asyncio.run(app.call_tool("tjnet_get_panel", {}))
        self.assertFalse(result.is_error)
        self.assertEqual(len(http.posts(client.LOGIN)), 1)
        self.assertIn("Meus Processos", [entry["label"] for entry in result.structured_content["menu"]])

    def test_expired_session_on_get_process_triggers_new_login_instead_of_unsafe_request(self):
        expired_http = FakeHttp(
            routes(
                {
                    ("GET", client.MAIN): Response(
                        302, headers={"location": "/tjnet/sessaoExpirou.wsp?wi.redirect=EXEMPLO"}
                    ),
                    ("GET", client.SEARCH_FORM): Response(
                        302, headers={"location": "/tjnet/sessaoExpirou.wsp?wi.redirect=EXEMPLO"}
                    ),
                }
            )
        )
        fresh_http = FakeHttp(routes({("POST", client.LOGIN): Response(text=json.dumps(TWO_FACTOR))}))
        sessions_list = [
            client.Session(
                expired_http, self.portal, client.Page(self.portal.url(client.HOME), fixture("synthetic_frameset.html"))
            ),
        ]

        def login_or_restore(portal):
            if sessions_list:
                return sessions_list.pop(0)
            return client.login(portal, http_factory=lambda: fresh_http, solve=solved)

        pool = SessionPool(login=login_or_restore, refresh=client.refresh, close=lambda session: session.close())
        with mock.patch.object(server, "sessions", pool), mock.patch.object(client, "forget_session") as forget:
            app = server.create_server()
            with self.assertRaises(ToolError) as raised:
                asyncio.run(app.call_tool("tjnet_get_process", {"process_number": "0000101-00.2025.8.25.0001"}))
        self.assertIn("[code_required]", str(raised.exception))
        self.assertNotIn("is not a page the connector reads", str(raised.exception))
        forget.assert_called_once_with(client.PORTAL)

    def test_expired_menu_on_get_panel_forgets_disk_session_and_relogins(self):
        expired_http = FakeHttp(
            routes({("GET", client.MENU): Response(302, headers={"location": "/tjnet/sessaoExpirou.wsp"})})
        )
        fresh_http = FakeHttp(routes({("POST", client.LOGIN): Response(text=json.dumps(TWO_FACTOR))}))
        sessions_list = [
            client.Session(
                expired_http,
                self.portal,
                client.Page(self.portal.url(client.HOME), fixture("synthetic_frameset.html")),
            )
        ]

        def login_or_restore(portal):
            if sessions_list:
                return sessions_list.pop(0)
            return client.login(portal, http_factory=lambda: fresh_http, solve=solved)

        pool = SessionPool(login=login_or_restore, refresh=client.refresh, close=lambda session: session.close())
        with mock.patch.object(server, "sessions", pool), mock.patch.object(client, "forget_session") as forget:
            app = server.create_server()
            with self.assertRaises(ToolError) as raised:
                asyncio.run(app.call_tool("tjnet_get_panel", {}))
        self.assertIn("[code_required]", str(raised.exception))
        forget.assert_called_once_with(client.PORTAL)

    def test_expired_redirect_during_login_open_panel_does_not_post_password_twice(self):
        http = FakeHttp(routes({("GET", client.HOME): Response(302, headers={"location": "/tjnet/sessaoExpirou.wsp"})}))
        pool = SessionPool(
            login=lambda portal: client.login(portal, http_factory=lambda: http, solve=solved),
            refresh=client.refresh,
            close=lambda session: session.close(),
        )
        with mock.patch.object(server, "sessions", pool):
            app = server.create_server()
            with self.assertRaises(ToolError):
                asyncio.run(app.call_tool("tjnet_get_panel", {}))
        self.assertEqual(len(http.posts(client.LOGIN)), 1)


if __name__ == "__main__":
    unittest.main()
