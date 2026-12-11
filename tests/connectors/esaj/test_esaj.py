import base64
import hashlib
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa, utils
from curl_cffi.requests.exceptions import Timeout
from mcp.server.mcpserver.exceptions import ToolError

from jurisync import portals
from jurisync.connectors.esaj import (
    base,
    cas,
    common,
    dashboard,
    documents,
    intimacoes,
    parsers,
    public,
    search,
    server,
)
from jurisync.core import calls, credentials, errors, login_refusals, session_pool
from jurisync.core.http import UnsafeUrlError
from jurisync.core.mcp import WRITE
from jurisync.hosted.access import OfficeCache
from jurisync.hosted.vault import Vault, generate_key, load_key

NUMBER = "0000001-00.2026.8.26.0001"
CLEAR = {"estado": "nenhuma"}


def response(body="", status=200, url="https://esaj.tjsp.jus.br/cpopg/show.do"):
    return SimpleNamespace(content=body.encode(), text=body, status_code=status, url=url, headers={})


def test_challenge_signature_and_validation():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    digest = hashlib.sha256(b"fixture").digest()
    challenge = base64.b64encode(digest).decode()
    signature = base.sign_challenge(key, challenge)
    key.public_key().verify(base64.b64decode(signature), digest, padding.PKCS1v15(), utils.Prehashed(hashes.SHA256()))
    assert base.challenge_from(f"var hashDesafio = '{challenge}'") == challenge
    for invalid in ("%%%", "YQ=="):
        with pytest.raises(base.EsajParseError):
            base.sign_challenge(key, invalid)


def test_form_only_browser_fields_and_host_guard():
    html = (
        '<form id="formCertificado" action="/sajcas/login;jsessionid=secret">'
        + "".join(f'<input name="{name}" value="fixture">' for name in base.FORM_FIELDS)
        + '<input name="magistrado" type="checkbox"><button name="button">Login</button></form>'
    )
    config = portals.esaj("tjsp-esaj")
    action, fields = base.login_form(html, config.login_url, config)
    assert action == config.login_url
    assert set(fields) == set(base.FORM_FIELDS)
    with pytest.raises(UnsafeUrlError):
        base.login_form(
            html.replace("/sajcas/login;jsessionid=secret", "https://evil.invalid/login"), config.login_url, config
        )
    with pytest.raises(base.EsajParseError):
        base.login_form("<form/>", config.login_url, config)


def test_request_expiry_403_and_redirect_guard():
    session = Mock()
    session.request.return_value = response(status=403)
    with pytest.raises(base.EsajBlocked):
        base.request(session, "tjsp-esaj", "GET", "cpopg/open.do")
    session.request.return_value = response(url="https://esaj.tjsp.jus.br/sajcas/login")
    with pytest.raises(base.EsajSessionExpired):
        base.request(session, "tjsp-esaj", "GET", "cpopg/open.do")
    session.request.return_value = response(status=302)
    session.request.return_value.headers["Location"] = "https://evil.invalid/steal"
    with pytest.raises(UnsafeUrlError):
        base.request(session, "tjsp-esaj", "GET", "cpopg/open.do")
    session.get.assert_not_called()


def test_mailbox_nonempty_empty_and_unrecognized():
    html = '<input name="pag" value="1"><table><tr><td></td><td>Enviada em</td><td>Assunto</td></tr>'
    assert parsers.messages(html + "</table>") == []
    html += '<tr><td><input name="nuSeqMensagem" value="123"></td><td>05/11/2026</td><td>Protocolo</td></tr></table>'
    assert parsers.messages(html) == [
        {"messageId": "123", "sentAt": "05/11/2026", "subject": "Protocolo", "naoLida": False}
    ]
    with pytest.raises(base.EsajParseError):
        parsers.messages("<html>login</html>")


def mailbox(rows, pager=""):
    return (
        f'<input name="pag" value="1"><table><tr><td></td><td>Enviada em</td><td>Assunto</td></tr>{rows}</table>'
        f'<span class="numPag">{pager}</span>'
    )


def test_mailbox_marks_unread_messages_and_reads_the_pager(monkeypatch):
    # TJSP 2026-11-27: an unread row is tr.msgNaoLida; the pager links listaPaginada.do?pag=N and "Próxima >>".
    unread = (
        '<tr class="msgNaoLida"><td><input name="nuSeqMensagem" value="2"></td><td>06/11/2026</td><td>Novo</td></tr>'
    )
    read = '<tr class="msgLida"><td><input name="nuSeqMensagem" value="1"></td><td>05/11/2026</td><td>Lido</td></tr>'
    pager = "".join(f'<a href="/caixapostal/listaPaginada.do?pag={n}">{n}</a>' for n in range(2, 21))
    pager += '<a href="/caixapostal/listaPaginada.do?pag=2">Próxima &gt;&gt;</a>'
    page = SimpleNamespace(text=mailbox(unread + read * 19, pager), status_code=200, url="https://esaj.tjsp.jus.br/x")
    monkeypatch.setattr(common, "request", lambda *args, **kwargs: page)
    result = base.list_messages(None, "tjsp-esaj")
    assert [item["naoLida"] for item in result["items"]][:3] == [True, False, False]
    assert (result["unread"], result["returned"], result["total"], result["next"]) == (1, 20, None, {"page": 2})
    assert result["lastPageShown"] == 20  # kept for one cycle
    assert (result["items"][0]["sentAt"], result["items"][0]["sentAtText"]) == ("2026-11-06", "06/11/2026")
    page.text = mailbox(read)
    last = base.list_messages(None, "tjsp-esaj", 20)
    assert (last["page"], last["returned"], last["next"]) == (20, 1, None)


def test_mailbox_next_needs_a_full_page_and_a_next_link(monkeypatch):
    # TJMS/TJSP 2026-11-30: with 3 or 6 messages the pager still links pages 2 to 20 (no "Próxima"), and that page 2
    # comes empty but links "Próxima". Neither is more mail.
    row = '<tr><td><input name="nuSeqMensagem" value="1"></td><td>05/11/2026 14:30</td><td>Lido</td></tr>'
    numbers = "".join(f'<a href="/caixapostal/listaPaginada.do?pag={n}">{n}</a>' for n in range(2, 21))
    following = '<a href="/caixapostal/listaPaginada.do?pag=3">Próxima &gt;&gt;</a>'
    page = SimpleNamespace(text=mailbox(row * 6, numbers), status_code=200, url="https://esaj.tjsp.jus.br/x")
    monkeypatch.setattr(common, "request", lambda *args, **kwargs: page)
    first = base.list_messages(None, "tjsp-esaj")
    assert (first["returned"], first["next"], first["items"][0]["sentAt"]) == (6, None, "2026-11-05T14:30:00")
    page.text = mailbox("", numbers + following)
    assert base.list_messages(None, "tjsp-esaj", 2)["next"] is None
    page.text = mailbox(row * 20, numbers)
    assert base.list_messages(None, "tjsp-esaj")["next"] is None


def test_mailbox_subjects_follow_the_header_charset_not_the_conflicting_meta(monkeypatch):
    # Real shape (TJSP, 19/11/2026): ISO-8859-1 bytes, header charset ISO-8859-1, a UTF-8 meta before an iso-8859-1 one.
    html = (
        '<meta http-equiv="Content-Type" content="text/html; charset=UTF-8">'
        '<meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1"/>'
        '<input name="pag" value="1"><table><tr><td></td><td>Enviada</td><td>Assunto</td></tr>'
        '<tr><td><input name="nuSeqMensagem" value="9"></td><td>05/11/2026</td>'
        "<td>Protocolo Eletr\xf4nico e-Saj - Peti\xe7\xe3o Intermedi\xe1ria Protocolada</td></tr></table>"
    )
    raw = html.encode("latin-1")
    page = SimpleNamespace(content=raw, text=raw.decode("latin-1"), status_code=200, url="https://esaj.tjsp.jus.br/x")
    monkeypatch.setattr(common, "request", lambda *args, **kwargs: page)
    items = base.list_messages(None, "tjsp-esaj")["items"]
    assert items[0]["subject"] == "Protocolo Eletrônico e-Saj - Petição Intermediária Protocolada"


