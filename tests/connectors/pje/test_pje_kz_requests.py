"""PJe-KZ requests spared per session: the token renewal, the process id lookup and the expedientes and audiências
the ciência check reads, without ever reusing a list that may no longer tell the ciência state."""

import base64
import json

import pytest

from jurisync.connectors.pje import inbox, kz, kz_documents, kz_search, process
from jurisync.connectors.pje.auth import sessions
from tests.connectors.pje.test_pje_kz import NUMBER, Response, Session, fixture

START = 1_800_000_000.0  # wall clock of the tests (the token's iat)
LIFETIME = 300  # seconds of a fictitious access token


def token(issued):
    claims = {"id": 42, "instancia": 1, "iat": int(issued), "exp": int(issued) + LIFETIME}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"h.{payload}.s"


class TokenSession(Session):
    """``Session`` whose tokens carry ``iat`` and ``exp``, as the portal's do."""

    def __init__(self, clock, **kwargs):
        super().__init__(**kwargs)
        self.clock = clock

    def get(self, url, params=None, headers=None, **kwargs):
        if url.endswith("/token/refresh") and self.token_status == 201:
            self.calls.append(("/pje-seguranca/api/token/refresh", {}))
            return Response(201, {"access_token": token(self.clock["wall"])})
        return super().get(url, params, headers, **kwargs)


@pytest.fixture
def clock(monkeypatch):
    now = {"wall": START, "mono": 1000.0}
    monkeypatch.setattr(kz.time, "time", lambda: now["wall"])
    monkeypatch.setattr(kz.time, "monotonic", lambda: now["mono"])
    monkeypatch.setattr(kz_documents, "extract_document_text", lambda *a, **k: ("extracted", "texto"))
    return now


def advance(clock, seconds):
    clock["wall"] += seconds
    clock["mono"] += seconds


def count(session, suffix):
    return sum(path.endswith(suffix) for path, _ in session.calls)


def test_two_api_uses_on_one_session_renew_the_token_once(clock):
    session = TokenSession(clock)
    assert kz.Api(session, "trt7-1g").user == 42
    assert kz.Api(session, "trt7-1g").instance == 1
    assert count(session, "/token/refresh") == 1

    advance(clock, LIFETIME - kz.TOKEN_MARGIN)  # within the margin of its expiry: renewed again, once
    assert kz.Api(session, "trt7-1g").user == 42 and kz.Api(session, "trt7-1g").user == 42
    assert count(session, "/token/refresh") == 2


def test_a_due_token_is_renewed_before_the_next_request(clock):
    session = TokenSession(clock)
    assert kz.Api(session, "trt7-1g").user == 42
    advance(clock, LIFETIME)
    kz.Api(session, "trt7-1g").get("/processos", {"numero": NUMBER}, label="PJe process lookup")
    paths = [path for path, _ in session.calls]
    assert paths[-2:] == ["/pje-seguranca/api/token/refresh", "/pje-comum-api/api/processos"]


def test_the_session_check_always_asks_the_portal_and_its_claims_serve_the_reads(clock):
    session = TokenSession(clock)
    assert sessions.is_authenticated(session, "trt7-1g") and sessions.is_authenticated(session, "trt7-1g")
    assert count(session, "/token/refresh") == 2
    assert kz.Api(session, "trt7-1g").user == 42
    assert count(session, "/token/refresh") == 2


def test_an_expired_session_still_raises_and_forgets_its_token(clock):
    session = TokenSession(clock)
    assert kz.Api(session, "trt7-1g").user == 42
    original = session.get

    def expired(url, params=None, headers=None, **kwargs):
        if "/pje-comum-api/" in url:
            return Response(401, {})
        return original(url, params, headers, **kwargs)

    session.get = expired
    with pytest.raises(kz.SessionExpired):
        kz.Api(session, "trt7-1g").get("/processos", {"numero": NUMBER}, label="PJe process lookup")
    assert kz.kept_claims(session) is None


def test_claims_without_an_expiry_serve_one_api_only(clock):
    session = Session()  # the plain fixture token has neither iat nor exp
    assert kz.Api(session, "trt7-1g").user == 42
    assert kz.Api(session, "trt7-1g").user == 42
    assert count(session, "/token/refresh") == 2


def test_get_process_then_read_documents_read_the_expedientes_and_audiencias_once(clock):
    session = TokenSession(clock, expedientes=lambda params: fixture(f"expedientes_pagina_{params.get('pagina', 1)}"))
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    before = len(session.calls)
    read = process.read_documents(NUMBER, ["9000005"], portal="trt7-1g", session=session)
    assert read["success"] and read["ciencia"] == {"estado": "nenhuma"}
    assert count(session, "/expedientes") == 2  # its two pages, once
    assert count(session, "/audiencias") == 1 and count(session, "/token/refresh") == 1
    assert [path for path, _ in session.calls[before:]] == [
        "/pje-comum-api/api/processos/id/1000001/documentos/id/9000005/conteudo"
    ]


def test_inbox_and_process_share_complete_expedientes_on_the_same_session(clock):
    session = TokenSession(clock)
    assert inbox.read_inbox("trt7-1g", session=session)["inboxes"]
    assert process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)["expedientes"]["complete"]
    assert count(session, "/expedientes") == 1


