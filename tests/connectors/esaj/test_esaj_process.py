"""Process detail on anonymised TJSP pages: the page's blocks, the second instance, the movements and their documents.

The fixtures keep the shapes TJSP served on 2026-11-27; every code, id, number, name and text is invented.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from jurisync.connectors.esaj import base, common, intimacoes, parsers, process, public, search, server
from jurisync.core.responses import BUDGET, compact
from jurisync.core.session_pool import MissingLogin, SessionPool

FIXTURES = Path(__file__).parent / "fixtures"
NUMBER = "0000001-00.2026.8.26.0001"
HOST = "https://esaj.tjsp.jus.br"


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def reply(text, url=f"{HOST}/x", status=200):
    return SimpleNamespace(
        status_code=status, url=url, text=text, content=text.encode(), json=lambda: json.loads(text), headers={}
    )


def test_a_movement_document_is_the_document_code_of_its_link_not_the_movement_sequence():
    # Live, the receipt check's 64 (the movement's sequence) was returned twice as documentId; the link names the
    # document by its nine-digit cdDocumento.
    first, second = parsers.movements(fixture("cpopg_movimentacoes.html"))
    assert first["documents"] == [
        {
            "documentId": "900000001",
            "sequence": "64",
            "title": "Proferido Despacho de Mero Expediente",
            "accessStatus": "flow_required",
        }
    ]
    assert second["documents"] == []
    assert second["text"] == "Juntada de Petição Intermediária"


def test_a_link_without_the_receipt_check_still_names_its_document():
    row = (
        '<tr class="containerMovimentacao"><td>01/11/2026</td><td>'
        '<a href="/cpopg/abrirDocumentoVinculadoMovimentacao.do?processo.codigo=AB1&amp;cdDocumento=123">Decisão</a>'
        '<a href="/cpopg/show.do?processo.codigo=AB1">outro processo</a></td></tr>'
    )
    (movement,) = parsers.movements(row)
    assert movement["documents"] == [
        {"documentId": "123", "sequence": None, "title": "Decisão", "accessStatus": "flow_required"}
    ]


def test_the_first_instance_page_gives_its_extra_fields_and_blocks():
    result = parsers.process(fixture("cpopg_show.html"), NUMBER)
    fields = result["fields"]
    assert fields["valorAcaoProcesso"] == "R$ 10.000,00"
    assert fields["dataHoraDistribuicaoProcesso"] == "10/01/2026 às 10:00 - Livre"
    assert result["filedAt"] == "2026-01-10T10:00:00"
    assert (fields["areaProcesso"], fields["numeroControleProcesso"]) == ("Cível", "2026/000001")
    assert fields["outrosAssuntos"] == "Práticas Abusivas"
    assert result["tags"] == ["Tramitação prioritária"]
    assert result["peticoesDiversas"] == [
        {"data": "2026-02-12", "tipo": "Pedido de Habilitação", "dataText": "12/02/2026"},
        {"data": "2026-02-20", "tipo": "Petições Diversas", "dataText": "20/02/2026"},
    ]
    assert result["incidentes"] == [
        {
            "recebidoEm": "2026-06-01",
            "classe": "Cumprimento de sentença (0000009-00.2026.8.26.0001)",
            "processNumber": "0000009-00.2026.8.26.0001",
            "codigo": "1A0009C",
            "recebidoEmText": "01/06/2026",
        }
    ]
    (apenso,) = result["apensos"]
    assert (apenso["processNumber"], apenso["apensamento"], apenso["codigo"]) == (
        "0000008-00.2026.8.26.0001",
        "05/05/2026",
        "1A0008A",
    )
    # "Não há audiências" and the note printed under the block are no hearings; the CDA table is not read as one.
    assert result["audiencias"] == []


def test_parties_come_in_the_common_shape_with_their_lawyers_and_cpf_masked():
    # Real shape (TJAL/TJSP, 2026-11-30): the role in span.tipoDeParticipacao, the name, then one span.mensagemExibindo
    # label per lawyer; names and numbers here are invented.
    page = fixture("cpopg_show.html").replace(
        '<tr class="fundoClaro"><td class="label">Reqdo</td><td class="nomeParteEAdvogado">Empresa Exemplo S.A.</td></tr>',
        '<tr class="fundoClaro"><td class="label"><span class="mensagemExibindo tipoDeParticipacao">Apelada:'
        '&nbsp;</span></td><td class="nomeParteEAdvogado">Beltrana Exemplo CPF 123.456.789-09 <br/>'
        '<span class="mensagemExibindo">Advogado:&nbsp;</span>Advogado Exemplo&nbsp;<input type="hidden"/><br/>'
        '<span class="mensagemExibindo">Advogada:&nbsp;</span>Advogada Exemplo&nbsp;</td></tr>',
    )
    assert parsers.process(page, NUMBER)["parties"] == [
        {"pole": "active", "role": "Reqte", "name": "Fulana de Tal", "advogados": []},
        {
            "pole": "passive",
            "role": "Apelada",
            "name": "Beltrana Exemplo CPF 123.***.***-09",
            "advogados": ["Advogado Exemplo", "Advogada Exemplo"],
        },
    ]


@pytest.mark.parametrize(
    ("role", "pole"),
    [
        ("Reqte", "active"),
        ("Exequente", "active"),
        ("Autor", "active"),
        ("Apelante:", "active"),
        ("Agravte", "active"),
        ("Reqda", "passive"),
        ("Réu", "passive"),
        ("Ré", "passive"),
        ("Executada", "passive"),
        ("Exectdo", "passive"),
        ("Apelada:", "passive"),
        ("Autoridade Coatora", "passive"),
        ("Recorrido", "passive"),
        ("Interessado", "other"),
        ("Advogado", "other"),
        (None, "other"),
    ],
)
def test_party_pole_reads_full_and_abbreviated_roles(role, pole):
    assert parsers.party_pole(parsers.party_role(role)) == pole


def test_future_hearings_are_read_by_their_header():
    page = fixture("cpopg_show.html").replace(
        '<tr><td id="processoSemAudiencias">Não há Audiências futuras vinculadas a este processo.</td></tr>',
        "<tr><th>Data</th><th>Audiência</th><th>Situação</th><th>Qt. Pessoas</th></tr>"
        "<tr><td>10/12/2026</td><td>Conciliação</td><td>Designada</td><td>2</td></tr>",
    )
    assert parsers.process(page, NUMBER)["audiencias"] == [
        {
            "data": "2026-12-10",
            "audiencia": "Conciliação",
            "situacao": "Designada",
            "qtPessoas": "2",
            "dataText": "10/12/2026",
        }
    ]


def test_the_second_instance_page_gives_rapporteur_body_judgments_and_composition():
    result = parsers.process(fixture("cposg_show.html"), NUMBER)
    fields = result["fields"]
    assert fields["relatorProcesso"] == "RELATOR EXEMPLO"
    assert fields["orgaoJulgadorProcesso"] == "99ª Câmara de Direito Privado"
    assert (fields["situacaoProcesso"], fields["secaoProcesso"]) == ("Julgado", "Direito Privado 2")
    assert fields["origemProcesso"].startswith("Comarca de Exemplo")
    assert result["tags"] == ["Julgado"]
    assert result["julgamentos"] == [
        {
            "data": "2026-09-01",
            "situacaoDoJulgamento": "Julgado",
            "decisao": "Deram provimento em parte ao recurso. V. U.",
            "dataText": "01/09/2026",
        }
    ]
    assert [member["participacao"] for member in result["composicaoJulgamento"]] == ["Relator", "2º"]
    assert result["numerosPrimeiraInstancia"][0]["processNumber"] == NUMBER
    assert result["incidentes"] == [] and result["apensos"] == []


SECOND_FIRST_PAGE = (
    '<tr class="fundoClaro movimentacaoProcesso"><td class="dataMovimentacaoProcesso">01/09/2026</td><td></td>'
    '<td class="descricaoMovimentacaoProcesso"><a class="linkMovVincProc" href="#?cdDocumento=12" cddocumento="12" '
    "onclick=\"javascript:jQuery.saj.validarAberturaIntimacaoNaoRecebida(event, this, 'RS0000000001', 12)\">"
    "Acórdão registrado</a></td></tr>"
    '<tr><td><a id="linkMaisRecolherMovimentacoes" href="javascript:" data-cursor="k2">Mais</a></td></tr>'
)
SECOND_LAST_PAGE = (
    '<tr class="fundoEscuro movimentacaoProcesso"><td class="dataMovimentacaoProcesso">01/03/2026</td><td></td>'
    '<td class="descricaoMovimentacaoProcesso">Distribuído por sorteio</td></tr>'
    '<tr id="metaPaginaMovimentacoes" data-tem-mais-paginas="false" data-cursor="k3"><td></td></tr>'
)


def test_second_instance_movements_page_by_the_link_then_the_meta_row():
    rows, cursor = parsers.movement_page(SECOND_FIRST_PAGE)
    assert cursor == "k2" and [row["text"] for row in rows] == ["Acórdão registrado"]
    # The second instance's "cdDocumento" repeats the movement sequence: it is no viewer document.
    assert rows[0]["documents"] == [
        {"documentId": None, "sequence": "12", "title": "Acórdão registrado", "accessStatus": "flow_required"}
    ]
    rows, cursor = parsers.movement_page(SECOND_LAST_PAGE)
    assert cursor is None and [row["text"] for row in rows] == ["Distribuído por sorteio"]
    more = SECOND_LAST_PAGE.replace('data-tem-mais-paginas="false"', 'data-tem-mais-paginas="true"')
    assert parsers.movement_page(more)[1] == "k3"


def test_get_process_in_the_second_instance_searches_by_number_and_pages_by_cdprocesso(monkeypatch):
    consulted, requested = [], []

    def consult(session, portal, path, **kwargs):
        consulted.append((path, kwargs.get("params")))
        # A single match: the second instance answers the search with the detail page itself, at search.do.
        return reply(fixture("cposg_show.html"), url=f"{HOST}/cposg/search.do")

    def request(session, portal, method, path, **kwargs):
        requested.append((method, path, kwargs["params"]))
        return reply(SECOND_FIRST_PAGE if "cursor" not in kwargs["params"] else SECOND_LAST_PAGE)

    monkeypatch.setattr(search, "consult", consult)
    monkeypatch.setattr(common, "request", request)
    result = base.load_process(None, "tjsp-esaj", NUMBER, "2g")
    assert result["instancia"] == "2g" and result["processCode"] == "RS0000000001"
    assert result["fields"]["relatorProcesso"] == "RELATOR EXEMPLO"
    assert [row["text"] for row in result["movements"]] == ["Acórdão registrado", "Distribuído por sorteio"]
    assert consulted[0][0] == "cposg/search.do" and consulted[0][1]["cbPesquisa"] == "NUMPROC"
    assert [params for _m, _p, params in requested] == [
        {"cdProcesso": "RS0000000001"},
        {"cdProcesso": "RS0000000001", "cursor": "k2"},
    ]
    assert {path for _m, path, _p in requested} == {"cposg/carregarMovimentacoesAjax.do"}


def test_several_second_instance_entries_read_the_first_and_list_the_rest(monkeypatch):
    listing = fixture("cposg_lista.html").replace("0000003-00.2026.8.26.0001", NUMBER)
    pages = iter([reply(listing, url=f"{HOST}/cposg/search.do"), reply(fixture("cposg_show.html"))])
    consulted = []

    def consult(session, portal, path, **kwargs):
        consulted.append((path, kwargs.get("params")))
        return next(pages)

    monkeypatch.setattr(search, "consult", consult)
    monkeypatch.setattr(process, "paged_movements", lambda *a, **k: process.MovementHistory([], complete=True))
    result = base.load_process(None, "tjsp-esaj", NUMBER, "2g")
    assert consulted[1] == ("cposg/show.do", {"processo.codigo": "RS0000000001"})
    assert result["alternatives"] == [{"codigo": "RS0000000002", "classe": "Agravo de Instrumento"}]


def test_an_instance_or_code_the_portal_does_not_take_is_refused_before_any_request(monkeypatch):
    monkeypatch.setattr(common, "request", lambda *a, **k: pytest.fail("no request expected"))
    monkeypatch.setattr(search, "consult", lambda *a, **k: pytest.fail("no request expected"))
    with pytest.raises(ValueError):
        base.load_process(None, "tjal-esaj", "0000001-00.2026.8.02.0001", "colegio_recursal")
    with pytest.raises(ValueError):
        base.load_process(None, "tjsp-esaj", NUMBER, "1g", "../x")


def process_route(monkeypatch, anonymous=False):
    monkeypatch.setattr(server.customers, "declared_method", lambda *_: None)
    monkeypatch.setattr(intimacoes, "check_ciencia", lambda *_: {"estado": "nenhuma"})
    monkeypatch.setattr(public, "run", lambda read: read(None))

    def run(_portal, read):
        if anonymous:
            raise MissingLogin("e-SAJ")
        return read(None)

    monkeypatch.setattr(server.sessions, "run", run)


def get_process(**options):
    return server.get_process("tjsp-esaj", NUMBER, **options)


def movement(text):
    return f'<tr class="containerMovimentacao"><td>01/12/2026</td><td>{text}</td></tr>'


@pytest.mark.parametrize("anonymous", [False, True])
def test_appeal_alternatives_and_tags_fit_in_the_final_json(monkeypatch, anonymous):
    process_route(monkeypatch, anonymous)
    classes = [f"Recurso {i} " + "a" * 1_980 for i in range(40)]
    tags = [f"Etiqueta {i} " + "b" * 1_980 for i in range(40)] + ["LONGA " + "z" * 3_280]
    listing = (
        '<div id="listagemDeProcessos">'
        + "".join(
            f'<div id="divProcesso{i}"><a class="linkProcesso" href="/cposg/show.do?processo.codigo=X{i}">'
            f'{NUMBER}</a><span class="classeProcesso">{classe}</span></div>'
            for i, classe in enumerate(classes)
        )
        + "</div>"
    )
    detail = (
        f'<div><span id="nuProcessoUnificadoFormatado">{NUMBER}</span>'
        + "".join(f'<span class="unj-tag">{tag}</span>' for tag in tags)
        + "</div>"
    )
    monkeypatch.setattr(
        search,
        "consult",
        lambda s, p, path, **k: reply(listing if path.endswith("search.do") else detail, url=f"{HOST}/{path}"),
    )
    pages, arguments = [], {}
    while True:
        result = get_process(instancia="2g", **arguments)
        assert len(compact(result)) <= BUDGET
        pages.append(result)
        if result["next"] is None:
            break
        arguments = result["next"]
        assert len(pages) < 10
    assert [item["classe"] for page in pages for item in page["alternatives"]] == classes[1:]
    assert [tag for page in pages for tag in page["tags"]] == [tag[:2_000] for tag in tags]
    tag_page = next(page for page in pages if page["tags"] and page["tags"][-1].startswith("LONGA"))
    assert tag_page["truncated"]["tags"] == [{"index": len(tag_page["tags"]) - 1, "shown": 2_000, "total": 3_286}]


def test_a_new_movement_before_next_requires_restarting(monkeypatch):
    process_route(monkeypatch)
    rows = [movement(f"Movimento {i} " + "x" * 1_980) for i in range(40)]
    monkeypatch.setattr(search, "consult", lambda *a, **k: reply(f'<span id="numeroProcesso">{NUMBER}</span>'))
    monkeypatch.setattr(common, "request", lambda *a, **k: reply("".join(rows)))
    first = get_process(code="X1")
    assert first["next"]
    with pytest.raises(ToolError, match=r"\[invalid_input\]"):
        get_process(code="X1", offset=first["next"]["offset"])
    rows.insert(0, movement("Movimento novo"))
    with pytest.raises(ToolError, match=r"(?s)\[results_changed\].*do início"):
        get_process(code="X1", **first["next"])


def test_process_text_keeps_sanitized_original_length_until_pagination(monkeypatch):
    process_route(monkeypatch)
    text = "x" * 3_280 + " https://example.test/private"
    monkeypatch.setattr(
        search,
        "consult",
        lambda *a, **k: reply(f'<span id="numeroProcesso">{NUMBER}</span><div id="classeProcesso">{text}</div>'),
    )
    monkeypatch.setattr(common, "request", lambda *a, **k: reply(movement(text)))
    result = get_process(code="X1")
    expected = {"shown": 2_000, "total": len("x" * 3_280 + " [url]")}
    assert result["truncated"]["fields"]["classeProcesso"] == expected
    assert result["movements"][0]["truncated"]["text"] == expected


def movement_history(monkeypatch, pages, *, text=lambda i: f"Movimento {i}"):
    process_route(monkeypatch)
    monkeypatch.setattr(search, "consult", lambda *a, **k: reply(f'<span id="numeroProcesso">{NUMBER}</span>'))
    asked = []

    def request(*a, params, **kwargs):
        page = int(params["cursor"].removeprefix("opaque-") or "1")
        asked.append(page)
        rows, next_page = pages[page]
        cursor = f'<tr id="trCursorMovimentacoes" data-cursor="opaque-{next_page}"></tr>' if next_page else ""
        return reply("".join(movement(text(i)) for i in rows) + cursor)

    monkeypatch.setattr(common, "request", request)
    return asked


def numbered_pages(count):
    return {
        page: (list(range(5 * (page - 1), 5 * page)), page + 1 if page < count else None)
        for page in range(1, count + 1)
    }


def test_insertion_in_the_middle_of_the_delivered_prefix_requires_restarting(monkeypatch):
    pages = numbered_pages(380)
    movement_history(monkeypatch, pages, text=lambda i: f"Movimento {i} " + "x" * 38)
    arguments = {}
    for _ in range(4):
        result = get_process(code="X1", **arguments)
        arguments = result["next"]
        assert arguments is not None
        if arguments["offset"] >= 1_000:
            break
    assert arguments["offset"] >= 1_000
    pages[100][0].insert(2, -1)
    with pytest.raises(ToolError, match=r"\[results_changed\]"):
        get_process(code="X1", **arguments)


@pytest.mark.parametrize("repeated_cursor", [False, True])
def test_a_movement_cycle_keeps_each_page_once_and_stops(monkeypatch, repeated_cursor):
    monkeypatch.setattr(process, "MAX_MOVEMENT_PAGES", 3)
    pages = numbered_pages(4)
    if repeated_cursor:
        pages[3] = (pages[3][0], 2)
    else:
        pages[3] = (pages[1][0], 4)
    asked = movement_history(monkeypatch, pages)
    result = get_process(code="X1")
    assert asked == [1, 2, 3]
    assert [row["text"] for row in result["movements"]] == [
        f"Movimento {i}" for i in range(15 if repeated_cursor else 10)
    ]
    assert result["total"] is None and result["next"] is None and result["movementsTruncated"]


def test_continuation_rereads_from_the_start_without_retaining_state(monkeypatch):
    pages = numbered_pages(12)
    asked = movement_history(monkeypatch, pages, text=lambda i: f"Movimento {i} " + "x" * 1_980)
    given, arguments = [], {}
    for _ in range(4):
        asked.clear()
        result = get_process(code="X1", **arguments)
        assert asked == list(range(1, len(asked) + 1))
        if not arguments:
            assert len(asked) < len(pages)
        assert "opaque-" not in compact(result)
        assert len(compact(result)) <= BUDGET
        given.extend(row["text"].split()[1] for row in result["movements"])
        if not result["next"]:
            break
        arguments = result["next"]
    assert given == [str(i) for i in range(60)]
    assert result["total"] == 60 and result["next"] is None


def test_a_history_larger_than_the_ajax_limit_ends_with_a_portal_warning(monkeypatch):
    monkeypatch.setattr(process, "MAX_MOVEMENT_PAGES", 3)
    asked = movement_history(monkeypatch, numbered_pages(4))
    result = get_process(code="X1")
    assert asked == [1, 2, 3]
    assert [row["text"] for row in result["movements"]] == [f"Movimento {i}" for i in range(15)]
    assert result["total"] is None and result["next"] is None and result["movementsTruncated"]
    assert "restante no portal" in result["movementsAviso"]


@pytest.mark.parametrize(("expires_on", "login_delay", "remaining"), [(2, 0, 2), (4, 0, 0), (2, 90, 0)])
def test_a_401_shares_the_ajax_and_time_budgets_after_login(monkeypatch, expires_on, login_delay, remaining):
    monkeypatch.setattr(process, "MAX_MOVEMENT_PAGES", 4)
    now = 0.0
    monkeypatch.setattr(process, "monotonic", lambda: now)
    request = common.request
    asked = movement_history(monkeypatch, numbered_pages(5))
    page_response = common.request
    logins = []

    def login(_portal):
        nonlocal now

        def ajax(_method, url, **kwargs):
            if not renewed and len(asked) + 1 == expires_on:
                asked.append(expires_on)
                return reply("", url=url, status=401)
            return page_response(**kwargs)

        renewed = bool(logins)
        if renewed:
            now += login_delay
        logins.append(renewed)
        return SimpleNamespace(request=ajax)

    monkeypatch.setattr(common, "request", request)
    monkeypatch.setattr(server, "sessions", SessionPool(login, lambda _portal, s: s, lambda _s: None))
    result = get_process(code="X1")
    assert logins == [False, True]
    assert asked == list(range(1, expires_on + 1)) + list(range(1, remaining + 1))
    assert [row["text"] for row in result["movements"]] == [f"Movimento {i}" for i in range(5 * remaining)]
    assert result["total"] is None and result["next"] is None and result["movementsTruncated"]
    assert "restante no portal" in result["movementsAviso"]


@pytest.mark.parametrize("expires_on", [4, 8])
def test_a_continuation_stops_on_time_and_returns_only_verified_rows(monkeypatch, expires_on):
    now = 0.0
    monkeypatch.setattr(process, "monotonic", lambda: now)
    asked = movement_history(monkeypatch, numbered_pages(12), text=lambda i: f"Movimento {i} " + "x" * 1_980)
    first = get_process(code="X1")
    offset = first["next"]["offset"]
    assert 20 < offset < 40
    asked.clear()
    request = common.request

    def slow_request(*args, **kwargs):
        nonlocal now
        assert kwargs["timeout"] == min(common.TIMEOUT, 90 - now)
        response = request(*args, **kwargs)
        now += 90 / expires_on
        return response

    monkeypatch.setattr(common, "request", slow_request)
    result = get_process(code="X1", **first["next"])
    assert asked == list(range(1, expires_on + 1))
    given = first["movements"] + result["movements"]
    assert [row["text"].split()[1] for row in given] == [str(i) for i in range(max(offset, 5 * expires_on))]
    assert result["total"] is None and result["next"] is None and result["movementsTruncated"]
    assert "restante no portal" in result["movementsAviso"]


def test_a_first_ajax_failure_keeps_the_cover_sample_and_warns(monkeypatch):
    process_route(monkeypatch)
    detail = f'<span id="numeroProcesso">{NUMBER}</span>' + movement("Amostra da capa")
    monkeypatch.setattr(search, "consult", lambda *a, **k: reply(detail))
    monkeypatch.setattr(common, "request", lambda *a, **k: reply("", status=503))
    result = get_process(code="X1")
    assert [row["text"] for row in result["movements"]] == ["Amostra da capa"]
    assert result["total"] is None and result["movementsTruncated"] is True and result["movementsAviso"]
