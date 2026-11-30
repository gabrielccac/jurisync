"""Tucujuris (TJAP) connector against SYNTHETIC API answers.

The fixtures follow the JSON contract read from the portal's public bundles (``js/ds.js``, ``servicos/*.js`` and the
Knockout templates that bind each field). No authenticated answer was captured: the live login of 2026-11-16 stopped
at "Essa conta de usuário não existe" (a CPF was configured; lawyers log in with OAB + seccional). Names and numbers
here are invented.
"""

import asyncio
import json
import os
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from mcp.client.client import Client

from jurisync import portals
from jurisync.connectors.tucujuris import client, process, server
from jurisync.core import credentials
from jurisync.core.session_pool import LoginRejected, SessionPool

FIXTURES = Path(__file__).parent / "fixtures"
HOST = "https://tucujuris.tjap.jus.br"
N1, N2, N3 = "0000101-11.2025.8.03.0001", "0000202-22.2024.8.03.0002", "0000303-33.2020.8.03.0001"
OTP_SECRET = "JBSWY3DPEHPK3PXP"  # the public example secret, not a real one
ENV = {
    "TJAP_TUCUJURIS_USERNAME": "OAB/AP 1234",
    "TJAP_TUCUJURIS_PASSWORD": "synthetic-password",
    "TJAP_TUCUJURIS_2FA_DATA": f"otpauth://totp/Tucujuris?secret={OTP_SECRET}",
}
PDF = b"%PDF-1.4\n% synthetic\n"


def fixture(name):
    return (FIXTURES / f"{name}.json").read_bytes()


class Response:
    def __init__(self, status=200, body=b"", content_type="application/json; charset=UTF-8", headers=None):
        self.status_code = status
        self.content = body
        self.headers = {"content-type": content_type, **(headers or {})}
        self.text = body.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.content)

    def iter_content(self, chunk_size=65536):
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start : start + chunk_size]

    def close(self):
        pass


class FakeHttp:
    """Routes ``(METHOD, path)`` to answers; a list answers in turn. Records every request."""

    def __init__(self, routes):
        self.routes = {key: list(value) if isinstance(value, list) else value for key, value in routes.items()}
        self.requests = []
        self.closed = False

    def request(self, method, url, params=None, json=None, headers=None, **_):
        parts = urlsplit(url)
        self.requests.append(
            {"method": method, "path": parts.path, "params": list(params or []), "json": json, "headers": headers or {}}
        )
        answer = self.routes.get((method, parts.path))
        if answer is None:
            raise AssertionError(f"unexpected request {method} {parts.path}")
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if callable(answer):
            answer = answer(params)
        return answer if isinstance(answer, Response) else Response(body=fixture(answer))

    def get(self, url, params=None, headers=None, **options):
        return self.request("GET", url, params=params, headers=headers, **options)

    def close(self):
        self.closed = True

    def calls(self, path):
        return [item for item in self.requests if item["path"] == path]


def api(path):
    return "/api/" + path


def comunicacoes_route(params):
    situacao = dict(params or []).get("situacao")
    return "comunicacoes_porprocesso" if situacao == "porprocesso" else "comunicacoes_naolidas"


def routes(overrides=None):
    base = {
        ("GET", "/pages/login/login.html"): Response(body=b"<html>login</html>", content_type="text/html"),
        ("POST", api("publico/login")): "login",
        ("POST", api("usuario/segundo-fator-verificar")): "code_ok",
        ("GET", api("usuario/buscar-varas-disponiveis")): "varas",
        ("GET", api("usuario/segundo-fator-situacao")): "situacao",
        ("GET", api("publico/buscar-passe-captcha")): "passe",
        ("GET", api("autos/buscar-autos-pesssoa-esta-envolvida")): lambda params: (
            "envolvido_1" if dict(params).get("situacao_processo") == "1" else "envolvido_0"
        ),
        ("GET", api("publico/buscar-detalhes-autos-consulta-publica")): "detalhes",
        ("GET", api("publico/buscar-anexos-processo-consulta-publica")): "anexos",
        ("GET", api("publico/buscar-anexos-movimento-consulta-publica")): "anexos_movimento",
        ("GET", api("publico/download-anexo-movimento-consulta-publica")): Response(
            body=PDF, content_type="application/pdf"
        ),
        ("GET", api("comunicacoes-processuais/buscar-comunicacoes")): comunicacoes_route,
        ("GET", api("comunicacoes-processuais/buscar-periodos-comunicacoes")): "periodos",
        ("GET", api("comunicacoes-processuais/buscar-tipos-comunicacao-periodo")): "tipos",
    }
    base.update(overrides or {})
    return base