def test_expedientes_with_changed_page_counts_are_never_reused(clock):
    def changing_pages(params):
        page = params.get("pagina", 1)
        data = fixture(f"expedientes_pagina_{page}")
        return data if page == 1 else {**data, "qtdPaginas": 3}

    session = TokenSession(clock, expedientes=changing_pages)
    for _ in range(2):
        result = process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
        assert result["expedientes"]["complete"] is False
    assert count(session, "/expedientes") == 4


def test_a_pending_act_is_still_reported_from_the_kept_expedientes(clock):
    session = TokenSession(clock, expedientes=lambda params: fixture(f"expedientes_pagina_{params.get('pagina', 1)}"))
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    read = process.read_documents(NUMBER, ["9000007"], portal="trt7-1g", session=session)
    assert read["ciencia"]["estado"] == "dada" and read["ciencia"]["intimacoes"][0]["expedienteId"] == "7000013"
    assert count(session, "/expedientes") == 2


def test_after_a_document_is_opened_the_next_read_asks_the_expedientes_again(clock):
    session = TokenSession(clock)
    process.read_documents(NUMBER, ["9000005"], portal="trt7-1g", session=session)
    assert count(session, "/expedientes") == 1
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    assert count(session, "/expedientes") == 2


def test_after_an_act_is_opened_the_next_read_asks_the_expedientes_again(clock):
    session = TokenSession(clock)
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    result = kz_search.search_process(session, NUMBER, portal="trt7-1g", ato_expediente="7000003")
    assert result["ciencia"]["estado"] == "dada" and count(session, "/expedientes") == 1
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    assert count(session, "/expedientes") == 2


def test_an_act_missing_from_the_kept_expedientes_is_looked_up_again(clock):
    session = TokenSession(clock)
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    kz_search.search_process(session, NUMBER, portal="trt7-1g", ato_expediente="7999999")
    assert count(session, "/expedientes") == 2


def test_expedientes_older_than_the_notice_window_are_read_again(clock):
    session = TokenSession(clock)
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    advance(clock, kz.NOTICE_SECONDS - 1)
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    assert count(session, "/expedientes") == 1 and count(session, "/audiencias") == 1
    advance(clock, 2)
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    assert count(session, "/expedientes") == 2 and count(session, "/audiencias") == 2


def test_incomplete_expedientes_are_never_reused(clock):
    session = TokenSession(clock, expedientes=lambda params: {**fixture("expedientes"), "totalRegistros": 25})
    for _ in range(2):
        result = process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
        assert result["expedientes"]["complete"] is False
    assert count(session, "/expedientes") == 2
    read = process.read_documents(NUMBER, ["9000005"], portal="trt7-1g", session=session)
    assert read["ciencia"]["estado"] == "desconhecida" and count(session, "/expedientes") == 3


def test_a_failed_read_drops_the_kept_expedientes(clock):
    session = TokenSession(clock)
    original = session.get

    def failing_hearings(url, params=None, headers=None, **kwargs):
        if url.endswith("/audiencias"):
            session.calls.append(("/audiencias", {}))
            return Response(500, {"codigoErro": "X"})
        return original(url, params, headers, **kwargs)

    session.get = failing_hearings
    result = process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    assert any(d["code"] == "audiencias_unavailable" for d in result["diagnostics"])
    assert kz.recall_notice(session, "1000001", "expedientes") is None
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    assert count(session, "/expedientes") == 2


def test_a_write_drops_the_kept_expedientes_and_process_timeline(clock):
    from jurisync.connectors.pje.kz_filing.api import KzFilingApi

    session = TokenSession(clock)
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    session.put = lambda url, **kwargs: Response(200, {})
    KzFilingApi(session, "trt7-1g").call("PUT", "/processos/id/2000001", label="PJe teste", body={})
    assert kz.recall_notice(session, "1000001", "expedientes") is None
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    assert count(session, "/timeline") == 2


def test_the_process_id_is_looked_up_once_per_session(clock):
    session = TokenSession(clock)
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    advance(clock, kz_search.MEMO_SECONDS + 1)
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    assert count(session, "/api/processos") == 1 and count(session, "/timeline") == 2


def test_a_document_read_does_not_ask_the_audiencias(clock):
    session = TokenSession(clock)
    process.read_documents(NUMBER, ["9000005"], portal="trt7-1g", session=session)
    assert count(session, "/audiencias") == 0
    assert count(session, "/partes") == 0
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    assert count(session, "/partes") == 1
    assert count(session, "/timeline") == 1


def test_loading_parties_does_not_extend_the_cached_timeline(clock):
    session = TokenSession(clock)
    process.read_documents(NUMBER, ["9000005"], portal="trt7-1g", session=session)
    advance(clock, kz_search.MEMO_SECONDS - 1)
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    assert count(session, "/partes") == 1 and count(session, "/timeline") == 1

    advance(clock, 2)
    process.fetch_process(NUMBER, "page", portal="trt7-1g", session=session)
    assert count(session, "/partes") == 2 and count(session, "/timeline") == 2
