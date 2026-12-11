"""pje_create_draft_handoff on the offline PJe, and the hosted exchange that hands its code to the browser.

Proven here, all offline: the guards run before any login (writes off, a malformed draftId or CPF, a portal without a
profile, no exchange endpoint, the office's limit), and a refused argument is named without its value; the tool makes
one dedicated login, finds the draft's own Não Protocolados link and keeps only the court host's cookies (never the
SSO's); its answer holds no cookie value; the code travels in the POST's body, never in a URL or a log; the exchange
answers only over effective https, once, to the court's origin only, and its audit holds no value; with two offices
enabled, a code serves only its own court's origin, once.

Every person, CPF, cookie and draft here is invented.
"""

import asyncio
import http.cookiejar
import json
import logging
import os
import re
from types import SimpleNamespace
from unittest import mock

import pytest
from mcp.client.client import Client
from starlette.applications import Starlette
from starlette.testclient import TestClient

from jurisync.connectors.pje import server
from jurisync.connectors.pje.filing import run as run_module
from jurisync.core import credentials, handoff
from jurisync.core.session_pool import SessionPool
from jurisync.hosted import handoff as hosted_handoff
from jurisync.hosted import throttle
from tests.connectors.pje.filing_support import AUTHOR, AUTHOR_CPF, make_server

BASE = "https://jurisync.example.invalid"
HOST = "pje1g.trf5.jus.br"
ORIGIN = f"https://{HOST}"
SSO = "sso.cloud.pje.jus.br"
# (domain, name, value, path): what a login on the server leaves in its jar, as observed live (values invented).
JAR = (
    (HOST, "JSESSIONID", "jsessao-ficticia-0001", "/pje"),
    (HOST, "KEYCLOAK_IDENTITY", "identidade-do-tribunal-ficticia", "/pje"),
    (HOST, "PJE-TRF5-1G-StickySessionRule", "rota-ficticia-7", "/"),
    (HOST, "ROUTER_ID", "roteador-ficticio-3", "/pje"),
    (HOST, "trf50fake01", "balanceador-ficticio-f5", "/"),
    (HOST, "OAuth_Token_Request_State", "estado-oauth-ficticio", "/"),
    (SSO, "KEYCLOAK_IDENTITY", "identidade-central-sso-ficticia", "/auth/realms/pje"),
    (SSO, "KEYCLOAK_SESSION", "sessao-central-sso-ficticia", "/auth/realms/pje"),
    (".jus.br", "_ga", "analytics-ficticio", "/"),
)
COURT_VALUES = tuple(value for domain, _, value, _ in JAR if domain == HOST)
OTHER_VALUES = tuple(value for domain, _, value, _ in JAR if domain != HOST)


def cookie(domain, name, value, path):
    dotted = domain.startswith(".")
    return http.cookiejar.Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=dotted,
        domain_initial_dot=dotted,
        path=path,
        path_specified=True,
        secure=True,
        expires=None,
        discard=False,
        comment=None,
        comment_url=None,
        rest={"HttpOnly": ""},
    )


@pytest.fixture
def fake(monkeypatch):
    """The offline PJe with one draft of the author in Não Protocolados; each dedicated login gets the jar above."""
    portal = make_server()
    draft = portal.new_draft()
    draft.active.append({"kind": "author", "name": AUTHOR, "cpf": AUTHOR_CPF})
    logins = []
    made = run_module.new_login

    def login(key):
        session = made(key)
        session.cookies = SimpleNamespace(jar=[cookie(*row) for row in JAR])
        logins.append(session)
        return session

    monkeypatch.setattr(run_module, "new_login", login)
    pool = SessionPool(
        login=lambda key: pytest.fail("the pooled read session was asked for"),
        refresh=lambda key, session: session,
        close=lambda session: None,
    )
    monkeypatch.setattr(server, "sessions", pool)
    monkeypatch.setitem(os.environ, "PJE_ALLOW_DRAFT_WRITES", "true")
    return SimpleNamespace(portal=portal, draft=draft, logins=logins)