def test_json_privacy_and_process_parser():
    value = parsers.public_json(
        {
            "urlPasta": "https://secret",
            "hash": "secret",
            "nested": [{"token": "secret", "title": "read https://secret/path"}],
        }
    )
    assert value == {"nested": [{"title": "read [url]"}]}
    html = f"""<span id="numeroProcesso">{NUMBER}</span><span id="classeProcesso">Classe</span>
    <table id="tablePartesPrincipais"><tr><td>Autor</td><td>Pessoa Exemplo</td></tr></table>
    <table id="tabelaTodasMovimentacoes"><tr><td>05/11</td><td>Movimento
    <a onclick="validarAberturaIntimacaoNaoRecebida(event,this,'ABC',38,'#liberarAutoPorSenha')">Anexo</a></td></tr></table>"""
    result = parsers.process(html, NUMBER)
    assert result["fields"]["classeProcesso"] == "Classe"
    # A link that opens only the password dialog names no document: the 38 is the movement's sequence.
    assert result["movements"][0]["documents"] == [
        {"documentId": None, "sequence": "38", "title": "Anexo", "accessStatus": "flow_required"}
    ]
    with pytest.raises(base.EsajParseError):
        parsers.process("<html>not found</html>", NUMBER)


def test_process_number_and_captcha():
    assert base.process_number(NUMBER, "tjsp-esaj") == NUMBER
    for invalid in ("not-cnj", NUMBER.replace(".26.", ".12.")):
        with pytest.raises(ValueError):
            base.process_number(invalid, "tjsp-esaj")
    assert parsers.captcha('<div class="g-recaptcha" data-sitekey="fixture"></div>')
    assert not parsers.captcha('<script src="recaptcha.js"></script>')


def test_invalid_document_and_pagination_do_not_request(monkeypatch):
    request = Mock()
    monkeypatch.setattr(common, "request", request)
    with pytest.raises(ValueError):
        base.document(None, "tjsp-esaj", NUMBER, "https://evil.invalid")
    with pytest.raises(ValueError):
        base.list_messages(None, "tjsp-esaj", 0)
    request.assert_not_called()


def test_document_inventory_block_does_not_acknowledge(monkeypatch):
    monkeypatch.setattr(documents, "document_inventory", lambda *a: [{"documentId": "38"}])
    with pytest.raises(base.EsajBlocked):
        base.document(None, "tjsp-esaj", NUMBER, "38", read=CLEAR)
    with pytest.raises(ValueError):
        base.document(None, "tjsp-esaj", NUMBER, "99", read=CLEAR)


def test_server_block_and_tenant_session_usage(monkeypatch):
    pool = Mock()
    pool.run.side_effect = base.EsajBlocked(
        "Need captcha token=secret https://private?token=secret", "captcha_required"
    )
    monkeypatch.setattr(server, "sessions", pool)
    # A refusal is a tool error tagged with its reason, never a payload a client could read as success.
    with pytest.raises(ToolError) as error:
        server.call("tjsp-esaj", lambda s: {})
    assert "[captcha_required]" in str(error.value)
    assert "secret" not in str(error.value)
    assert pool.run.call_args.args[0] == "tjsp-esaj"


@pytest.mark.anyio
async def test_tools_and_registration():
    from jurisync import registry

    tools = await server.create_server().list_tools()
    assert {t.name for t in tools} == {
        "esaj_get_session",
        "esaj_verify_login_code",
        "esaj_list_messages",
        "esaj_list_tasks",
        "esaj_list_intimacoes",
        "esaj_list_audiencias",
        "esaj_list_processes",
        "esaj_get_process",
        "esaj_search_processes",
        "esaj_list_documents",
        "esaj_read_document",
        "esaj_download_document",
    }
    # The document tools may register a ciência: destructive, as in every portal; nothing else is. acknowledgeCiencia
    # left the schema (a caller that still sends it is not refused: tests/hosted/test_tool_surface.py).
    opening = [t for t in tools if t.annotations.destructive_hint]
    names = {t.name for t in opening}
    assert names == {"esaj_list_documents", "esaj_read_document", "esaj_download_document"}
    for tool in opening:
        assert "acknowledgeCiencia" not in tool.input_schema["properties"]
    assert {t.name for t in tools if not t.annotations.read_only_hint} == names | {"esaj_verify_login_code"}
    assert all(t.title for t in tools)
    assert not hasattr(base, "list_intimacoes")
    assert "esaj" in registry.CONNECTORS
    assert portals.esaj("tjsp-esaj").auth == "certificate_challenge"
    assert portals.eproc("tjsp-1g").system == "eproc"