class Base(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, ENV, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def login(self, overrides=None):
        self.http = FakeHttp(routes(overrides))
        # 10 s into a 30 s window: the code is used at once.
        return client.login(http_factory=lambda: self.http, clock=lambda: 1_800_000_010.0, sleep=lambda _: None)


class RegistryTest(unittest.TestCase):
    def test_portal_is_registered_but_never_guessed_from_a_number(self):
        portal = portals.tucujuris("tjap-tucujuris")
        self.assertEqual((portal.system, portal.tribunal, portal.env_prefix), ("tucujuris", "TJAP", "TJAP_TUCUJURIS"))
        self.assertEqual(portal.login_url, f"{HOST}/pages/login/login.html")
        self.assertNotIn(portal, portals.for_process(N1))
        self.assertIn(portals.PORTALS["tjap-1g"], portals.for_process(N1))
        self.assertIs(portals.for_host("tucujuris.tjap.jus.br"), portal)
        self.assertEqual(portals.keys("tucujuris"), ("tjap-tucujuris",))


class GuardTest(unittest.TestCase):
    def test_marking_a_comunicacao_read_is_refused_for_every_method(self):
        for method in ("POST", "GET", "PUT", "DELETE"):
            with self.subTest(method=method), self.assertRaisesRegex(client.UnsafeRequest, "ciência"):
                client.guard(method, "/comunicacoes-processuais/processar-comunicacao")

    def test_only_the_login_posts_and_the_read_gets_pass(self):
        self.assertEqual(client.guard("POST", "publico/login"), "publico/login")
        self.assertEqual(
            client.guard("GET", "comunicacoes-processuais/buscar-comunicacoes"),
            "comunicacoes-processuais/buscar-comunicacoes",
        )
        for method, path in (
            ("POST", "comunicacoes-processuais/buscar-comunicacoes"),
            ("GET", "publico/login"),
            ("POST", "usuario/segundo-fator-resetar"),
            ("POST", "usuario/definir-acesso-vara"),
            ("POST", "publico/seguir-processo"),
            ("POST", "peticao/protocolar"),
            ("PUT", "usuario/segundo-fator-situacao"),
        ):
            with self.subTest(method=method, path=path), self.assertRaises(client.UnsafeRequest):
                client.guard(method, path)

    def test_a_refused_request_is_never_sent(self):
        http = FakeHttp({})
        session = client.Session(http, "tok-synthetic-0123456789abcdef", client.config())
        with self.assertRaises(client.UnsafeRequest):
            client.call(
                http, session.portal, "POST", client.CIENCIA, body={"autos_pessoa_intimacao_id": 1}, token=session.token
            )
        self.assertEqual(http.requests, [])

    def test_login_names(self):
        for value, expected in (
            ("1234AP", "1234AP"), ("OAB/AP 1234", "1234AP"), ("1234/ap", "1234AP"), ("AP-01234", "1234AP"),
            ("529.982.247-25", "52998224725"), ("52998224725", "52998224725"), ("pessoa@example.com", "pessoa@example.com"),
        ):  # fmt: skip
            with self.subTest(value=value):
                self.assertEqual(client.login_name(value), expected)


class LoginTest(Base):
    def test_login_sends_the_credentials_once_then_the_code_with_the_token(self):
        session = self.login()
        self.assertEqual(session.token, "tok-synthetic-0123456789abcdef")
        (login,) = self.http.calls(api("publico/login"))
        self.assertEqual(
            login["json"], {"login": "1234AP", "senha": "synthetic-password", "permanente": False, "fonte": "tucujuris"}
        )
        self.assertNotIn("Auth-Token", login["headers"])
        (code,) = self.http.calls(api("usuario/segundo-fator-verificar"))
        self.assertRegex(code["json"]["codigo"], r"^\d{6}$")
        self.assertEqual(code["headers"]["Auth-Token"], session.token)
        self.assertTrue(code["headers"]["Tucujuris-Front-Url"].startswith(f"{HOST}/pages/"))
        self.assertEqual([r["method"] for r in self.http.requests].count("POST"), 2)

    def test_refused_credentials_are_login_rejected_and_close_the_session(self):
        with self.assertRaisesRegex(LoginRejected, "não existe"):
            self.login({("POST", api("publico/login")): "login_refused"})
        self.assertEqual(len(self.http.calls(api("publico/login"))), 1)
        self.assertEqual(self.http.calls(api("usuario/segundo-fator-verificar")), [])
        self.assertTrue(self.http.closed)

    def test_refused_code_is_login_rejected(self):
        with self.assertRaisesRegex(LoginRejected, "authenticator code of the account 'Tucujuris'") as refused:
            self.login({("POST", api("usuario/segundo-fator-verificar")): "code_refused"})
        self.assertEqual(refused.exception.reason, "otp_refused")
        self.assertNotIn(OTP_SECRET, str(refused.exception))
        self.assertEqual(len(self.http.calls(api("usuario/segundo-fator-verificar"))), 1)

    def test_the_account_label_hides_e_mail_users_and_numbers(self):
        for account, expected in (
            ({"issuer": "Tucujuris", "name": "1234AP"}, "Tucujuris"),
            ({"name": "pessoa.sintetica@example.com"}, "***@example.com"),
            ({"issuer": "", "name": "52998224725"}, "***********"),
            ({}, "(sem rótulo)"),
        ):
            with self.subTest(account=account):
                self.assertEqual(client.account_label(account), expected)

    def test_a_code_sent_by_email_is_never_guessed(self):
        email = Response(
            body=b'{"status":"OK","dados":{"situacao":"verificacao_pendente","segundo_fator_metodo":"email"}}'
        )
        with self.assertRaisesRegex(LoginRejected, "e-mail"):
            self.login({("GET", api("usuario/segundo-fator-situacao")): email})
        self.assertEqual(self.http.calls(api("usuario/segundo-fator-verificar")), [])
        self.assertTrue(self.http.closed)

    def test_cloudflare_challenge_stops_before_the_credentials(self):
        challenge = Response(403, b"<html>Just a moment...</html>", "text/html", {"cf-mitigated": "challenge"})
        with self.assertRaises(client.HumanVerificationRequired):
            self.login({("GET", "/pages/login/login.html"): challenge})
        self.assertEqual(self.http.calls(api("publico/login")), [])

    def test_missing_authenticator_fails_before_any_request(self):
        self.http = FakeHttp({})
        with mock.patch.dict(os.environ, {"TJAP_TUCUJURIS_2FA_DATA": ""}), self.assertRaises(client.MissingCredentials):
            client.login(http_factory=lambda: self.http)
        self.assertEqual(self.http.requests, [])

    def test_enrolment_or_password_change_is_never_done(self):
        for flag, message in (
            ({"situcao_segundo_fator": "configuracao_pendente"}, "enroll"),
            ({"requer_trocar_senha": "x"}, "password"),
        ):
            data = json.loads(fixture("login"))
            data["dados"].update(flag)
            with self.subTest(flag=flag), self.assertRaisesRegex(LoginRejected, message):
                self.login({("POST", api("publico/login")): Response(body=json.dumps(data).encode())})
            self.assertEqual(self.http.calls(api("usuario/segundo-fator-verificar")), [])

    def test_code_near_the_end_of_its_window_waits_for_the_next(self):
        account = client.otp_account(client.config())
        waits = []
        client.fresh_code(account, clock=lambda: 1_800_000_027.0, sleep=waits.append)
        self.assertEqual(waits, [4.0])

    def test_refresh_drops_an_expired_token(self):
        session = self.login()
        self.assertIs(client.refresh(client.PORTAL, session), session)
        self.http.routes[("GET", api("usuario/segundo-fator-situacao"))] = Response(
            401, b'{"status":"ERRO","mensagem":"x"}'
        )
        self.assertIsNone(client.refresh(client.PORTAL, session))


class ReadTest(Base):
    def setUp(self):
        super().setUp()
        self.session = self.login()

    def assert_read_only(self):
        posts = [item["path"] for item in self.http.requests if item["method"] != "GET"]
        self.assertEqual(posts, [api("publico/login"), api("usuario/segundo-fator-verificar")])

    def test_list_processes_keeps_active_and_archived_apart(self):
        active = server.list_processes(self.session, False, None)
        self.assertEqual([item["number"] for item in active["processes"]], [N1, N2])
        first = active["processes"][0]
        self.assertEqual(first["court"], "1ª VARA CÍVEL DE MACAPÁ")
        self.assertEqual(first["nextDeadline"]["purpose"], "MANIFESTAÇÃO")
        self.assertEqual(
            first["parties"][0],
            {"name": "PARTE AUTORA SINTÉTICA", "role": "REQUERENTE", "pole": "active", "main": True},
        )
        self.assertNotIn("000.000.000-00", json.dumps(active, ensure_ascii=False))
        archived = server.list_processes(self.session, True, None)
        self.assertEqual([item["number"] for item in archived["processes"]], [N3])
        self.assertEqual(server.list_processes(self.session, False, "empresa ré")["count"], 2)
        self.assertEqual(server.list_processes(self.session, False, "00002022220248030002")["count"], 1)
        self.assert_read_only()

    def test_list_processes_uses_the_common_envelope_and_iso_dates(self):
        active = server.list_processes(self.session, False, None)
        self.assertEqual((active["returned"], active["total"], active["next"], active["count"]), (2, 2, None, 2))
        first = active["processes"][0]
        self.assertEqual((first["processNumber"], first["number"]), (N1, N1))
        self.assertEqual(first["lastMovement"]["date"], "2026-11-10T14:22:00")
        self.assertEqual(first["lastMovement"]["dateText"], "2026-11-10 14:22:00")
        self.assertEqual(first["nextDeadline"]["date"], "2026-11-25T23:59:59")
        filtered = server.list_processes(self.session, False, "00002022220248030002")
        self.assertEqual(
            (filtered["returned"], filtered["total"]), (1, None)
        )  # a local filter hides the portal's count

    def test_processes_beyond_the_answer_budget_come_with_next_offset(self):
        with mock.patch.object(server, "BUDGET", 6_000):
            first = server.list_processes(self.session, False, None)
            self.assertEqual(
                ([item["processNumber"] for item in first["processes"]], first["next"]), ([N1], {"offset": 1})
            )
            self.assertEqual((first["returned"], first["count"]), (1, 2))  # count stays the old total for one cycle
            rest = server.list_processes(self.session, False, None, **first["next"])
        self.assertEqual(([item["processNumber"] for item in rest["processes"]], rest["next"]), ([N2], None))
        self.assertEqual(rest["total"], 2)

    def test_get_process_flags_the_movement_of_an_unread_comunicacao(self):
        data, files, pending = process.load_process(self.session, N1, allow_pending=True)
        result = server._public_process((data, files, pending), True)
        self.assertEqual(result["number"], N1)
        self.assertEqual([m["movementId"] for m in result["movements"]], ["7003", "7002", "7001"])
        self.assertTrue(result["movements"][0]["pendingCiencia"])
        self.assertNotIn("pendingCiencia", result["movements"][1])  # its comunicação was read
        self.assertEqual(result["pendingCienciaMovements"], ["7003"])
        self.assertEqual(result["parties"][0]["lawyers"], "ADVOGADO SINTÉTICO (1234AP)")
        documents = {item["documentId"]: item for item in result["documents"]}
        self.assertTrue(documents["9004"]["pendingCiencia"])
        self.assertTrue(documents["9005"]["outsideTucujuris"])
        self.assertNotIn("_autos", result)
        self.assertEqual(result["ciencia"]["estado"], "pendente")
        self.assertEqual([item["movementId"] for item in result["ciencia"]["intimacoes"]], ["7003"])
        dumped = json.dumps(result)
        for internal in ("tj_autos_anexo", "nome_campo", "chave_consumo", "tok-synthetic"):
            self.assertNotIn(internal, dumped)
        (lookup,) = self.http.calls(api("comunicacoes-processuais/buscar-comunicacoes"))
        self.assertEqual(dict(lookup["params"]), {"situacao": "porprocesso", "numero_unico": N1})
        self.assert_read_only()

    def test_a_process_with_an_unread_comunicacao_is_refused_before_anything_is_opened(self):
        before = len(self.http.requests)
        with self.assertRaisesRegex(process.CienciaPending, "acknowledgeCiencia=true") as refused:
            process.load_process(self.session, N1)
        self.assertEqual(refused.exception.ciencia["estado"], "pendente")
        self.assertIn("nada dele foi aberto", refused.exception.ciencia["aviso"])
        self.assertEqual([item["movementId"] for item in refused.exception.ciencia["intimacoes"]], ["7003"])
        sent = [item["path"] for item in self.http.requests[before:]]
        self.assertEqual(sent, [api("comunicacoes-processuais/buscar-comunicacoes")])
        self.assert_read_only()

    def test_a_process_without_unread_comunicacoes_opens_with_ciencia_nenhuma(self):
        self.http.routes[("GET", api("comunicacoes-processuais/buscar-comunicacoes"))] = "comunicacoes_lidas"
        data, files, pending = process.load_process(self.session, N1)
        result = server._public_process((data, files, pending), True)
        self.assertEqual(result["ciencia"], {"estado": "nenhuma"})
        self.assertEqual(result["pendingCienciaMovements"], [])

    def test_the_lock_fails_closed_on_an_unexpected_comunicacoes_layout(self):
        for dados in (None, {}, {"erro": "x"}, "texto", {"comunicacoes": []}, ["texto"]):
            with self.subTest(dados=dados):
                body = json.dumps({"ambiente": "producao", "status": "OK", "dados": dados}).encode()
                self.http.routes[("GET", api("comunicacoes-processuais/buscar-comunicacoes"))] = Response(body=body)
                for read in (
                    lambda: process.load_process(self.session, N1),
                    lambda: process.load_process(self.session, N1, allow_pending=True),
                    lambda: process.read_documents(self.session, N1, ["9003"]),
                ):
                    with self.assertRaisesRegex(client.TucujurisError, "could not be checked"):
                        read()
        self.assertEqual(self.http.calls(api("publico/buscar-detalhes-autos-consulta-publica")), [])
        self.assertEqual(self.http.calls(api("publico/download-anexo-movimento-consulta-publica")), [])
        self.assert_read_only()

    def test_unread_comunicacoes_of_another_process_do_not_count(self):
        self.assertEqual(process.pending_comunicacoes(self.session, N2), [])

    def test_documents_of_a_pending_movement_open_only_when_acknowledged(self):
        with self.assertRaises(process.CienciaPending):
            process.read_documents(self.session, N1, ["9003", "9004"])
        with self.assertRaisesRegex(process.CienciaPending, "acknowledgeCiencia=true") as refused:
            process.download_document(self.session, N1, "9004")
        self.assertEqual(refused.exception.ciencia["estado"], "pendente")
        self.assertEqual(self.http.calls(api("publico/download-anexo-movimento-consulta-publica")), [])
        with mock.patch.object(process, "extract_document_text", return_value=("extracted", "Ato sintético")):
            _, documents, ciencia = process.read_documents(self.session, N1, ["9004"], acknowledge_ciencia=True)
        self.assertEqual(documents[0]["extractionStatus"], "extracted")
        self.assertEqual(ciencia["estado"], "dada")
        self.assertEqual([item["movementId"] for item in ciencia["intimacoes"]], ["7003"])
        self.assert_read_only()  # the comunicação is not marked as read

    def test_parties_carry_their_pole_and_masked_cpfs(self):
        data = json.loads(fixture("detalhes"))
        details = data["dados"]
        details["cabecalho"]["partes"][0]["nome"] = "PESSOA SINTÉTICA CPF 529.982.247-25"
        details["cabecalho"]["partes"].append(
            {"nome": "TERCEIRO SINTÉTICO", "desc_tipo_parte": "TERCEIRO", "tipo_parte": 2}
        )
        details["capa"][0]["nomeparte"] = "PESSOA SINTÉTICA CPF 529.982.247-25"
        details["capa"][0]["nome_adv"] = "ADVOGADO SINTÉTICO (1234AP) 529.982.247-25"
        details["capa"].append({"tipoparte": "TERCEIRO", "nomeparte": "TERCEIRO SINTÉTICO"})
        details["cabecalho"]["partes"][1]["tipo_parte"] = " 1"  # a number sent as text is the same pole
        self.http.routes[("GET", api("publico/buscar-detalhes-autos-consulta-publica"))] = Response(
            body=json.dumps(data).encode()
        )
        result, _, _ = process.load_process(self.session, N1, allow_pending=True)
        self.assertEqual([(item.get("pole"), item["role"]) for item in result["parties"]], [
            ("active", "REQUERENTE"), ("passive", "REQUERIDO"), ("other", "TERCEIRO"),
        ])  # fmt: skip
        self.assertEqual(result["parties"][0]["name"], "PESSOA SINTÉTICA CPF 529.***.***-25")
        self.assertEqual(result["parties"][0]["lawyers"], "ADVOGADO SINTÉTICO (1234AP) 529.***.***-25")
        self.assertNotIn("982", json.dumps(result["parties"]))

    def test_reads_check_the_comunicacoes_before_opening_the_process(self):
        before = len(self.http.requests)
        for read in (
            lambda: process.read_documents(self.session, N1, ["9003"]),
            lambda: process.download_document(self.session, N1, "9001"),
        ):
            with self.assertRaisesRegex(process.CienciaPending, "Nothing of the process was opened") as refused:
                read()
            self.assertEqual(refused.exception.ciencia["estado"], "pendente")
        sent = {item["path"] for item in self.http.requests[before:]}
        self.assertEqual(sent, {api("comunicacoes-processuais/buscar-comunicacoes")})
        self.http.routes[("GET", api("comunicacoes-processuais/buscar-comunicacoes"))] = "comunicacoes_lidas"
        with mock.patch.object(process, "extract_document_text", return_value=("extracted", "Decisão sintética")):
            _, documents, ciencia = process.read_documents(self.session, N1, ["9003"])
        self.assertEqual((documents[0]["extractionStatus"], ciencia), ("extracted", {"estado": "nenhuma"}))
        self.assert_read_only()

    def test_a_file_without_a_movement_is_held_while_a_comunicacao_is_unread(self):
        result = server._public_process(process.load_process(self.session, N1, allow_pending=True), True)
        documents = {item["documentId"]: item for item in result["documents"]}
        self.assertTrue(documents["9006"]["pendingCiencia"])
        self.assertNotIn("pendingCiencia", documents["9003"])
        with self.assertRaisesRegex(process.CienciaPending, "unread comunicação"):
            process.read_documents(self.session, N1, ["9006"])
        self.assertEqual(self.http.calls(api("publico/download-anexo-movimento-consulta-publica")), [])
        with mock.patch.object(process, "extract_document_text", return_value=("extracted", "Certidão sintética")):
            _, _, ciencia = process.read_documents(self.session, N1, ["9006"], acknowledge_ciencia=True)
        self.assertEqual(ciencia["estado"], "dada")
        self.assertEqual([item["movementId"] for item in ciencia["intimacoes"]], ["7003"])
        self.assert_read_only()

    def test_an_unread_comunicacao_without_a_movement_holds_every_file(self):
        data = json.loads(fixture("comunicacoes_porprocesso"))
        del data["dados"][0]["id_movimento_origem"]
        self.http.routes[("GET", api("comunicacoes-processuais/buscar-comunicacoes"))] = Response(
            body=json.dumps(data).encode()
        )
        with self.assertRaisesRegex(process.CienciaPending, "unread comunicação"):
            process.download_document(self.session, N1, "9003")
        self.assertEqual(self.http.calls(api("publico/download-anexo-movimento-consulta-publica")), [])
        with mock.patch.object(process, "extract_document_text", return_value=("extracted", "Decisão sintética")):
            _, _, ciencia = process.read_documents(self.session, N1, ["9003"], acknowledge_ciencia=True)
        self.assertEqual(ciencia["estado"], "dada")
        self.assert_read_only()

    def test_read_documents_downloads_by_the_index_never_by_caller_input(self):
        with mock.patch.object(process, "extract_document_text", return_value=("extracted", "Decisão sintética")):
            number, documents, ciencia = process.read_documents(self.session, N1, ["9003"], acknowledge_ciencia=True)
        self.assertEqual(number, N1)
        self.assertEqual(ciencia["estado"], "pendente")  # 9004's movement has an unread comunicação, not opened
        self.assertEqual([item["movementId"] for item in ciencia["intimacoes"]], ["7003"])
        self.assertIn("marca a comunicação como lida", ciencia["aviso"])
        self.assertEqual(documents[0]["extractionStatus"], "extracted")
        self.assertEqual(documents[0]["format"], "pdf")
        (download,) = self.http.calls(api("publico/download-anexo-movimento-consulta-publica"))
        self.assertEqual(
            dict(download["params"]), {"nome_tabela": "tj_autos_anexo", "id_tabela": "9003", "nome_campo": "arquivo"}
        )
        self.assertEqual(download["headers"]["Auth-Token"], self.session.token)
        with self.assertRaisesRegex(ValueError, "not in this process"):
            process.read_documents(self.session, N1, ["123456"], acknowledge_ciencia=True)
        self.assert_read_only()

    def test_a_login_page_instead_of_a_file_is_an_expired_session(self):
        with mock.patch.object(process, "extract_document_text", return_value=("session_expired", "")):
            with self.assertRaises(client.TucujurisSessionExpired):
                process.read_documents(self.session, N1, ["9003"], acknowledge_ciencia=True)
            with self.assertRaises(client.TucujurisSessionExpired):
                process.download_document(self.session, N1, "9003", acknowledge_ciencia=True)

    def test_media_outside_tucujuris_is_not_fetched(self):
        number, documents, _ = process.read_documents(self.session, N1, ["9005"], acknowledge_ciencia=True)
        self.assertEqual(documents[0]["extractionStatus"], "outside_tucujuris")
        self.assertEqual(self.http.calls(api("publico/download-anexo-movimento-consulta-publica")), [])

    def test_movement_files(self):
        with self.assertRaises(process.CienciaPending):
            server.list_documents(self.session, N1, "7002")
        result = server.list_documents(self.session, N1, "7002", allow_pending=True)
        self.assertEqual(result["ciencia"]["estado"], "pendente")
        self.assertEqual([item["documentId"] for item in result["documents"]], ["9003"])
        with self.assertRaisesRegex(ValueError, "not a movement"):
            server.list_documents(self.session, N1, "1", allow_pending=True)

    def test_unknown_number_needs_the_public_search_which_asks_a_captcha(self):
        with self.assertRaisesRegex(process.ProcessNotFound, "CAPTCHA"):
            process.load_process(self.session, "0000999-99.2026.8.03.0001")
        self.assertEqual(self.http.calls(api("publico/buscar-autos-consulta-publica")), [])

    def test_captcha_protected_detail_is_reported_not_solved(self):
        self.http.routes[("GET", api("publico/buscar-detalhes-autos-consulta-publica"))] = "detalhes_captcha"
        with self.assertRaisesRegex(client.TucujurisError, "CAPTCHA"):
            process.load_process(self.session, N1, allow_pending=True)

    def test_other_tribunals_are_refused(self):
        with self.assertRaisesRegex(ValueError, "TJAP"):
            process.cnj("0000101-11.2025.8.04.0001")

    def test_list_intimacoes_lists_without_marking_read(self):
        result = process.comunicacoes(self.session, "naolidas", "ultimos10dias")
        self.assertEqual(result["counts"], {"hoje": 0, "ontem": 1, "ultimos10dias": 2})
        self.assertEqual([(c["number"], c["read"]) for c in result["comunicacoes"]], [(N1, False), (N2, False)])
        self.assertEqual(result["comunicacoes"][0]["movementId"], "7003")
        listing = self.http.calls(api("comunicacoes-processuais/buscar-comunicacoes"))[-1]
        self.assertEqual(
            listing["params"],
            [("situacao", "naolidas"), ("periodo", "ultimos10dias"), ("tipos[]", "1"), ("tipos[]", "4")],
        )
        process.comunicacoes(self.session, "lidas", "2026-10")
        self.assertIn(
            ("periodo", "2026-10-01"),
            self.http.calls(api("comunicacoes-processuais/buscar-tipos-comunicacao-periodo"))[-1]["params"],
        )
        by_process = process.comunicacoes(self.session, process_number=N1)
        self.assertEqual([c["read"] for c in by_process["comunicacoes"]], [False, True])
        self.assertEqual(by_process["comunicacoes"][1]["cienciaAt"], "2026-11-12 08:00:00")
        self.assertEqual(self.http.calls(api(client.CIENCIA)), [])
        self.assert_read_only()

    def test_no_types_means_no_listing(self):
        self.http.routes[("GET", api("comunicacoes-processuais/buscar-tipos-comunicacao-periodo"))] = "tipos_vazio"
        result = process.comunicacoes(self.session, "naolidas", "hoje")
        self.assertEqual(result["comunicacoes"], [])
        self.assertEqual(self.http.calls(api("comunicacoes-processuais/buscar-comunicacoes")), [])

    def test_bad_period_is_refused(self):
        with self.assertRaises(ValueError):
            process.comunicacoes(self.session, "naolidas", "2026-13")


class ServerTest(Base):
    def test_tools_and_annotations(self):
        tools = {tool.name: tool for tool in asyncio.run(server.create_server().list_tools())}
        self.assertEqual(
            set(tools),
            {
                "tucujuris_list_processes", "tucujuris_get_process", "tucujuris_list_documents",
                "tucujuris_read_documents", "tucujuris_download_document", "tucujuris_list_intimacoes",
            },
        )  # fmt: skip
        for name, tool in tools.items():
            with self.subTest(name=name):
                opens = name in (
                    "tucujuris_get_process", "tucujuris_list_documents", "tucujuris_read_documents",
                    "tucujuris_download_document",
                )  # fmt: skip
                self.assertEqual(tool.annotations.destructive_hint, opens)  # a ciência starts a deadline
                self.assertEqual(tool.annotations.read_only_hint, not opens)
                self.assertEqual("acknowledgeCiencia" in tool.input_schema["properties"], opens)

    def test_a_ciencia_refusal_is_a_result_with_its_block(self):
        block = {"estado": "pendente"}
        pool = mock.Mock()
        pool.run.side_effect = lambda key, read: read(None)
        with mock.patch.object(server, "sessions", pool):
            result = server.open_documents(mock.Mock(side_effect=process.CienciaPending("refused", block)))
        self.assertEqual((result["success"], result["error"], result["ciencia"]), (False, "ciencia_pending", block))

    def test_configured_portals(self):
        self.assertEqual(server.configured_portals(), ("tjap-tucujuris",))
        with mock.patch.dict(os.environ, {"TJAP_TUCUJURIS_2FA_DATA": ""}):
            self.assertEqual(server.configured_portals(), ())

    def test_expired_token_logs_in_once_more_and_repeats(self):
        http = FakeHttp(routes())
        pool = SessionPool(
            login=lambda key: client.login(key, http_factory=lambda: http, clock=lambda: 1_800_000_010.0),
            refresh=client.refresh,
            close=lambda session: session.close(),
        )
        expired = Response(401, b'{"ambiente":"producao","status":"ERRO","mensagem":"sessao"}')
        http.routes[("GET", api("autos/buscar-autos-pesssoa-esta-envolvida"))] = [expired, "envolvido_0"]
        with mock.patch.object(server, "sessions", pool):
            result = server.call(lambda session: server.list_processes(session, False, None))
        self.assertEqual(result["count"], 2)
        self.assertEqual(len(http.calls(api("publico/login"))), 2)

    def test_rejected_login_is_not_retried(self):
        http = FakeHttp(routes({("POST", api("publico/login")): "login_refused"}))
        pool = SessionPool(
            login=lambda key: client.login(key, http_factory=lambda: http),
            refresh=client.refresh,
            close=lambda s: s.close(),
        )
        with mock.patch.object(server, "sessions", pool):
            for _ in range(2):
                with self.assertRaises(Exception):
                    server.call(lambda session: server.list_processes(session, False, None))
        self.assertEqual(len(http.calls(api("publico/login"))), 1)


class ToolTest(Base):
    """The tools as an agent calls them, over a fake portal: the ciência lock and its settings."""

    def setUp(self):
        super().setUp()
        self.http = FakeHttp(routes())
        login = mock.patch.object(
            server.sessions,
            "_login",
            lambda key: client.login(key, http_factory=lambda: self.http, clock=lambda: 1_800_000_010.0),
        )
        login.start()
        self.addCleanup(login.stop)
        self.addCleanup(server.sessions.close)
        setting = mock.patch.object(server, "ciencia_on_read", return_value="ask")
        self.ciencia_on_read = setting.start()
        self.addCleanup(setting.stop)

    def call(self, name, arguments):
        async def run():
            async with Client(server.create_server()) as mcp_client:
                return await mcp_client.call_tool(name, arguments)

        return asyncio.run(run()).structured_content

    def downloads(self):
        return self.http.calls(api("publico/download-anexo-movimento-consulta-publica"))

    def test_ciencia_on_read_allow_opens_pending_files_unless_the_call_says_false(self):
        pending = {"process_number": N1, "document_ids": ["9004"]}
        refused = self.call("tucujuris_read_documents", pending)
        self.assertEqual((refused["success"], refused["error"]), (False, "ciencia_pending"))
        self.assertEqual(self.downloads(), [])
        self.ciencia_on_read.return_value = "allow"
        refused = self.call("tucujuris_read_documents", {**pending, "acknowledgeCiencia": False})
        self.assertEqual(refused["error"], "ciencia_pending")
        self.assertEqual(self.downloads(), [])
        with mock.patch.object(process, "extract_document_text", return_value=("extracted", "Ato sintético")):
            read = self.call("tucujuris_read_documents", pending)
        self.assertEqual((read["success"], read["ciencia"]["estado"]), (True, "dada"))
        self.assertEqual(len(self.downloads()), 1)
        self.ciencia_on_read.assert_called_with(system="tucujuris")
        self.assertEqual(self.http.calls(api(client.CIENCIA)), [])

    def test_get_process_checks_the_comunicacoes_before_opening_the_process(self):
        for tool in ("tucujuris_get_process", "tucujuris_list_documents"):
            with self.subTest(tool=tool):
                refused = self.call(tool, {"process_number": N1})
                self.assertEqual((refused["success"], refused["error"]), (False, "ciencia_pending"))
                self.assertEqual(refused["ciencia"]["estado"], "pendente")
        self.assertEqual(self.http.calls(api("publico/buscar-detalhes-autos-consulta-publica")), [])
        self.assertEqual(self.http.calls(api("autos/buscar-autos-pesssoa-esta-envolvida")), [])
        opened = self.call("tucujuris_get_process", {"process_number": N1, "acknowledgeCiencia": True})
        self.assertTrue(opened["success"])
        self.assertEqual(opened["ciencia"]["estado"], "pendente")  # the files of the comunicação were not opened
        self.ciencia_on_read.return_value = "allow"
        self.assertTrue(self.call("tucujuris_get_process", {"process_number": N1})["success"])
        self.assertEqual(self.downloads(), [])
        self.assertEqual(self.http.calls(api(client.CIENCIA)), [])


class TenantTest(unittest.TestCase):
    """Two offices on one hosted server: each logs in with its own OAB and authenticator and keeps its own token."""

    OFFICES = {"office-a": ("1111AP", "JBSWY3DPEHPK3PXP"), "office-b": ("2222AP", "GEZDGNBVGY3TQOJQ")}
    NOW = 1_800_000_010.0

    def setUp(self):
        self.made = []

        def http():
            tenant = credentials.tenant()
            data = json.loads(fixture("login"))
            data["dados"]["token"] = f"tok-{tenant}"
            made = FakeHttp(routes({("POST", api("publico/login")): Response(body=json.dumps(data).encode())}))
            self.made.append((tenant, made))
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
        oab, secret = self.OFFICES[tenant]
        return credentials.scope(
            tenant,
            {
                "TJAP_TUCUJURIS_USERNAME": oab,
                "TJAP_TUCUJURIS_PASSWORD": f"password-{tenant}",
                "TJAP_TUCUJURIS_2FA_DATA": f"otpauth://totp/Tucujuris?secret={secret}",
            },
        )

    def test_each_office_logs_in_with_its_own_account_and_keeps_its_token(self):
        sessions, codes = {}, {}
        with mock.patch.dict(os.environ, ENV):  # the operator's own account, never used for an office
            for tenant in ("office-a", "office-b", "office-a"):
                with self.scope(tenant):
                    sessions.setdefault(tenant, []).append(server.sessions.run(client.PORTAL, lambda s: s))
                    account = client.otp_account(client.config())
                    codes[tenant] = client.fresh_code(account, clock=lambda: self.NOW, sleep=lambda _: None)
        self.assertIs(sessions["office-a"][0], sessions["office-a"][1])
        self.assertEqual([tenant for tenant, _ in self.made], ["office-a", "office-b"])
        self.assertNotEqual(codes["office-a"], codes["office-b"])
        for tenant, http in self.made:
            (login,) = http.calls(api("publico/login"))
            self.assertEqual(
                (login["json"]["login"], login["json"]["senha"]), (self.OFFICES[tenant][0], f"password-{tenant}")
            )
            (code,) = http.calls(api("usuario/segundo-fator-verificar"))
            self.assertEqual(code["json"]["codigo"], codes[tenant])
            self.assertEqual(code["headers"]["Auth-Token"], f"tok-{tenant}")
            self.assertEqual(sessions[tenant][0].token, f"tok-{tenant}")


if __name__ == "__main__":
    unittest.main()