@pytest.fixture
def exchange(monkeypatch):
    audit = []
    store = handoff.Handoffs(BASE, audit=lambda *event: audit.append(event))
    monkeypatch.setattr(handoff, "_active", store)
    return SimpleNamespace(store=store, audit=audit)


def call(arguments, name="pje_create_draft_handoff"):
    async def run():
        async with Client(server.create_server()) as client:
            return await client.call_tool(name, arguments)

    result = asyncio.run(run())
    return (result.content[0].text if result.is_error else result.structured_content), result.is_error


def arguments(fake, **extra):
    return {"draftId": fake.draft.id, "authorCpf": AUTHOR_CPF, **extra}


def exchange_app(store, served=lambda grant: True):
    return Starlette(routes=hosted_handoff.routes(store, served))


def code_of(result):
    """The code the tool's snippet sends in its body."""
    found = re.search(r'\\"code\\": \\"([A-Za-z0-9_-]{43})\\"', result["snippet"])
    assert found, result["snippet"]
    return found.group(1)


def trade(client, code, origin=ORIGIN, **headers):
    """The snippet's request: the code in a text/plain JSON body, the court's origin."""
    return client.post(
        handoff.PATH,
        content=json.dumps({"code": code}),
        headers={"Origin": origin, "Content-Type": "text/plain;charset=UTF-8", **headers},
    )


def test_the_answer_hands_a_code_and_never_a_cookie(fake, exchange):
    result, error = call(arguments(fake, authorName=AUTHOR))
    assert not error, result
    text = json.dumps(result, ensure_ascii=False)
    for value in COURT_VALUES + OTHER_VALUES:
        assert value not in text
    assert fake.draft.token not in text  # the draft's own link (its ca token) stays on the server too
    assert result["draftId"] == fake.draft.id and result["portal"] == "trf5-1g"
    assert result["openFirst"] == f"{ORIGIN}/robots.txt"
    assert result["exchangeUrl"] == f"{BASE}{handoff.PATH}"
    assert result["expiresInSeconds"] == handoff.TTL
    assert result["snippet"] == handoff.snippet(result["exchangeUrl"], code_of(result), ORIGIN)
    assert any("Protocolar" in step for step in result["steps"])
    assert "certificado" in result["aviso"]
    assert len(fake.logins) == 1  # one dedicated login, its HTTP client closed and no logout sent
    assert fake.logins[0].closed
    assert not any("logout" in url for url in fake.portal.urls)


def test_the_exchange_gives_the_court_cookies_once_and_never_the_sso(fake, exchange):
    result, error = call(arguments(fake))
    assert not error, result
    code = code_of(result)
    with TestClient(exchange_app(exchange.store), base_url=BASE) as client:
        answer = trade(client, code)
        assert answer.status_code == 200
        assert answer.headers["access-control-allow-origin"] == ORIGIN
        assert answer.headers["cache-control"] == "no-store"
        assert "access-control-allow-credentials" not in answer.headers
        body = answer.json()
        assert {cookie["value"] for cookie in body["cookies"]} == set(COURT_VALUES)
        assert {(cookie["name"], cookie["path"], cookie["secure"]) for cookie in body["cookies"]} == {
            (name, path, True) for domain, name, _, path in JAR if domain == HOST
        }
        for value in OTHER_VALUES:
            assert value not in answer.text
        assert body["draftUrl"].startswith(f"{ORIGIN}/pje/Processo/update.seam?")
        assert f"ca={fake.draft.token}" in body["draftUrl"] and "cid=" in body["draftUrl"]
        again = trade(client, code)
        assert again.status_code == 404 and again.content == b""
        assert "access-control-allow-origin" not in again.headers
    assert [event[3] for event in exchange.audit] == [handoff.ISSUED, handoff.DELIVERED]
    audit = repr(exchange.audit)
    for value in (*COURT_VALUES, *OTHER_VALUES, code, fake.draft.token, AUTHOR_CPF, AUTHOR):
        assert value not in audit