def test_configured_portals_follow_the_login(monkeypatch):
    for name in ("ESAJ_A1_P12", "ESAJ_A1_PIN", "PJE_A1_P12", "PJE_A1_PIN", "TJMS_ESAJ_USERNAME", "TJMS_ESAJ_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    assert server.configured_portals() == ()
    monkeypatch.setenv("TJMS_ESAJ_USERNAME", "12345678901")
    monkeypatch.setenv("TJMS_ESAJ_PASSWORD", "x")
    assert server.configured_portals() == ("tjms-esaj",)
    monkeypatch.setenv("PJE_A1_P12", "/a1.p12")
    assert server.configured_portals() == ()  # the certificate goes first and its PIN is missing
    monkeypatch.setenv("PJE_A1_PIN", "pin")
    assert server.configured_portals() == portals.keys("esaj")


@pytest.mark.anyio
async def test_server_offers_only_the_given_portals():
    tools = {t.name: t for t in await server.create_server(["tjms-esaj"]).list_tools()}
    field = tools["esaj_get_process"].input_schema["properties"]["portal"]
    assert field.get("enum", [field.get("const")]) == ["tjms-esaj"]
    assert field["default"] == "tjms-esaj"


@pytest.mark.anyio
async def test_a_folder_the_viewer_did_not_list_is_an_error_result(monkeypatch):
    """TJAM 23/11: password_required came back as a success-shaped payload and read as "0 documents"."""
    from mcp.client.client import Client

    pool = Mock()
    pool.run.side_effect = base.EsajBlocked("The portal asks for the process password", "password_required")
    monkeypatch.setattr(server, "sessions", pool)
    async with Client(server.create_server(["tjam-esaj"])) as mcp:
        result = await mcp.call_tool("esaj_list_documents", {"portal": "tjam-esaj", "processNumber": NUMBER})
    assert result.is_error
    assert "[password_required]" in result.content[0].text


def test_main_logs_in_only_where_a_login_is_set(monkeypatch):
    built = []
    monkeypatch.setattr(server, "load_env_file", lambda: None)
    monkeypatch.setattr(server, "serve", lambda srv, on_exit: None)
    monkeypatch.setattr(server, "create_server", built.append)
    monkeypatch.setattr(server, "offer_portals", lambda srv, keys: None)
    monkeypatch.setattr(server, "configured_portals", lambda: ("tjal-esaj",))
    monkeypatch.setattr(server.sessions, "_only", None)
    server.main()
    assert built == [("tjal-esaj",)]
    assert server.sessions._only == ("tjal-esaj",)
    monkeypatch.setattr(server, "configured_portals", lambda: ())
    server.main()
    assert built[-1] == portals.keys("esaj")


def test_document_tools_always_report_the_ciencia(monkeypatch):
    pool = Mock()
    monkeypatch.setattr(server, "sessions", pool)
    pool.run.return_value = {"processNumber": NUMBER, "text": "teor", "ciencia": CLEAR}
    assert server.open_document("tjsp-esaj", lambda s: {})["ciencia"] == CLEAR
    # Only the portal's own receipt check stops a read; it is reported as pendente, with nothing opened.
    pool.run.side_effect = base.EsajBlocked("nothing was opened", "receipt_required")
    result = server.open_document("tjsp-esaj", lambda s: {})
    assert (result["success"], result["error"], result["ciencia"]["estado"]) == (False, "receipt_required", "pendente")
    assert "nada foi aberto" in result["ciencia"]["aviso"].lower()
    for reason in ("prazo_aberto", "ciencia_unchecked", "password_required"):
        pool.run.side_effect = base.EsajBlocked("refused", reason)
        with pytest.raises(ToolError, match=rf"\[{reason}\]"):
            server.open_document("tjsp-esaj", lambda s: {})


def test_a_read_repeated_after_a_new_login_keeps_the_first_ciencia_check(monkeypatch):
    checks, reads = [], []

    def check(session, portal, number):
        checks.append(number)
        return {"estado": "dada"} if len(checks) == 1 else CLEAR

    def document(session, portal, number, document_id, *, download, read):
        reads.append(read)
        return {"ciencia": read}

    monkeypatch.setattr(intimacoes, "check_ciencia", check)
    monkeypatch.setattr(documents, "document", document)
    pool = Mock()
    pool.run.side_effect = lambda key, read: (read(None), read(None))[1]  # the pool repeats after a new login
    monkeypatch.setattr(server, "sessions", pool)
    assert server.read_document("tjsp-esaj", NUMBER, "38")["ciencia"]["estado"] == "dada"
    assert checks == [NUMBER] and len(reads) == 2


def test_get_process_reports_the_panel_ciencia_without_holding_the_read(monkeypatch):
    from jurisync.connectors.esaj import process

    calls = []

    def check(session, portal, number):
        calls.append(("check", number))
        return {"estado": "nenhuma", "aviso": "prazo aberto"}

    def load(session, portal, number, instancia, code, **kwargs):
        calls.append(("load", instancia))
        return {"instancia": instancia, "processNumber": number}

    monkeypatch.setattr(intimacoes, "check_ciencia", check)
    monkeypatch.setattr(process, "load_process", load)
    pool = Mock()
    pool.run.side_effect = lambda key, read: read(None)
    monkeypatch.setattr(server, "sessions", pool)
    result = server.get_process("tjsp-esaj", NUMBER, "2g")
    assert result["success"] is True and result["ciencia"] == {"estado": "nenhuma", "aviso": "prazo aberto"}
    # The state is checked first and only reported, then the page is read.
    assert calls == [("check", NUMBER), ("load", "2g")]


def test_the_panel_state_of_a_process_never_refuses(monkeypatch):
    portal_open = Mock(return_value={"00000010020268260001"})
    monkeypatch.setattr(intimacoes, "open_deadline_numbers", portal_open)
    assert intimacoes.check_ciencia(None, "tjsp-esaj", NUMBER) == {
        "estado": "nenhuma",
        "aviso": intimacoes.OPEN_DEADLINE,
    }
    portal_open.side_effect = base.EsajBlocked("panel timeout", "portal_timeout")
    assert intimacoes.check_ciencia(None, "tjsp-esaj", NUMBER)["estado"] == "desconhecida"


def viewer_html(number=NUMBER, document_id="38", restricted=False):
    import json
    from urllib.parse import urlencode

    params = urlencode({"nuProcesso": "".join(c for c in number if c.isdigit()), "cdDocumento": document_id})
    entry = {
        "data": {"cdDocumento": document_id, "title": "Documento exemplo", "sigiloAbsoluto": restricted},
        "children": [{"data": {"parametros": params, "nuPaginas": 2}}],
    }
    return "var requestScope = " + json.dumps([entry]) + ";"


def test_viewer_inventory_process_binding_and_privacy(monkeypatch):
    items = parsers.viewer_documents(viewer_html(), NUMBER)
    assert items[0]["documentId"] == "38"
    assert items[0]["pageCount"] == 2
    with pytest.raises(base.EsajParseError):
        parsers.viewer_documents(viewer_html(NUMBER.replace("0000001-", "0000002-")), NUMBER)
    assert "parameters" not in parsers.viewer_documents(viewer_html(restricted=True), NUMBER)[0]
    with pytest.raises(base.EsajBlocked):
        parsers.viewer_documents("<html>password</html>", NUMBER)
    assert parsers.viewer_documents("var requestScope = [];", NUMBER) == []  # listed, and empty
    folder = 'var requestScope = [{"data": {"title": "Pasta"}, "children": []}];'
    with pytest.raises(base.EsajParseError):  # listed nodes, none a document: not an empty folder
        parsers.viewer_documents(folder, NUMBER)
    monkeypatch.setattr(documents, "document_inventory", lambda *a: items)
    monkeypatch.setattr(intimacoes, "check_ciencia", lambda *a: CLEAR)
    assert "parameters" not in str(base.list_documents(None, "tjsp-esaj", NUMBER))


def test_dashboard_context_uses_digits(monkeypatch):
    import re

    replies = iter([[], [], [{"nuProcesso": re.sub(r"\D", "", NUMBER), "urlCpo": "fixture"}]])
    seen = []

    def request(*args, **kwargs):
        seen.append((args, kwargs))
        return SimpleNamespace(status_code=200, json=lambda: next(replies))

    monkeypatch.setattr(common, "request", request)
    assert base.dashboard_process(None, "tjsp-esaj", NUMBER)["urlCpo"] == "fixture"
    assert seen[0][1]["params"]["numerosProcesso"] == re.sub(r"\D", "", NUMBER)
    assert seen[1][1]["params"] == {"situacao": "AGUARDANDO_ASSINATURA"}


@pytest.mark.parametrize(
    ("status", "body", "shown"),
    [
        (409, "", "HTTP 409"),
        (409, "<p>Intimação não recebida</p>", "HTTP 409: Intimação não recebida"),
        # A 200 with a body is the page asking for something (the receipt dialog), never a yes.
        (200, "<html><script>x()</script><b>Confirma o recebimento da intimação?</b></html>", "Confirma o recebimento"),
        (200, '{"mensagem": "ato não recebido token=secret https://private/x"}', "ato não recebido"),
        (200, "x" * 5000, "HTTP 200: " + "x" * 200 + " )"),
        (500, "erro", "HTTP 500: erro"),
    ],
)
def test_document_permission_denial_never_fetches_pdf(monkeypatch, status, body, shown):
    monkeypatch.setattr(documents, "document_inventory", lambda *a: [{"documentId": "38", "parameters": "fixture"}])
    request = Mock(return_value=response(body, status=status))
    monkeypatch.setattr(common, "request", request)
    with pytest.raises(base.EsajBlocked) as error:
        base.document(None, "tjsp-esaj", NUMBER, "38", read=CLEAR)
    assert error.value.reason == "receipt_required"
    assert shown.removesuffix(" )") in str(error.value)
    assert "x" * 201 not in str(error.value)
    assert "secret" not in str(error.value) and "private" not in str(error.value)
    assert request.call_count == 1
    assert request.call_args.args[3] == "pastadigital/validarAberturaIntimacaoNaoRecebida.do"


@pytest.mark.parametrize(("status", "body"), [(204, ""), (200, ""), (200, " \r\n ")])
def test_document_permission_cleared_only_by_204_or_an_empty_200(monkeypatch, status, body):
    monkeypatch.setattr(documents, "document_inventory", lambda *a: [{"documentId": "38", "parameters": "fixture"}])
    pdf = Mock(status_code=200, headers={"content-type": "application/pdf"})
    pdf.iter_content.return_value = iter([b"%PDF-fixture"])
    request = Mock(side_effect=[response(body, status=status), pdf])
    monkeypatch.setattr(common, "request", request)
    monkeypatch.setattr("jurisync.core.document_text.extract_document_text", lambda *a: ("extracted", "Example"))
    assert base.document(None, "tjsp-esaj", NUMBER, "38", read=CLEAR)["text"] == "Example"
    assert request.call_count == 2


def test_captcha_uuid_post_follows_redirects_only_on_the_portal():
    config = portals.esaj("tjms-esaj")
    session = Mock()
    redirect = SimpleNamespace(
        status_code=302,
        url=config.url("cpopg5/captchaControleAcesso.do"),
        headers={"Location": "https://evil.invalid/x"},
    )
    session.post.return_value = redirect
    with pytest.raises(UnsafeUrlError):
        base.captcha_uuid(session, config, "cpopg5")
    assert session.post.call_args.kwargs["allow_redirects"] is False
    session.get.assert_not_called()
    session.post.return_value = SimpleNamespace(status_code=200, url="", headers={}, json=lambda: {"uuidCaptcha": "u1"})
    assert base.captcha_uuid(session, config, "cpopg5") == "u1"
    session.post.return_value = SimpleNamespace(status_code=200, url="", headers={}, json=lambda: ["unexpected"])
    assert base.captcha_uuid(session, config, "cpopg5") == ""


def test_document_bounded_pdf_and_close(monkeypatch):
    monkeypatch.setattr(documents, "document_inventory", lambda *a: [{"documentId": "38", "parameters": "fixture"}])
    pdf = Mock(status_code=200, headers={"content-type": "application/pdf"})
    pdf.iter_content.return_value = iter([b"%PDF-fixture"])
    request = Mock(side_effect=[response(status=204), pdf])
    monkeypatch.setattr(common, "request", request)
    monkeypatch.setattr(
        "jurisync.core.document_text.extract_document_text", lambda *a: ("extracted", "Example https://private/url")
    )
    result = base.document(None, "tjsp-esaj", NUMBER, "38", read=CLEAR)
    assert result["text"] == "Example [url]"
    pdf.close.assert_called_once()
    assert request.call_args.kwargs["stream"] is True


def test_document_oversize_is_not_saved(monkeypatch):
    from jurisync.core.documents import MAX_DOCUMENT_BYTES

    monkeypatch.setattr(documents, "document_inventory", lambda *a: [{"documentId": "38", "parameters": "fixture"}])
    pdf = Mock(status_code=200)
    pdf.iter_content.return_value = iter([b"%PDF-" + b"x" * MAX_DOCUMENT_BYTES])
    monkeypatch.setattr(common, "request", Mock(side_effect=[response(status=204), pdf]))
    save = Mock()
    monkeypatch.setattr("jurisync.core.documents_dir.save_document", save)
    with pytest.raises(ValueError, match="exceeds"):
        base.document(None, "tjsp-esaj", NUMBER, "38", download=True, read=CLEAR)
    save.assert_not_called()
    pdf.close.assert_called_once()


def test_write_routes_refused_before_network():
    session = Mock()
    for method, path in (
        ("POST", "pastadigital/receberIntimacao.do"),
        ("POST", "pastadigital/obterHashsParaAssinatura.do"),
        ("PUT", "tarefas-adv/api/ciencia-intimacao"),
        ("POST", "tarefas-adv/api/ciencia-intimacao"),
    ):
        with pytest.raises(ValueError):
            base.request(session, "tjsp-esaj", method, path)
    session.request.assert_not_called()


def test_concluded_petitions_of_a_period_use_the_panel_filter_in_windows_of_30_days(monkeypatch):
    posted = []

    def request(session, portal, method, path, **kwargs):
        posted.append((method, path, kwargs.get("json")))
        start = kwargs["json"]["dataInicio"][:10]
        items = [{"nuProtocolo": f"P-{start}", "urlPasta": "https://private"}, {"nuProtocolo": "P-shared"}]
        return SimpleNamespace(status_code=200, json=lambda: items)

    monkeypatch.setattr(common, "request", request)
    result = base.list_tasks(None, "tjsp-esaj", "peticoes", "CONCLUIDA", "2026-09-01", "2026-10-30")
    assert [body for _m, _p, body in posted] == [
        {"situacao": "CONCLUIDA", "dataInicio": "2026-09-01T00:00:00.000", "dataFim": "2026-09-30T23:59:59.999"},
        {"situacao": "CONCLUIDA", "dataInicio": "2026-10-01T00:00:00.000", "dataFim": "2026-10-30T23:59:59.999"},
    ]
    assert {(method, path) for method, path, _b in posted} == {("POST", "tarefas-adv/api/peticoes-filtro")}
    assert result["period"] == {"from": "2026-09-01", "to": "2026-10-30", "requests": 2}
    # Each petition once, without the private URL.
    assert result["items"] == [
        {"nuProtocolo": "P-2026-09-01"},
        {"nuProtocolo": "P-shared"},
        {"nuProtocolo": "P-2026-10-01"},
    ]


@pytest.mark.parametrize(
    ("kind", "date_from", "date_to"),
    [
        ("audiencias", "2026-09-01", None),
        ("peticoes", "2026-10-02", "2026-10-01"),
        ("peticoes", "2025-01-01", "2026-10-01"),
        ("peticoes", "01/10/2026", None),
    ],
)
def test_a_period_is_checked_before_any_request(monkeypatch, kind, date_from, date_to):
    monkeypatch.setattr(common, "request", Mock(side_effect=AssertionError("no request expected")))
    with pytest.raises(ValueError):
        base.list_tasks(None, "tjsp-esaj", kind, "CONCLUIDA", date_from, date_to)


def test_viewer_accepts_formatted_number_and_redacts_plain_tokens():
    import re

    html = viewer_html().replace(re.sub(r"\D", "", NUMBER), NUMBER)
    assert parsers.viewer_documents(html, NUMBER)[0]["documentId"] == "38"
    assert parsers.public_json({"title": "token=secret signature=private"}) == {"title": "[redacted] [redacted]"}
    assert parsers.redact_text("hash=secret cookie=secret csrf=secret") == "[redacted] [redacted] [redacted]"


def test_stream_redirect_host_guard_closes_response():
    session = Mock()
    redirect = response(status=302)
    redirect.close = Mock()
    redirect.headers["Location"] = "https://evil.invalid/private"
    session.request.return_value = redirect
    with pytest.raises(UnsafeUrlError):
        base.request(session, "tjsp-esaj", "GET", "pastadigital/getPDF.do", stream=True)
    redirect.close.assert_called_once()
    session.get.assert_not_called()


def test_direct_search_detail_still_loads_ajax_movements(monkeypatch):
    html = f'<span id="numeroProcesso">{NUMBER}</span>'
    detail = response(html, url="https://esaj.tjsp.jus.br/cpopg/show.do?processo.codigo=fixture")
    mov = response('<tr class="containerMovimentacao"><td>05/11</td><td>Movimento exemplo</td></tr>')
    replies = iter([response("<form></form>"), detail, mov])
    monkeypatch.setattr(dashboard, "dashboard_process", lambda *a, **k: None)
    request = Mock(side_effect=lambda *a, **kw: next(replies))
    monkeypatch.setattr(common, "request", request)
    result = base.load_process(None, "tjsp-esaj", NUMBER)
    assert len(result["movements"]) == 1
    assert request.call_args.args[3] == "cpopg/carregarMovimentacoesAjax.do"


def test_petition_tasks_are_read_only_and_sanitized(monkeypatch):
    reply = SimpleNamespace(
        status_code=200, json=lambda: [{"id": 1, "urlPasta": "https://private", "situacao": "AGUARDANDO_ASSINATURA"}]
    )
    request = Mock(return_value=reply)
    monkeypatch.setattr(common, "request", request)
    result = base.list_tasks(None, "tjms-esaj", "peticoes")
    assert result["items"] == [{"id": 1, "situacao": "AGUARDANDO_ASSINATURA"}]
    assert request.call_args.args[2:] == ("GET", "tarefas-adv/api/peticoes")
    assert request.call_args.kwargs["params"] == {"situacao": "AGUARDANDO_ASSINATURA"}


def test_tjal_is_registered_on_its_own_host_with_the_consultation_of_tjsp():
    config = portals.esaj("tjal-esaj")
    assert (config.host, config.auth, config.justice, config.region) == (
        "www2.tjal.jus.br",
        "certificate_challenge",
        "8",
        "02",
    )
    assert config.login_url == "https://www2.tjal.jus.br/sajcas/login"
    assert base.consultation("tjal-esaj") == "cpopg" and base.consultation("tjsp-esaj") == "cpopg"
    assert base.consultation("tjms-esaj") == "cpopg5"
    assert base.process_number("0000001-00.2026.8.02.0001", "tjal-esaj")
    with pytest.raises(ValueError):
        base.process_number(NUMBER, "tjal-esaj")


def test_an_http_ticket_redirect_on_the_portal_host_is_upgraded_and_nothing_else():
    # TJAL's CAS answers the ticket redirect with http:// on its own host (TLS ends at the balancer).
    config = portals.esaj("tjal-esaj")
    rewrite = base.upgrade_scheme(config)
    assert rewrite("http://www2.tjal.jus.br/tarefas-adv/?ticket=T") == "https://www2.tjal.jus.br/tarefas-adv/?ticket=T"
    assert rewrite("http://evil.invalid/tarefas-adv/") == "http://evil.invalid/tarefas-adv/"
    assert rewrite("http://www2.tjal.jus.br:8080/x") == "http://www2.tjal.jus.br:8080/x"
    session = Mock()
    session.request.return_value = response(status=302, url="https://www2.tjal.jus.br/caixapostal/")
    session.request.return_value.headers["Location"] = "http://www2.tjal.jus.br/sajcas/login?ticket=T"
    session.get.return_value = response(url="https://www2.tjal.jus.br/caixapostal/abrirCaixaPostal.do")
    base.request(session, "tjal-esaj", "GET", "caixapostal/abrirCaixaPostal.do")
    assert session.get.call_args.args[0] == "https://www2.tjal.jus.br/sajcas/login?ticket=T"
    session.request.return_value.headers["Location"] = "http://evil.invalid/steal"
    with pytest.raises(UnsafeUrlError):
        base.request(session, "tjal-esaj", "GET", "caixapostal/abrirCaixaPostal.do")


def test_tjam_esaj_is_registered_on_the_consultasaj_host_and_upgrades_its_http_redirect():
    config = portals.esaj("tjam-esaj")
    assert (config.host, config.auth, config.justice, config.region) == (
        "consultasaj.tjam.jus.br",
        "certificate_challenge",
        "8",
        "04",
    )
    assert config.login_url == "https://consultasaj.tjam.jus.br/sajcas/login"
    assert base.consultation("tjam-esaj") == "cpopg"
    assert base.process_number("0000001-00.2026.8.04.0001", "tjam-esaj")
    rewrite = base.upgrade_scheme(config)
    url = "http://consultasaj.tjam.jus.br/esajperfil/abrirConfirmacaoDados.do"
    assert rewrite(url) == url.replace("http://", "https://", 1)
    assert rewrite("http://evil.invalid/esajperfil/") == "http://evil.invalid/esajperfil/"


def redirect(location, url):
    reply = response(status=302, url=url)
    reply.headers["Location"] = location
    return reply


def test_tjam_login_page_comes_from_the_panel_with_its_own_service_spelling():
    # TJAM's panel names its CAS service with two slashes; a ticket for the standard spelling ends on erroDesconhecido.
    config = portals.esaj("tjam-esaj")
    service = "https%3A%2F%2Fconsultasaj.tjam.jus.br%2Ftarefas-adv%2F%2Fj_spring_cas_security_check"
    login_url = f"https://consultasaj.tjam.jus.br/sajcas/login?service={service}"
    session = Mock()
    session.get.side_effect = [
        redirect(login_url, "https://consultasaj.tjam.jus.br/tarefas-adv/"),
        response(url=login_url),
    ]
    page = base.login_page(session, config)
    assert page.url == login_url
    assert session.get.call_args_list[0].args[0] == "https://consultasaj.tjam.jus.br/tarefas-adv/"
    assert session.get.call_count == 2


def test_login_page_falls_back_to_the_standard_service_when_the_panel_does_not_lead_to_the_cas():
    config = portals.esaj("tjsp-esaj")
    session = Mock()
    session.get.side_effect = [
        response(status=404, url="https://esaj.tjsp.jus.br/tarefas-adv/"),
        response(url="https://esaj.tjsp.jus.br/sajcas/login?service=x"),
    ]
    base.login_page(session, config)
    assert session.get.call_args.args[0] == "https://esaj.tjsp.jus.br/sajcas/login"
    assert session.get.call_args.kwargs["params"] == {"service": config.url(base.SERVICE_PATH)}


def test_rewrite_drops_a_trailing_jsessionid_only_on_the_portal_host():
    rewrite = base.upgrade_scheme(portals.esaj("tjam-esaj"))
    assert (
        rewrite("https://consultasaj.tjam.jus.br/tarefas-adv/erroDesconhecido.do;jsessionid=ABC.n1?x=1")
        == "https://consultasaj.tjam.jus.br/tarefas-adv/erroDesconhecido.do?x=1"
    )
    assert rewrite("https://evil.invalid/a;jsessionid=ABC") == "https://evil.invalid/a;jsessionid=ABC"
    with pytest.raises(UnsafeUrlError):
        base.require_portal_url(portals.esaj("tjam-esaj"), rewrite("https://consultasaj.tjam.jus.br/a;x=1"))


def test_session_check_uses_the_cas_script_where_the_session_api_is_missing(monkeypatch):
    session = Mock()
    session.get.side_effect = [
        response(status=404, url="https://consultasaj.tjam.jus.br/esaj/api/auth/session"),
        response("window.sajcas = { usuarioLogadoNoCasServer: true };", url="https://consultasaj.tjam.jus.br/x"),
    ]
    assert base.refresh("tjam-esaj", session) is session
    assert session.get.call_args.args[0] == "https://consultasaj.tjam.jus.br/sajcas/verificarLogin.js"
    session.get.side_effect = [
        response(status=404),
        response("window.sajcas = { usuarioLogadoNoCasServer: false };"),
    ]
    assert base.refresh("tjam-esaj", session) is None
    monkeypatch.setattr(common, "request", Mock(return_value=response(status=404)))
    session.get.side_effect = [response("window.sajcas = { usuarioLogadoNoCasServer: true };")]
    result = base.get_session(session, "tjam-esaj")
    assert result["usuarioLogado"] is True and result["sessionSource"] == "sajcas"
    session.get.side_effect = [response("window.sajcas = { usuarioLogadoNoCasServer: false };")]
    with pytest.raises(base.EsajSessionExpired):
        base.get_session(session, "tjam-esaj")


def test_tjam_process_uses_the_cpopg_consultation(monkeypatch):
    number = "0000001-00.2026.8.04.0001"
    detail = response(
        f'<span id="numeroProcesso">{number}</span><span id="classeProcesso">Classe</span>',
        url="https://consultasaj.tjam.jus.br/cpopg/show.do?processo.codigo=X",
    )
    monkeypatch.setattr(dashboard, "dashboard_process", lambda *a, **k: None)
    monkeypatch.setattr(search, "consultation_search", lambda s, p, adapter, n: (detail, "http"))
    result = base.load_process(None, "tjam-esaj", number)
    assert result["fields"]["classeProcesso"] == "Classe" and result["consultationSource"] == "http"


def test_a_number_the_consultation_does_not_know_is_reported_as_not_found(monkeypatch):
    # TJAM's e-SAJ holds only the old case stock: current numbers answer with the consultation's "no information" page.
    page = response(
        "<div>Não existem informações disponíveis para os parâmetros informados.</div>",
        url="https://consultasaj.tjam.jus.br/cpopg/search.do",
    )
    monkeypatch.setattr(dashboard, "dashboard_process", lambda *a, **k: None)
    monkeypatch.setattr(search, "consultation_search", lambda *a: (page, "http"))
    monkeypatch.setattr(common, "request", lambda *a, **k: page)

    def no_token(*a):
        raise base.EsajBlocked("Consultation requires CAPTCHA", "captcha_required")

    monkeypatch.setattr(search, "token_search", no_token)
    with pytest.raises(base.EsajBlocked) as error:
        base.load_process(None, "tjam-esaj", "0000001-00.2026.8.04.0001")
    assert error.value.reason == "not_found"
    assert not parsers.not_found("<div>Processo 1</div>")


TJAM_LOGIN = "https://consultasaj.tjam.jus.br/sajcas/login?service=x"
PASSWORD_PAGE = (
    '<form id="formCertificado" action="/sajcas/login;jsessionid=s?service=x">'
    + "".join(f'<input type="hidden" name="{name}" value="v-{name}">' for name in base.FORM_FIELDS)
    + '<input type="text" name="username"><input type="password" name="password">'
    + '<input type="submit" name="pbEntrar" value="Entrar"><input type="hidden" name="signature">'
    + '<input type="hidden" name="certificadoSelecionado"><input type="button" name="pbEntrar" value="Entrar"></form>'
    + "<script>$.saj.cas.DuploFatorHabilitado = false || false;</script>"
)


def password_session(after, cookie=None):
    session = Mock()
    session.cookies.jar = [SimpleNamespace(name=cookie)] if cookie else []
    session.post.return_value = response(after, url=TJAM_LOGIN)
    return session


def test_password_form_posts_what_the_login_tab_sends():
    config = portals.esaj("tjam-esaj")
    action, fields = base.password_form(PASSWORD_PAGE, TJAM_LOGIN, config, "000.000.000-00", "secret")
    assert action == "https://consultasaj.tjam.jus.br/sajcas/login?service=x"
    assert fields == {
        **{name: f"v-{name}" for name in base.FORM_FIELDS},
        "username": "000.000.000-00",
        "password": "secret",
        "signature": "",
        "certificadoSelecionado": "",
        "pbEntrar": "Entrar",
    }


@pytest.mark.parametrize(
    ("after", "cookie", "raised"),
    [
        ("<p>ok</p>", "CASTGC", None),
        (PASSWORD_PAGE.replace("false || false", "true || false"), None, base.EsajCodeRequired),
        (
            PASSWORD_PAGE.replace("<form", '<div id="mensagemRetorno">Usuário e/ou senha inválidos</div><form'),
            None,
            None,
        ),
    ],
)
def test_password_login_success_two_factor_and_refusal(monkeypatch, after, cookie, raised):
    monkeypatch.setenv("TJAM_ESAJ_USERNAME", "000.000.000-00")
    monkeypatch.setenv("TJAM_ESAJ_PASSWORD", "secret")
    monkeypatch.setattr(cas.credentials, "has", lambda name: False)
    monkeypatch.setattr(cas, "login_page", lambda s, c: response(PASSWORD_PAGE, url=TJAM_LOGIN))
    monkeypatch.setattr(cas, "load_certificate", lambda **k: pytest.fail("no certificate on a password login"))
    session = password_session(after, cookie)
    if cookie:
        assert base.login("tjam-esaj", session=session) is session
    elif raised:
        with pytest.raises(raised, match="e-mail"):
            base.login("tjam-esaj", session=session)
        cas._drop(("", "tjam-esaj"))
    else:
        with pytest.raises(cas.LoginRejected, match="inválidos") as error:
            base.login("tjam-esaj", session=session)
        assert not isinstance(error.value, base.EsajCodeRequired)
    assert session.post.call_count == 1
    assert session.post.call_args.kwargs["data"]["password"] == "secret"


# The page the CAS answers a password it took on an account with "duplo fator" on: the same form, drawn again with
# the dialog for the code (TJSP's sajcas, read 2026-12-03). Fictitious account and address.
CODE_PAGE = (
    '<form id="formCertificado" action="/sajcas/login;jsessionid=s?service=x">'
    '<input type="text" name="username" value="000.000.000-00"><input type="password" name="password" value="">'
    '<input type="hidden" name="lt" value=""><input type="hidden" name="execution" value="e2s1">'
    '<input type="hidden" name="_eventId" value="submit"><input type="hidden" id="token" name="token">'
    '<input type="submit" name="pbEntrar" value="Entrar"><input type="hidden" name="certificadoSelecionado">'
    '<input type="checkbox" name="magistrado" value="true"><input type="button" name="pbEntrar" value="Entrar">'
    '<input type="hidden" name="signature"></form>'
    '<input type="text" id="tokenInformado" name="tokenInformado">'
    "<script>$.saj.cas.hashDesafio = '"
    + base64.b64encode(hashlib.sha256(b"desafio").digest()).decode()
    + "';$.saj.cas.DuploFatorHabilitado = true || false;"
    + '$.saj.cas.DeEmail = "fulana@exemplo.com.br";$.saj.cas.DeEmailAlternativo = "";</script>'
)
CODE_REFUSAL_PAGE = CODE_PAGE + '<div id="avisoTokenInvalido">O código de validação informado é inválido.</div>'


@pytest.fixture
def code_login(monkeypatch):
    monkeypatch.setenv("TJAM_ESAJ_USERNAME", "000.000.000-00")
    monkeypatch.setenv("TJAM_ESAJ_PASSWORD", "secret")
    monkeypatch.setattr(cas.credentials, "has", lambda name: False)
    monkeypatch.setattr(cas, "login_page", lambda s, c: response(PASSWORD_PAGE, url=TJAM_LOGIN))
    monkeypatch.setattr(session_pool, "refusals", login_refusals.Memory())
    monkeypatch.setattr(cas, "_expired", {})
    monkeypatch.setattr(cas, "_pending", {})
    yield
    for key in list(cas._pending):
        with cas._account_lock(key):
            cas._drop(key)


def answering(session, *pages):
    """``session.post`` answers ``pages`` in order; a page ``None`` is the CAS letting the login in (CASTGC)."""

    def post(url, **kwargs):
        page = pages[session.post.call_count - 1]
        if page is None:
            session.cookies.jar.append(SimpleNamespace(name="CASTGC"))
            return response("<p>ok</p>", url=TJAM_LOGIN)
        return response(page, url=TJAM_LOGIN)

    session.post.side_effect = post


def test_a_mailed_code_is_awaited_without_posting_the_password_again(code_login):
    session = password_session("")
    answering(session, CODE_PAGE.replace('name="password" value=""', 'name="password" value="fictional-echo"'), None)
    with pytest.raises(base.EsajCodeRequired, match=r"f\*\*\*@exemplo\.com\.br.*esaj_verify_login_code") as error:
        base.login("tjam-esaj", session=session)
    assert error.value.reason == "code_required"
    assert "fulana" not in str(error.value)
    with pytest.raises(base.EsajCodeRequired, match="still waiting"):
        base.login("tjam-esaj")
    assert session.post.call_count == 1
    session.close.assert_not_called()

    assert cas.submit_code(" 123456 ", "tjam-esaj") is session
    assert session.post.call_count == 2
    sent = session.post.call_args.kwargs["data"]
    # What the browser posts from the code dialog: the form as drawn (no button, no unchecked box), the code in token.
    assert sent == {
        "username": "000.000.000-00",
        "password": "",
        "lt": "",
        "execution": "e2s1",
        "_eventId": "submit",
        "token": "123456",
        "certificadoSelecionado": "",
        "signature": "",
    }
    assert session.post.call_args.args[0] == "https://consultasaj.tjam.jus.br/sajcas/login?service=x"
    assert not cas._pending


def test_each_refused_code_spends_one_answer_and_a_spent_budget_blocks_the_next_post(code_login):
    session = password_session("")
    answering(session, CODE_PAGE, CODE_REFUSAL_PAGE, CODE_REFUSAL_PAGE, CODE_REFUSAL_PAGE)
    with pytest.raises(base.EsajCodeRequired):
        base.login("tjam-esaj", session=session)
    for count in range(1, 4):
        with pytest.raises(cas.LoginRejected) as error:
            cas.submit_code("000000", "tjam-esaj")
        assert error.value.reason == "otp_refused"
        assert error.value.refusals == count
        assert len(session_pool.refusals.all()[0][2].counted) == count
    with pytest.raises(session_pool.LoginDeferred):
        server.sessions.run("tjam-esaj", lambda s: None)
    assert session.post.call_count == 4
    assert not cas._pending
    session.close.assert_called_once()
    assert all(call.kwargs["data"].get("password") != "secret" for call in session.post.call_args_list[1:])


@pytest.mark.parametrize(("value", "seconds"), [('"60"', 60), ("2", 120), ('""', 60), ('"900"', 600)])
def test_code_ttl_uses_the_units_of_the_cas_countdown_and_caps_the_wait(value, seconds):
    assert cas.code_ttl(f"<script>$.saj.cas.TempoConfiguracaoDuploFator = {value} || 1;</script>") == seconds


def test_expiration_uses_the_announced_deadline_without_posting_and_preserves_refusals(code_login):
    now = [1000.0]
    page = CODE_PAGE + '<script>$.saj.cas.TempoConfiguracaoDuploFator = "60" || 1;</script>'
    session = password_session("")
    answering(session, page, CODE_REFUSAL_PAGE)
    with pytest.raises(base.EsajCodeRequired):
        cas.login("tjam-esaj", session=session, clock=lambda: now[0])
    now[0] += 59
    with pytest.raises(cas.LoginRejected):
        cas.submit_code("000000", "tjam-esaj", clock=lambda: now[0])
    now[0] += 1
    with pytest.raises(cas.EsajCodeExpired):
        cas.submit_code("123456", "tjam-esaj", clock=lambda: now[0])
    assert session.post.call_count == 2
    session.close.assert_called_once()
    assert not cas._pending
    assert len(session_pool.refusals.all()[0][2].counted) == 1

    new = password_session(CODE_PAGE)
    with pytest.raises(base.EsajCodeRequired):
        cas.login("tjam-esaj", session=new)
    for _ in range(2):
        session_pool.record_login_refusal(
            "tjam-esaj", cas.LoginRejected(reason="otp_refused"), cas.time.time(), spends=login_refusals.EMAIL_CODE
        )
    with pytest.raises(session_pool.LoginDeferred):
        cas.submit_code("000000", "tjam-esaj")
    assert new.post.call_count == 1


def test_challenge_expires_and_releases_its_session_without_a_call(monkeypatch, code_login):
    monkeypatch.setattr(cas, "CODE_TTL", 0.02)
    closed = Event()
    sessions = []
    session_class = cas.requests.Session

    def create(**kwargs):
        session = session_class(**kwargs)
        close = session.close

        def release():
            close()
            closed.set()

        monkeypatch.setattr(session, "post", Mock(return_value=response(CODE_PAGE, url=TJAM_LOGIN)))
        monkeypatch.setattr(session, "close", Mock(side_effect=release))
        sessions.append((session, session.curl))
        return session

    monkeypatch.setattr(cas.requests, "Session", create)
    with pytest.raises(base.EsajCodeRequired):
        cas.login("tjam-esaj")
    assert closed.wait(5)
    assert not cas._pending
    ((session, handle),) = sessions
    session.close.assert_called_once()
    assert handle._curl is None
    with pytest.raises(cas.EsajCodeExpired):
        cas.submit_code("123456", "tjam-esaj")


def test_expired_owner_is_removed_by_a_timer_without_another_call(monkeypatch, code_login):
    timers = []

    def make_timer(delay, callback, args):
        timers.append((delay, lambda: callback(*args)))
        return Mock()

    monkeypatch.setattr(cas.threading, "Timer", make_timer)
    subject = calls.user.set("fictional-user")
    session = password_session(CODE_PAGE)
    try:
        with pytest.raises(base.EsajCodeRequired):
            cas.login("tjam-esaj", session=session)
    finally:
        calls.user.reset(subject)

    _, expire = timers[0]
    expire()
    assert next(iter(cas._expired.values())).owner[1] == "fictional-user"
    delay, forget_owner = timers[1]
    assert delay == cas.EXPIRED_TTL
    forget_owner()
    assert not cas._expired
    assert not cas._pending
    session.close.assert_called_once()


@pytest.mark.anyio
@pytest.mark.parametrize("message", ["O código de validação expirou.", "Token vencido."])
async def test_portal_expiry_is_reported_without_spending_the_budget(code_login, message):
    session = password_session("")
    page = f'{CODE_PAGE}<div id="avisoTokenInvalido">{message}</div>'
    answering(session, CODE_PAGE, page)
    with pytest.raises(base.EsajCodeRequired):
        cas.login("tjam-esaj", session=session)
    mcp = server.create_server()
    with pytest.raises(ToolError, match=r"(?s)\[code_expired\].*iniciar outro login"):
        await mcp.call_tool("esaj_verify_login_code", {"code": "123456", "portal": "tjam-esaj"})
    assert session.post.call_count == 2
    assert not session_pool.refusals.all()
    assert not cas._pending
    session.close.assert_called_once()


def test_a_repeated_challenge_alone_does_not_confirm_an_incorrect_code(code_login):
    session = password_session(CODE_PAGE)
    with pytest.raises(base.EsajCodeRequired):
        cas.login("tjam-esaj", session=session)
    with pytest.raises(errors.PortalError):
        cas.submit_code("123456", "tjam-esaj")
    assert not session_pool.refusals.all()


@pytest.mark.anyio
async def test_rate_limited_confirmation_keeps_the_challenge_for_retry(code_login):
    session = password_session(CODE_PAGE)
    with pytest.raises(base.EsajCodeRequired):
        cas.login("tjam-esaj", session=session)
    session.post.return_value = response(CODE_REFUSAL_PAGE, status=429, url=TJAM_LOGIN)
    mcp = server.create_server()
    with pytest.raises(ToolError, match=r"(?s)\[rate_limited\].*aguarde"):
        await mcp.call_tool("esaj_verify_login_code", {"code": "123456", "portal": "tjam-esaj"})
    assert not session_pool.refusals.all()
    session.close.assert_not_called()
    session.cookies.jar.append(SimpleNamespace(name="CASTGC"))
    session.post.return_value = response(url=TJAM_LOGIN)
    assert cas.submit_code("123456", "tjam-esaj") is session
    assert not cas._pending


@pytest.mark.parametrize("failure", [500, 503, Timeout("fictional request details")])
def test_unavailable_confirmation_does_not_spend_the_budget(code_login, failure):
    session = password_session(CODE_PAGE)
    with pytest.raises(base.EsajCodeRequired):
        cas.login("tjam-esaj", session=session)
    if isinstance(failure, int):
        session.post.return_value = response(CODE_PAGE, status=failure, url=TJAM_LOGIN)
    else:
        session.post.side_effect = failure
    with pytest.raises(cas.LoginFailed) as error:
        cas.submit_code("123456", "tjam-esaj")
    assert error.value.reason == "portal_unavailable"
    assert "fictional request details" not in str(error.value)
    assert not session_pool.refusals.all()
    assert cas._pending


def test_only_the_originating_tenant_and_oauth_user_can_confirm_and_rotation_drops_the_challenge(code_login):
    original = password_session(CODE_PAGE)
    values = {"TJAM_ESAJ_USERNAME": "000.000.000-00", "TJAM_ESAJ_PASSWORD": "fictional-original"}
    with credentials.scope("fictional-office", values):
        initiator = calls.user.set("fictional-user-a")
        try:
            with pytest.raises(base.EsajCodeRequired):
                cas.login("tjam-esaj", session=original)
            with credentials.scope("fictional-other-office", values), pytest.raises(errors.InputError):
                cas.submit_code("123456", "tjam-esaj")
            other_user = calls.user.set("fictional-user-b")
            try:
                with pytest.raises(errors.InputError, match="Nenhum login aguardando código"):
                    cas.submit_code("123456", "tjam-esaj")
                with pytest.raises(base.EsajCodeRequired) as waiting:
                    cas.login("tjam-esaj", session=original)
                assert not waiting.value.owned
                assert not waiting.value.emails
            finally:
                calls.user.reset(other_user)
            original.close.assert_not_called()
            with credentials.scope("fictional-office", {**values, "TJAM_ESAJ_PASSWORD": "fictional-rotated"}):
                with pytest.raises(errors.InputError, match="Nenhum login aguardando código"):
                    cas.submit_code("123456", "tjam-esaj")
                original.close.assert_called_once()
                new = password_session(CODE_PAGE)
                with pytest.raises(base.EsajCodeRequired):
                    cas.login("tjam-esaj", session=new)
                assert new.post.call_args.kwargs["data"]["password"] == "fictional-rotated"
        finally:
            calls.user.reset(initiator)
    assert original.post.call_count == 1


@pytest.mark.anyio
async def test_a_stale_hosted_scope_cannot_post_or_discard_a_challenge(code_login, tmp_path):
    vault = Vault(tmp_path / "vault", load_key(generate_key()))
    office = {"id": "fictional-office", "customer": "", "connectors": ["esaj"], "mode": "hosted"}
    cache = OfficeCache(vault)
    vault.put(office["id"], {"TJAM_ESAJ_USERNAME": "000.000.000-00", "TJAM_ESAJ_PASSWORD": "fictional-original"})
    mcp = server.create_server()
    arguments = {"code": "123456", "portal": "tjam-esaj"}
    old, new = password_session(CODE_PAGE), password_session("")
    answering(new, CODE_PAGE, None)
    with cache.scope(office):
        with pytest.raises(base.EsajCodeRequired):
            cas.login("tjam-esaj", session=old)
        vault.update(office["id"], "TJAM_ESAJ_PASSWORD", "fictional-rotated")
        with pytest.raises(ToolError, match=r"\[credentials_changed\]"):
            await mcp.call_tool("esaj_verify_login_code", arguments)
        old.close.assert_not_called()
        with cache.scope(office), pytest.raises(base.EsajCodeRequired):
            cas.login("tjam-esaj", session=new)
        old.close.assert_called_once()
        with pytest.raises(ToolError, match=r"\[credentials_changed\]"):
            await mcp.call_tool("esaj_verify_login_code", arguments)
        with pytest.raises(errors.JurisyncError, match="mudaram durante a chamada"):
            cas.login("tjam-esaj", session=old)
        new.close.assert_not_called()
        assert new.post.call_count == old.post.call_count == 1
    with cache.scope(office):
        assert cas.submit_code("123456", "tjam-esaj") is new


def test_concurrent_login_attempts_send_only_one_email(code_login):
    first_entered, release, second_entered = Event(), Event(), Event()
    session = password_session(CODE_PAGE)

    def post(_url, **_kwargs):
        first_entered.set()
        assert release.wait(5)
        return response(CODE_PAGE, url=TJAM_LOGIN)

    def start(entered):
        entered.set()
        with pytest.raises(base.EsajCodeRequired):
            cas.login("tjam-esaj", session=session)

    session.post.side_effect = post
    with ThreadPoolExecutor(2) as threads:
        try:
            first = threads.submit(start, Event())
            assert first_entered.wait(5)
            second = threads.submit(start, second_entered)
            assert second_entered.wait(5)
        finally:
            release.set()
        first.result(timeout=5)
        second.result(timeout=5)
    assert session.post.call_count == 1


@pytest.mark.parametrize("first_accepted", [False, True])
def test_concurrent_confirmations_keep_each_codes_result(first_accepted, code_login):
    first_entered, release, second_entered = Event(), Event(), Event()
    session = password_session(CODE_PAGE)
    pool = session_pool.SessionPool(login=cas.login, refresh=cas.refresh, close=lambda s: s.close())
    with pytest.raises(base.EsajCodeRequired):
        cas.login("tjam-esaj", session=session)

    def post(_url, *, data, **_kwargs):
        if data["token"] == "000000":
            first_entered.set()
            assert release.wait(5)
            if not first_accepted:
                return response(CODE_REFUSAL_PAGE, url=TJAM_LOGIN)
        session.cookies.jar.append(SimpleNamespace(name="CASTGC"))
        return response(url=TJAM_LOGIN)

    def verify(code, entered):
        entered.set()
        return pool.complete_login("tjam-esaj", lambda: cas.submit_code(code, "tjam-esaj"))

    session.post.side_effect = post
    with ThreadPoolExecutor(2) as threads:
        try:
            first = threads.submit(verify, "000000", Event())
            assert first_entered.wait(5)
            second = threads.submit(verify, "123456", second_entered)
            assert second_entered.wait(5)
        finally:
            release.set()
        if first_accepted:
            first.result(timeout=5)
            with pytest.raises(errors.InputError, match="Nenhum login aguardando código"):
                second.result(timeout=5)
        else:
            with pytest.raises(cas.LoginRejected, match="recusou o código"):
                first.result(timeout=5)
            second.result(timeout=5)
    assert [call.kwargs["data"]["token"] for call in session.post.call_args_list[1:]] == (
        ["000000"] if first_accepted else ["000000", "123456"]
    )
    assert pool.run("tjam-esaj", lambda s: s) is session
    assert not session_pool.refusals.all()
    pool.close()


@pytest.mark.parametrize("code", ["12345", "abcdef", "1234567", "", "１２３４５６"])
def test_only_six_ascii_digits_are_taken_and_only_by_a_waiting_login(code_login, code):
    with pytest.raises(errors.InputError, match="6 dígitos"):
        cas.submit_code(code, "tjam-esaj")
    with pytest.raises(errors.InputError, match="Nenhum login aguardando código"):
        cas.submit_code("123456", "tjam-esaj")


def test_a_certificate_login_signs_the_new_challenge_with_the_code(monkeypatch, code_login):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    cert = SimpleNamespace(public_bytes=lambda encoding: b"der")
    monkeypatch.setattr(cas.credentials, "has", lambda name: name == "PJE_A1_P12")
    monkeypatch.setattr(cas, "load_certificate", lambda **k: (key, cert, ()))
    monkeypatch.setattr(cas, "challenge_from", lambda html: base64.b64encode(hashlib.sha256(html.encode()).digest()))
    session = password_session("")
    answering(session, CODE_PAGE, None)
    with pytest.raises(base.EsajCodeRequired):
        base.login("tjam-esaj", session=session)
    assert cas.submit_code("654321", "tjam-esaj") is session
    sent = session.post.call_args.kwargs["data"]
    assert sent["token"] == "654321"
    assert sent["certificadoSelecionado"] == base64.b64encode(b"der").decode()
    digest = hashlib.sha256(CODE_PAGE.encode()).digest()
    key.public_key().verify(
        base64.b64decode(sent["signature"]), digest, padding.PKCS1v15(), utils.Prehashed(hashes.SHA256())
    )


@pytest.mark.anyio
async def test_the_code_tool_finishes_the_waiting_login(monkeypatch, code_login):
    session = password_session("")
    answering(session, CODE_PAGE, None)
    monkeypatch.setattr(server.sessions, "_login", lambda portal: cas.login(portal, session=session))
    with pytest.raises(base.EsajCodeRequired):
        server.sessions.run("tjam-esaj", lambda s: None)
    mcp = server.create_server()
    assert next(tool for tool in await mcp.list_tools() if tool.name == "esaj_verify_login_code").annotations == WRITE
    result = await mcp.call_tool("esaj_verify_login_code", {"code": "123456", "portal": "tjam-esaj"})
    assert not result.is_error
    assert result.structured_content == {"success": True, "portal": "tjam-esaj", "loggedIn": True}
    assert session.post.call_args.kwargs["data"]["token"] == "123456"
    server.sessions.close()


@pytest.mark.anyio
@pytest.mark.parametrize("bad_code", ["Meu código fictício é 918273", {"segredo": "918273"}, 918273])
async def test_the_code_tool_returns_a_safe_error_for_invalid_input(code_login, bad_code):
    with pytest.raises(ToolError, match=r"\[invalid_input\].*6 dígitos") as error:
        await server.create_server().call_tool("esaj_verify_login_code", {"code": bad_code, "portal": "tjam-esaj"})
    assert "918273" not in str(error.value)
    assert "ref=c-" in str(error.value)


def test_public_read_distinguishes_waiting_and_expired_and_masks_unicode(monkeypatch, code_login):
    html = CODE_PAGE.replace("fulana@exemplo.com.br", "A\u0301urea@exêmplo.test").replace(
        'DeEmailAlternativo = ""', 'DeEmailAlternativo = "ambíguo@inválido"'
    )
    session = password_session(html)
    monkeypatch.setattr(server.sessions, "_login", lambda portal: cas.login(portal, session=session))
    monkeypatch.setattr(public, "run", lambda read: read(None))

    def access():
        return server.public_call("tjam-esaj", lambda s: {}, lambda s: {})["acesso"]

    waiting = access()
    assert waiting["motivo"] == "code_required"
    assert waiting["destinatarios"] == ["Á***@exêmplo.test"]
    assert "esaj_verify_login_code" in waiting["aviso"]
    assert "urea" not in str(waiting) and "ambíguo" not in str(waiting)
    other = calls.user.set("fictional-other-user")
    try:
        foreign = access()
        assert "destinatarios" not in foreign
        assert "usuário que iniciou o login" in foreign["aviso"]
    finally:
        calls.user.reset(other)
    pending = cas._pending[("", "tjam-esaj")]
    cas._expire(("", "tjam-esaj"), pending.marker, cas.time.monotonic)
    expired = access()
    assert expired["motivo"] == "code_expired"
    assert "iniciar outro login" in expired["aviso"]
    assert "destinatarios" not in expired


@pytest.mark.parametrize("suspended", [False, True])
def test_esaj_otp_refusal_guides_the_user_to_email(monkeypatch, suspended):
    refused = cas.LoginRejected(reason="otp_refused")
    refused.suspended, refused.refusals = suspended, 3
    monkeypatch.setattr(server.sessions, "run", Mock(side_effect=refused))
    monkeypatch.setattr(public, "run", lambda read: read(None))
    access = server.public_call("tjam-esaj", lambda s: {}, lambda s: {})["acesso"]
    tool_error = str(server.needs_login(refused))
    assert "[otp_refused]" in tool_error and access["motivo"] == "otp_refused"
    for message in (tool_error, access["aviso"]):
        assert "e-mail" in message
        assert "QR" not in message and "relógio" not in message


def test_the_certificate_wins_when_the_account_has_one(monkeypatch):
    monkeypatch.setenv("TJAM_ESAJ_USERNAME", "000.000.000-00")
    monkeypatch.setenv("TJAM_ESAJ_PASSWORD", "secret")
    monkeypatch.setattr(cas.credentials, "has", lambda name: name == "PJE_A1_P12")
    assert not base.uses_password(portals.esaj("tjam-esaj"))
    monkeypatch.setattr(cas.credentials, "has", lambda name: False)
    assert base.uses_password(portals.esaj("tjam-esaj"))
    monkeypatch.delenv("TJAM_ESAJ_PASSWORD")
    assert not base.uses_password(portals.esaj("tjam-esaj"))


def test_the_last_movements_table_does_not_repeat_the_full_table():
    # TJAM 2026-11-16: the detail page carries both tables; reading both doubled the first five movements.
    row = '<tr class="containerMovimentacao"><td>0{n}/11/2026</td><td></td><td>Movimento {n}</td></tr>'
    last = "".join(row.format(n=n) for n in (3, 2))
    full = "".join(row.format(n=n) for n in (3, 2, 1))
    html = f'<table id="tabelaUltimasMovimentacoes">{last}</table><table id="tabelaTodasMovimentacoes">{full}</table>'
    assert [m["text"] for m in parsers.movements(html)] == ["Movimento 3", "Movimento 2", "Movimento 1"]
    assert len(parsers.movements(f'<table id="tabelaUltimasMovimentacoes">{last}</table>')) == 2
    assert len(parsers.movements(f"<table>{full}</table>")) == 3


def test_a_bare_cpf_is_sent_in_the_mask_the_cas_expects(monkeypatch):
    monkeypatch.setenv("TJMS_ESAJ_USERNAME", "12345678901")
    monkeypatch.setenv("TJMS_ESAJ_PASSWORD", "secret")
    assert base.password_credentials(portals.esaj("tjms-esaj")) == ("123.456.789-01", "secret")
    monkeypatch.setenv("TJMS_ESAJ_USERNAME", "000.000.000-00")
    assert base.password_credentials(portals.esaj("tjms-esaj"))[0] == "000.000.000-00"