def test_cors_answers_only_the_court_origin(exchange):
    cookies = [{"name": "JSESSIONID", "value": "jsessao-ficticia-0002", "path": "/pje", "secure": True}]
    target = f"{ORIGIN}/pje/Processo/update.seam?idProcesso=1&ca=x&cid=1"

    def issue():
        return exchange.store.issue(
            tenant="office-a", portal="trf5-1g", origin=ORIGIN, subject="1", target=target, cookies=cookies
        )[0]

    with TestClient(exchange_app(exchange.store), base_url=BASE) as client:
        code = issue()
        # No preflight route: the snippet's text/plain body is a simple CORS request.
        assert client.options(handoff.PATH, headers={"Origin": ORIGIN}).status_code == 405
        # Without an Origin nothing is spent; from another origin the code is spent and nothing is given.
        assert client.post(handoff.PATH, content=json.dumps({"code": code})).status_code == 404
        assert exchange.store.pending("office-a") == 1
        other = trade(client, code, origin="https://evil.example.invalid")
        assert other.status_code == 404 and "jsessao" not in other.text
        assert "access-control-allow-origin" not in other.headers
        assert trade(client, code).status_code == 404
        # A malformed body is no code (nothing is spent); an office no longer served gets the same 404.
        code = issue()
        for body in ("abc", json.dumps({"code": "abc"}), json.dumps([code]), json.dumps({"code": code}) + " " * 300):
            assert client.post(handoff.PATH, content=body, headers={"Origin": ORIGIN}).status_code == 404
        assert exchange.store.pending("office-a") == 1
    with TestClient(exchange_app(exchange.store, served=lambda grant: False), base_url=BASE) as client:
        assert trade(client, code).status_code == 404
    assert [event[3] for event in exchange.audit].count(handoff.DELIVERED) == 0


def test_a_code_of_one_office_never_serves_another(fake, exchange):
    with credentials.scope("office-a", {"PJE_ALLOW_DRAFT_WRITES": "true"}):
        result, error = call(arguments(fake))
    assert not error, result
    code = code_of(result)
    served = mock.Mock(side_effect=lambda grant: grant.tenant == "office-b")
    with TestClient(exchange_app(exchange.store, served), base_url=BASE) as client:
        assert trade(client, code).status_code == 404
    assert served.call_args.args[0].tenant == "office-a"
    assert exchange.audit[-1][0] == "office-a" and exchange.audit[-1][3] == handoff.REFUSED


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"portal": "trf3-2g"}, "invalid_input"),  # a PJe portal without a filing profile
        ({"portal": "nao-existe"}, "invalid_input"),
        ({"writes": ""}, "writes_disabled"),
        ({"endpoint": None}, "not_supported"),
        ({"full": True}, "busy"),
    ],
)
def test_every_guard_runs_before_any_login(fake, exchange, monkeypatch, change, code):
    if "writes" in change:
        monkeypatch.setitem(os.environ, "PJE_ALLOW_DRAFT_WRITES", change["writes"])
    if "endpoint" in change:
        monkeypatch.setattr(handoff, "_active", None)
    if change.get("full"):
        for _ in range(handoff.PER_OFFICE):
            exchange.store.issue(
                tenant="local", portal="trf5-1g", origin=ORIGIN, subject="1", target=f"{ORIGIN}/x", cookies=[]
            )
    text, error = call(arguments(fake, **({"portal": change["portal"]} if "portal" in change else {})))
    assert error
    assert f"[{code}]" in text or "valid portal" in text or "Input should be" in text, text
    assert fake.logins == []
    assert fake.portal.requests == []


def test_a_draft_not_listed_by_the_author_hands_nothing(fake, exchange):
    text, error = call({"draftId": "123456", "authorCpf": AUTHOR_CPF})
    assert error and "[not_found]" in text
    assert exchange.store.pending("local") == 0
    assert len(fake.logins) == 1 and fake.logins[0].closed


def test_another_author_in_the_active_pole_hands_nothing(fake, exchange):
    text, error = call(arguments(fake, authorName="Outra Pessoa Inventada"))
    assert error, text
    assert exchange.store.pending("local") == 0


def test_a_hosted_app_serves_the_exchange_only_on_https():
    from contracts.export import OPENAPI
    from jurisync.hosted import app as hosted
    from jurisync.hosted.store import Store
    from jurisync.hosted.vault import Vault

    previous = handoff.active()
    try:
        hosted.build_app(BASE, mock.Mock(spec=Store), mock.Mock(spec=Vault), ["pje"])
        active = handoff.active()
        assert active is not None and active.base_url == BASE
        hosted.build_app("http://127.0.0.1:8000", mock.Mock(spec=Store), mock.Mock(spec=Vault), ["pje"])
        assert handoff.active() is None
    finally:
        handoff.activate(previous)
    paths = json.loads(OPENAPI.read_text(encoding="utf-8"))["paths"]
    assert list(paths[handoff.PATH]) == ["post"] and f"{handoff.PATH}/{{code}}" not in paths


def test_the_hosted_audit_and_office_check_carry_no_value():
    from jurisync.hosted import app as hosted

    store = mock.Mock()
    hosted.handoff_audit(store, "office-a", "trf5-1g", "9001", handoff.DELIVERED)
    store.log.assert_called_once_with("office-a", "handoff", "rascunho no navegador: entregue", "trf5-1g rascunho 9001")
    grant = handoff.Grant("office-a", "trf5-1g", ORIGIN, "9001", 0.0, target=f"{ORIGIN}/x", cookies=[])
    store.tenant.return_value = {"mode": "hosted", "connectors": ["pje"]}
    assert hosted.handoff_served(store, grant)
    store.tenant.return_value = {"mode": "hosted", "connectors": ["eproc"]}
    assert not hosted.handoff_served(store, grant)
    store.tenant.return_value = None
    assert not hosted.handoff_served(store, grant)


@pytest.mark.parametrize(
    ("given", "field"),
    [
        ({"draftId": "DRAFT", "authorCpf": "123.456.789-09 "}, "authorCpf"),  # a trailing space: over the schema
        ({"authorCpf": "123.456.789-09"}, "draftId"),  # a valid CPF without draftId
        ({"draftId": "DRAFT", "authorCpf": "123.456.789-0"}, "authorCpf"),  # one digit short, within the schema
        ({"draftId": "DRAFT", "authorCpf": "1234567890a"}, "authorCpf"),
        ({"draftId": "12a", "authorCpf": "123.456.789-09"}, "draftId"),
    ],
)
def test_a_malformed_draft_or_cpf_is_named_without_its_value_before_any_login(fake, exchange, given, field):
    given = {key: fake.draft.id if value == "DRAFT" else value for key, value in given.items()}
    text, error = call(given)
    assert error and "[invalid_input]" in text and field in text and "ref=" in text, text
    shown = text.split("ref=")[0]  # the call's ref is random hex
    for value in ("123.456.789", "12345678909", "1234567890", "input_value", "12a"):
        assert value not in shown, text
    assert fake.logins == [] and fake.portal.requests == []
    assert exchange.store.pending("local") == 0


def test_the_code_never_reaches_a_url_or_a_log(fake, exchange, caplog):
    caplog.set_level(logging.DEBUG)
    result, error = call(arguments(fake))
    assert not error, result
    code = code_of(result)
    assert code not in result["exchangeUrl"] and result["snippet"].count(code) == 1
    with TestClient(exchange_app(exchange.store), base_url=BASE) as client:
        answer = trade(client, code)
        assert answer.status_code == 200
        assert str(answer.request.url) == f"{BASE}{handoff.PATH}"
    logged = caplog.text + repr([(record.msg, record.args) for record in caplog.records])
    assert code not in logged
    assert [event[3] for event in exchange.audit] == [handoff.ISSUED, handoff.DELIVERED]


def test_a_code_in_the_path_is_no_route_and_spends_nothing(exchange):
    target = f"{ORIGIN}/pje/Processo/update.seam?idProcesso=1&ca=x&cid=1"
    code, _ = exchange.store.issue(
        tenant="office-a", portal="trf5-1g", origin=ORIGIN, subject="1", target=target, cookies=[]
    )
    with TestClient(exchange_app(exchange.store), base_url=BASE) as client:
        assert client.post(f"{handoff.PATH}/{code}", headers={"Origin": ORIGIN}).status_code == 404
    assert exchange.store.pending("office-a") == 1


def test_the_exchange_reads_no_code_over_plain_http(exchange):
    target = f"{ORIGIN}/pje/Processo/update.seam?idProcesso=1&ca=x&cid=1"
    cookies = [{"name": "JSESSIONID", "value": "jsessao-ficticia-0003", "path": "/pje", "secure": True}]
    code, _ = exchange.store.issue(
        tenant="office-a", portal="trf5-1g", origin=ORIGIN, subject="1", target=target, cookies=cookies
    )
    take = mock.Mock(wraps=exchange.store.take)
    exchange.store.take = take
    app = exchange_app(exchange.store)
    plain = "http://jurisync.example.invalid"
    with TestClient(app, base_url=plain) as client:
        assert trade(client, code).status_code == 404
    # X-Forwarded-Proto counts only from the proxy on this host.
    with TestClient(throttle.behind_local_proxy(app), base_url=plain) as client:
        assert trade(client, code, **{"X-Forwarded-Proto": "https"}).status_code == 404
    with TestClient(throttle.behind_local_proxy(app), base_url=plain, client=("127.0.0.1", 50000)) as client:
        assert trade(client, code, **{"X-Forwarded-Proto": "http"}).status_code == 404
        take.assert_not_called()  # never looked up, never spent
        assert exchange.store.pending("office-a") == 1
        answer = trade(client, code, **{"X-Forwarded-Proto": "https"})
        assert answer.status_code == 200 and answer.json()["cookies"] == cookies
    assert take.call_count == 1


def test_with_two_offices_enabled_a_code_serves_only_its_own_court_once(exchange):
    """The code is a bearer credential (docs: "Quem recebe o código"): the exchange does not authenticate the browser,
    so it cannot tell office A's from office B's. What binds a code is its court's origin, its single use and its TTL."""
    from jurisync.hosted import app as hosted

    offices = mock.Mock()
    offices.tenant.side_effect = lambda tenant: {"mode": "hosted", "connectors": ["pje"]}
    origin_b = "https://pje2g.trf5.jus.br"

    def issue(tenant, portal, origin, value):
        cookies = [{"name": "JSESSIONID", "value": value, "path": "/pje", "secure": True}]
        target = f"{origin}/pje/Processo/update.seam?idProcesso=1&ca=x&cid=1"
        return exchange.store.issue(
            tenant=tenant, portal=portal, origin=origin, subject="1", target=target, cookies=cookies
        )[0]

    served = mock.Mock(side_effect=lambda grant: hosted.handoff_served(offices, grant))
    with TestClient(exchange_app(exchange.store, served), base_url=BASE) as client:
        # A's code from B's court: refused and spent, nothing of A's handed over.
        stray = issue("office-a", "trf5-1g", ORIGIN, "sessao-ficticia-a-1")
        refused = trade(client, stray, origin=origin_b)
        assert refused.status_code == 404 and "sessao-ficticia" not in refused.text
        assert trade(client, stray).status_code == 404
        # A's code from A's court: once, with A's session only; B's code still serves B, from B's court.
        code_a = issue("office-a", "trf5-1g", ORIGIN, "sessao-ficticia-a-2")
        code_b = issue("office-b", "trf5-2g", origin_b, "sessao-ficticia-b-1")
        answer = trade(client, code_a)
        assert answer.status_code == 200 and answer.headers["access-control-allow-origin"] == ORIGIN
        assert [cookie["value"] for cookie in answer.json()["cookies"]] == ["sessao-ficticia-a-2"]
        assert trade(client, code_a).status_code == 404
        assert trade(client, code_a, origin=origin_b).status_code == 404
        other = trade(client, code_b, origin=origin_b)
        assert other.status_code == 200 and other.headers["access-control-allow-origin"] == origin_b
        assert [cookie["value"] for cookie in other.json()["cookies"]] == ["sessao-ficticia-b-1"]
    assert [grant.tenant for grant in (made.args[0] for made in served.call_args_list)] == ["office-a", "office-b"]
    assert [(tenant, outcome) for tenant, _, _, outcome in exchange.audit if outcome != handoff.ISSUED] == [
        ("office-a", handoff.WRONG_ORIGIN),
        ("office-a", handoff.DELIVERED),
        ("office-b", handoff.DELIVERED),
    ]
