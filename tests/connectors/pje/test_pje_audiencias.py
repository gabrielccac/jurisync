from unittest.mock import Mock, patch

import pytest

from jurisync.connectors.pje import audiencias
from jurisync.core.errors import NotSupported
from jurisync.core.session_pool import SessionExpired

# The trf5-1g Audiência tab of 27/11/2026, with invented names.
TAB_TRF5 = """<table class="rich-table" id="processoConsultaAudienciaGridList"><thead><tr><th>Unidade</th><th>Sala</th>
<th>Tipo de Audi&ecirc;ncia</th><th>Data</th><th>Status da Audi&ecirc;ncia</th><th>Link da sala virtual</th></tr></thead>
<tbody><tr class="rich-table-row"><td><span><div class="col-sm-12">26ª Vara Federal CE</div></span></td>
<td><span><div class="col-sm-12">Fórum social - sala 4 - 26ª Vara</div></span></td>
<td><span><div class="col-sm-12">Instrução</div></span></td><td><span>22/01/26 15:00<br/> <b></b></span></td>
<td><span><div><a data-target="#modal1" data-toggle="modal" href="#" title="Audiência realizada">realizada <i></i></a>
<div class="modal fade" id="modal1"><div class="modal-body"><p><b>Realizador:</b> JUIZ TESTE</p>
<p><b>Houve acordo:</b> Não</p></div></div></div></span></td>
<td><span><a href="https://meet.example.jus.br/sala-1">Entrar</a></span></td></tr></tbody></table>
<span class="pull-right text-muted">1 resultados encontrados</span>"""
# The tjmg-pje-1g tab: four columns, "Data prevista" first.
TAB_TJMG = """<table class="rich-table" id="processoConsultaAudienciaGridList"><thead><tr><th>Data prevista</th>
<th>Tipo de Audi&ecirc;ncia</th><th>Sala</th><th>Status da Audi&ecirc;ncia</th></tr></thead><tbody>
<tr class="rich-table-row"><td><span><center>15/12/26 14:30<br/> <b></b></center></span></td>
<td><span><div class="col-sm-12">do art. 334 CPC (12624)</div></span></td><td><span><div>CEJUSC VIRTUAL</div></span></td>
<td><span>designada</span></td></tr></tbody></table><span class="pull-right text-muted">1 resultados encontrados</span>"""


def test_process_tab_reads_each_hearing_without_who_held_it():
    items, complete = audiencias.parse_tab(TAB_TRF5)
    assert complete is True
    assert items == [
        {
            "data": "2026-01-22",
            "hora": "15:00",
            "start": "2026-01-22T15:00:00",
            "tipo": "Instrução",
            "orgaoJulgador": "26ª Vara Federal CE",
            "sala": "Fórum social - sala 4 - 26ª Vara",
            "situacao": "realizada",
            "acordo": False,
            "linkSalaVirtual": "https://meet.example.jus.br/sala-1",
        }
    ]
    assert "JUIZ" not in str(items)


def test_tjmg_tab_has_data_prevista_and_fewer_columns():
    items, complete = audiencias.parse_tab(TAB_TJMG)
    assert complete and items[0]["data"] == "2026-12-15" and items[0]["hora"] == "14:30"
    assert (items[0]["tipo"], items[0]["sala"], items[0]["situacao"]) == (
        "do art. 334 CPC (12624)",
        "CEJUSC VIRTUAL",
        "designada",
    )
    assert items[0]["orgaoJulgador"] is None and items[0]["linkSalaVirtual"] is None


def test_tab_missing_or_short_is_incomplete():
    assert audiencias.parse_tab("<html>Erro</html>") == ([], False)
    assert audiencias.parse_tab("<span>0 resultados encontrados</span>") == ([], True)
    assert audiencias.parse_tab(TAB_TJMG.replace("1 resultados", "2 resultados"))[1] is False


def test_fetch_tab_posts_the_tab_control_over_the_navbar_form():
    detail = '<form id="navbar"><input type="hidden" name="javax.faces.ViewState" value="j_id4"/></form>'
    assert not audiencias.has_tab(detail) and audiencias.has_tab(detail + audiencias.TAB_CONTROL)
    answer = Mock(status_code=200, content=TAB_TJMG.encode(), headers={})
    with patch.object(audiencias.jsf, "post", return_value=answer) as post:
        items, complete = audiencias.fetch_tab(Mock(), detail, "https://pje.tjmg.jus.br/pje/x")
    body = post.call_args.args[2]
    assert body[audiencias.TAB_CONTROL] == audiencias.TAB_CONTROL and body["javax.faces.ViewState"] == "j_id4"
    assert len(items) == 1 and complete


# The pauta page as trf5-1g renders it (27/11/2026), cut to the search form, one row and the pager.
SEARCH_FORM = """<form id="processoAudienciaSearchForm" action="/pje/ProcessoAudiencia/PautaAudiencia/listView.seam">
<input type="checkbox" name="processoAudienciaSearchForm:listaSituacoes" value="M"/>
<input type="text" name="processoAudienciaSearchForm:dtInicioDecoration:dtInicioFromFormInputDate" value="27/11/2026"/>
<input type="hidden" name="processoAudienciaSearchForm:dtInicioDecoration:dtInicioFromFormInputCurrentDate" value="11/2026"/>
<input type="text" name="processoAudienciaSearchForm:dtInicioDecoration:dtInicioToFormInputDate" value="27/11/2026"/>
<input type="button" id="processoAudienciaSearchForm:searchButton" name="processoAudienciaSearchForm:searchButton" value="Pesquisar"
onclick="showLoading(); ;A4J.AJAX.Submit('processoAudienciaSearchForm',event,{'similarityGroupingId':'processoAudienciaSearchForm:searchButton','eventsQueue':'','containerId':'processoAudienciaSearchForm:j_id166','parameters':{'processoAudienciaSearchForm:searchButton':'processoAudienciaSearchForm:searchButton','processoAudienciaSearchForm:j_id349':'1'} } );return false;"/>
<input type="hidden" name="processoAudienciaSearchForm" value="processoAudienciaSearchForm"/>
<input type="hidden" name="javax.faces.ViewState" value="j_id2"/></form>"""
PAUTA_ROW = """<tr class="rich-table-row"><td class="table-toolbar"><a href="/pje/Processo/ConsultaProcesso/Detalhe/listProcessoCompleto.seam?id={pid}&amp;ca=SECRET" title="Detalhe do processo"></a></td>
<td><div><span>{when}</span></div></td><td><div><span>{number}</span></div></td><td><div><span>7ª Vara Federal AL</span></div></td>
<td><div><span>AUTORA TESTE<br/> X<br/> INSTITUTO NACIONAL DO SEGURO SOCIAL - INSS</span></div></td>
<td><div><span>PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL (436)</span></div></td><td><div><span>Instrução</span></div></td>
<td><div><span>Subseção 7ª Vara Federal - TITULAR (Manhã)</span></div></td><td><div><span>Designada</span></div></td></tr>"""
PAUTA_TABLE = """<table class="rich-table" id="idProcessoAudiencia"><thead><tr><th><a href="/pje/ProcessoAudiencia/PautaAudiencia/report.seam" title="Gerar PDF"></a></th>
<th>Data/Hora</th><th>Processo</th><th>Órgão Julgador</th><th>Partes</th><th>Classe Judicial</th><th>Tipo</th><th>Sala</th><th>Situação</th></tr></thead>
<tbody>{rows}</tbody></table><span class="pull-right text-muted">{total} resultados encontrados</span>"""
PAGER = """<div id="j_id513"><form id="j_id514" name="j_id514" method="post" action="javascript:A4J.AJAX.SubmitForm('j_id514')">
<input class="rich-inslider-field-right rich-inslider-field" id="j_id514:j_id515Input" name="j_id514:j_id515" size="3" type="text" value="1" />
<script type="text/javascript">//<![CDATA[
new Richfaces.Slider("j_id514:j_id515",{'minValue':'1','maxValue':'2','sliderValue':'1','width':'250px','onchange':'A4J.AJAX.Submit(\\'j_id514\\',event,{\\'similarityGroupingId\\':\\'j_id514:j_id516\\',\\'actionUrl\\':\\'/pje/ProcessoAudiencia/PautaAudiencia/listView.seam\\',\\'eventsQueue\\':\\'\\',\\'containerId\\':\\'j_id351\\',\\'parameters\\':{\\'j_id514:j_id516\\':\\'j_id514:j_id516\\'} ,\\'status\\':\\'_viewRoot:status\\'} )','showArrows':true} )
//]]>
</script><input type="hidden" name="j_id514" value="j_id514" /><input type="hidden" name="autoScroll" value="" />
<input type="hidden" name="javax.faces.ViewState" id="javax.faces.ViewState" value="j_id3" /></form></div>"""
NUMBER_A = "0000001-00.2026.4.05.8002"
NUMBER_B = "0000002-00.2026.4.05.8002"


def _pauta(rows, total, pager=PAGER):
    return PAUTA_TABLE.format(rows="".join(rows), total=total) + pager


def test_parse_pauta_keeps_the_process_id_and_drops_the_access_key():
    items, total = audiencias.parse_pauta(
        _pauta([PAUTA_ROW.format(pid="31", when="02/09/2026 10:30", number=NUMBER_A)], 1)
    )
    assert total == 1
    assert items == [
        {
            "data": "2026-09-02",
            "hora": "10:30",
            "start": "2026-09-02T10:30:00",
            "processNumber": NUMBER_A,
            "processId": "31",
            "classe": "PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL (436)",
            "partes": "AUTORA TESTE X INSTITUTO NACIONAL DO SEGURO SOCIAL - INSS",
            "orgaoJulgador": "7ª Vara Federal AL",
            "tipo": "Instrução",
            "sala": "Subseção 7ª Vara Federal - TITULAR (Manhã)",
            "situacao": "designada",
        }
    ]
    assert "SECRET" not in str(items)


def test_search_request_fills_the_start_date_interval_with_the_button_parameters():
    body = audiencias.search_request(SEARCH_FORM, "2026-11-27", "2027-02-25")
    assert body["AJAXREQUEST"] == "processoAudienciaSearchForm:j_id166"
    assert body["processoAudienciaSearchForm:dtInicioDecoration:dtInicioFromFormInputDate"] == "27/11/2026"
    assert body["processoAudienciaSearchForm:dtInicioDecoration:dtInicioToFormInputDate"] == "25/02/2027"
    assert body[audiencias.PAUTA_BUTTON] == audiencias.PAUTA_BUTTON and body["javax.faces.ViewState"] == "j_id2"
    assert "processoAudienciaSearchForm:listaSituacoes" not in body  # unchecked: every situation


def test_requests_that_name_a_download_are_refused():
    download = SEARCH_FORM.replace("'processoAudienciaSearchForm:j_id349':'1'", "'baixarDocumentos':'1'")
    with pytest.raises(RuntimeError, match="refused"):
        audiencias.search_request(download, "2026-11-27", "2027-02-25")
    with pytest.raises(ValueError):
        audiencias.search_request(SEARCH_FORM, "27/11/2026", "2027-02-25")


def test_page_request_turns_the_slider():
    html = _pauta([], 16)
    assert audiencias.page_count(html) == 2
    body = audiencias.page_request(html, 2)
    assert body["AJAXREQUEST"] == "j_id351" and body["j_id514:j_id515"] == "2"
    assert body["j_id514:j_id516"] == "j_id514:j_id516" and body["javax.faces.ViewState"] == "j_id3"
    assert audiencias.page_request(html, 3) is None and audiencias.page_request(_pauta([], 1, pager=""), 2) is None


def test_read_pauta_gets_searches_and_reads_every_page():
    first = _pauta([PAUTA_ROW.format(pid="32", when="03/12/2026 09:00", number=NUMBER_B)], 2)
    second = _pauta([PAUTA_ROW.format(pid="31", when="01/12/2026 10:30", number=NUMBER_A)], 2)
    answers = [Mock(status_code=200, content=html.encode(), headers={}) for html in (first, second)]
    with (
        patch.object(
            audiencias.jsf, "get", return_value=Mock(status_code=200, content=SEARCH_FORM.encode(), headers={})
        ),
        patch.object(audiencias.jsf, "post", side_effect=answers) as post,
    ):
        result = audiencias.read_pauta(Mock(), "trf5-1g", "2026-11-27", "2027-02-25")
    assert post.call_count == 2
    assert (result["total"], result["returned"], result["pages"], result["complete"]) == (2, 2, 2, True)
    assert [item["processNumber"] for item in result["items"]] == [NUMBER_A, NUMBER_B]  # by date


def test_a_pauta_the_account_cannot_open_is_not_available_without_a_new_login():
    redirect = SessionExpired("PJe pauta de audiência redirected to the login page; the session expired")
    with (
        patch.object(audiencias.jsf, "get", side_effect=redirect),
        patch.object(audiencias.jsf, "post") as post,
        patch.object(audiencias, "is_authenticated", return_value=True),
        pytest.raises(NotSupported) as raised,
    ):
        audiencias.read_pauta(Mock(), "trf3-2g", "2026-11-27", "2027-02-25")
    assert raised.value.code == "not_available"
    assert post.call_count == 0
    with (
        patch.object(audiencias.jsf, "get", side_effect=redirect),
        patch.object(audiencias, "is_authenticated", return_value=False),
        pytest.raises(SessionExpired),
    ):
        audiencias.read_pauta(Mock(), "trf5-2g", "2026-11-27", "2027-02-25")


def _error_redirect(location, page="<html><p>Sem permissão para acessar a página.</p></html>"):
    """A session whose pauta GET answers 302 to ``location`` and whose next GET answers ``page``."""
    session = Mock()
    session.get.side_effect = [
        Mock(status_code=302, content=b"", headers={"Location": location}, url=None),
        Mock(status_code=200, content=page.encode(), headers={}, url=None),
    ]
    return session


def test_a_pauta_sent_to_the_error_page_with_a_valid_session_is_not_available():
    config = audiencias.portals.pje("trf5-2g")
    own = f"https://{config.host}{config.root}error.seam?cid=7"
    with (
        patch.object(audiencias.jsf, "post") as post,
        patch.object(audiencias, "is_authenticated", return_value=True),
        pytest.raises(NotSupported) as raised,
    ):
        audiencias.read_pauta(_error_redirect(own), "trf5-2g", "2026-11-27", "2027-02-25")
    assert raised.value.code == "not_available"
    assert post.call_count == 0
    with (
        patch.object(audiencias, "is_authenticated", return_value=False),
        pytest.raises(audiencias.jsf.Redirected),
    ):
        audiencias.read_pauta(_error_redirect(own), "trf5-2g", "2026-11-27", "2027-02-25")


def test_an_error_page_elsewhere_or_without_the_sentence_stays_a_transient_error():
    config = audiencias.portals.pje("trf5-2g")
    for location, page in (
        (f"https://outro.example.jus.br{config.root}error.seam", "<html>Sem permissão para acessar a página.</html>"),
        (f"https://{config.host}/outra/error.seam", "<html>Sem permissão para acessar a página.</html>"),
        (f"https://{config.host}{config.root}error.seam", "<html>Erro inesperado</html>"),
    ):
        session = _error_redirect(location, page)
        with (
            patch.object(audiencias, "is_authenticated", return_value=True) as alive,
            pytest.raises(audiencias.jsf.Redirected),
        ):
            audiencias.read_pauta(session, "trf5-2g", "2026-11-27", "2027-02-25")
        assert alive.call_count == 0
        assert session.get.call_count == (2 if config.host in location and config.root in location else 1)


def test_a_pauta_server_error_stays_a_transient_error_even_with_a_valid_session():
    for status, headers in ((503, {}), (302, {"Location": "https://pje.example.jus.br/pje/manutencao.seam"})):
        session = Mock()
        session.get.return_value = Mock(status_code=status, content=b"<html>erro</html>", headers=headers, url=None)
        with (
            patch.object(audiencias, "is_authenticated", return_value=True) as alive,
            pytest.raises(RuntimeError) as raised,
        ):
            audiencias.read_pauta(session, "trf3-2g", "2026-11-27", "2027-02-25")
        assert not isinstance(raised.value, NotSupported)
        assert alive.call_count == 0


def test_read_pauta_refuses_a_reversed_interval_and_panels_without_it():
    with pytest.raises(ValueError):
        audiencias.read_pauta(Mock(), "trf5-1g", "2027-01-01", "2026-01-01")
    with pytest.raises(ValueError, match="no Pauta"):
        audiencias.read_pauta(Mock(), "trf5-legacy", "2026-01-01", "2026-02-01")


# PJe-JT "Minha Pauta" (TRT3 1G, 30/11/2026, anonymized): the status is a code beside its description.
KZ_PAUTA_ROW = {
    "id": 1,
    "dataInicio": "2026-12-03T09:40:00",
    "dataFim": "2026-12-03T09:50:00",
    "salaAudiencia": {"nome": "Sala Virtual 1"},
    "status": "M",
    "statusDescricao": "Designada",
    "processo": {
        "id": 1000001,
        "numero": "0000001-00.2026.5.07.0001",
        "classeJudicial": {"descricao": "Ação Trabalhista - Rito Ordinário", "sigla": "ATOrd"},
        "orgaoJulgador": {"descricao": "Vara do Trabalho de Teste"},
    },
    "tipo": {"descricao": "Inicial por videoconferência", "isVirtual": True},
    "poloAtivo": {"nome": "AUTOR TESTE", "representaVarios": True},
    "poloPassivo": {"nome": "REU TESTE", "representaVarios": False},
    "urlAudienciaVirtual": "https://meet.example.jus.br/sala-2",
    "idProcesso": 1000001,
    "nrProcesso": "0000001-00.2026.5.07.0001",
}


class KzSession:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, params=None, **kwargs):
        path = url.split("pje.trt7.jus.br", 1)[1]
        self.calls.append((path, dict(params or {})))
        if path.endswith("/token/refresh"):
            from tests.connectors.pje.test_pje_kz import Response, token

            return Response(201, {"access_token": token()})
        from tests.connectors.pje.test_pje_kz import Response

        return Response(body=self.pages[params["numeroPagina"] - 1])


def test_the_pjejt_pauta_reads_minha_pauta_in_the_pauta_shape():
    first = {"pagina": 1, "qtdPaginas": 2, "totalRegistros": 2, "resultado": [KZ_PAUTA_ROW]}
    cancelled = {**KZ_PAUTA_ROW, "dataInicio": "2026-12-01T08:00:00", "status": "C", "statusDescricao": "Cancelada",
                 "urlAudienciaVirtual": None}  # fmt: skip
    second = {"pagina": 2, "qtdPaginas": 2, "totalRegistros": 2, "resultado": [cancelled]}
    session = KzSession([first, second])
    result = audiencias.read_pauta(session, "trt7-1g", "2026-11-30", "2027-02-28")
    assert (result["total"], result["returned"], result["complete"]) == (2, 2, True)
    assert [item["situacao"] for item in result["items"]] == ["cancelada", "designada"]
    item = result["items"][1]
    assert item == {
        "data": "2026-12-03",
        "hora": "09:40",
        "start": "2026-12-03T09:40:00",
        "end": "2026-12-03T09:50:00",
        "processNumber": "0000001-00.2026.5.07.0001",
        "processId": "1000001",
        "classe": "Ação Trabalhista - Rito Ordinário",
        "partes": "AUTOR TESTE e outros X REU TESTE",
        "orgaoJulgador": "Vara do Trabalho de Teste",
        "tipo": "Inicial por videoconferência",
        "virtual": True,
        "sala": "Sala Virtual 1",
        "situacao": "designada",
        "linkSalaVirtual": "https://meet.example.jus.br/sala-2",
    }
    pauta = [params for path, params in session.calls if path.endswith("/pauta-usuarios-externos")]
    assert [p["numeroPagina"] for p in pauta] == [1, 2] and pauta[0]["dataInicio"] == "2026-11-30"
    assert all(path.endswith(("/pauta-usuarios-externos", "/token/refresh")) for path, _ in session.calls)


def test_the_pjejt_pauta_stops_at_max_pages_and_says_it_is_incomplete():
    page = {"pagina": 1, "qtdPaginas": 3, "totalRegistros": 45, "resultado": [KZ_PAUTA_ROW] * 20}
    result = audiencias.read_pauta(KzSession([page, page, page]), "trt7-1g", "2026-11-30", "2027-02-28", max_pages=1)
    assert (result["returned"], result["total"], result["complete"], result["pages"]) == (20, 45, False, 3)
    # One page that counts a row it does not carry (TRT15, qtdPaginas 0) stops instead of asking forever.
    empty = {"pagina": 2, "qtdPaginas": 0, "totalRegistros": 1, "resultado": []}
    assert audiencias.read_pauta(KzSession([empty]), "trt7-1g", "2026-11-30", "2027-02-28")["complete"] is False


def test_a_pjejt_process_lists_its_hearings_with_its_room():
    from jurisync.connectors.pje import kz_search
    from tests.connectors.pje.test_pje_kz import Response

    row = {"id": 5, "dataInicio": "2026-09-28T10:30:00", "dataFim": "2026-09-28T11:30:00", "salaFisica": {"nome": "Sala 2"},
           "status": "Realizada", "tipo": {"descricao": "Instrução", "isVirtual": False},
           "processo": {"orgaoJulgador": {"descricao": "Vara do Trabalho de Teste"}}}  # fmt: skip

    class Api:
        def __init__(self, response):
            self.response = response

        def get(self, path, params=None, *, label):
            return self.response

    (item,) = kz_search.read_process_hearings(Api(Response(body=[row])), "1")
    assert (item["start"], item["sala"], item["situacao"], item["orgaoJulgador"]) == (
        "2026-09-28T10:30:00",
        "Sala 2",
        "realizada",
        "Vara do Trabalho de Teste",
    )
    assert kz_search.read_process_hearings(Api(Response(204, None, text="")), "1") == []


def test_a_pauta_without_a_count_reads_to_its_last_page():
    page = {"pagina": 1, "qtdPaginas": 3, "resultado": [KZ_PAUTA_ROW]}
    result = audiencias.read_pauta(KzSession([page, page, page]), "trt7-1g", "2026-11-30", "2027-02-28")
    assert (result["returned"], result["total"], result["complete"]) == (3, None, False)


def test_a_pjejt_pauta_row_by_videoconference_is_virtual_even_when_the_type_says_it_is_not():
    """The pauta sends ``tipo.isVirtual`` false for every type (TRT15 fixture, TRT1 1G live on 02/12/2026), while the
    process' list says true for the same hearing: the type's name and the room link decide too."""
    from jurisync.connectors.pje import kz_search

    remote = {**KZ_PAUTA_ROW, "tipo": {"descricao": "Una por videoconferência", "isVirtual": False}}
    assert kz_search.parse_hearing({**remote, "urlAudienciaVirtual": None})["virtual"] is True
    linked = {**KZ_PAUTA_ROW, "tipo": {"descricao": "Una", "isVirtual": False}}
    assert kz_search.parse_hearing(linked)["virtual"] is True
    in_person = {**linked, "urlAudienciaVirtual": None}
    assert kz_search.parse_hearing(in_person)["virtual"] is False
    assert kz_search.parse_hearing({**in_person, "tipo": {"descricao": "Instrução"}})["virtual"] is None


def test_a_pjejt_pauta_that_is_not_a_paged_list_is_an_error():
    with pytest.raises(RuntimeError, match="paged list"):
        audiencias.read_pauta(KzSession([[KZ_PAUTA_ROW]]), "trt7-1g", "2026-11-30", "2027-02-28")


@pytest.mark.parametrize("portal", ["trt5-1g", "trt5-2g", "trt1-1g", "trt1-2g", "trt20-1g", "trt20-2g"])
def test_the_pjejt_pauta_of_trt5_trt1_and_trt20_reads_the_same_api_on_both_degrees(portal):
    """TRT5, TRT1 and TRT20 answer the same routes as the TRTs read live (02/12/2026: ARQ-516 without a session on
    ``/pauta-usuarios-externos``, ARQ-013 on an unknown route); both degrees share the host and the API path."""
    host = f"pje.{portal.split('-')[0]}.jus.br"

    class Session(KzSession):
        def get(self, url, params=None, **kwargs):
            assert url.startswith(f"https://{host}/")
            return super().get(url.replace(host, "pje.trt7.jus.br"), params, **kwargs)

    page = {"pagina": 1, "qtdPaginas": 1, "totalRegistros": 1, "resultado": [KZ_PAUTA_ROW]}
    session = Session([page])
    result = audiencias.read_pauta(session, portal, "2026-12-01", "2027-02-28")
    assert (result["portal"], result["returned"], result["complete"]) == (portal, 1, True)
    assert [path for path, _ in session.calls] == ["/pje-comum-api/api/pauta-usuarios-externos"]


@pytest.mark.parametrize(
    "name",
    ["Una não telepresencial", "Instrução - nao virtual", "Inicial NÃO por videoconferência", "Una não é virtual"],
)
def test_a_pjejt_hearing_type_that_denies_being_remote_is_not_virtual(name):
    from jurisync.connectors.pje import kz_search

    row = {**KZ_PAUTA_ROW, "tipo": {"descricao": name, "isVirtual": False}, "urlAudienciaVirtual": None}
    assert kz_search.parse_hearing(row)["virtual"] is False


def test_a_blank_room_link_is_no_link_and_does_not_make_the_hearing_virtual():
    from jurisync.connectors.pje import kz_search

    row = {**KZ_PAUTA_ROW, "tipo": {"descricao": "Una", "isVirtual": False}, "urlAudienciaVirtual": "   "}
    item = kz_search.parse_hearing(row)
    assert (item["virtual"], item["linkSalaVirtual"]) == (False, None)


class KzResponses(KzSession):
    """A KZ session answering each pauta page with the given Response (the token as ``KzSession``)."""

    def get(self, url, params=None, **kwargs):
        if url.endswith("/token/refresh"):
            return super().get(url, params, **kwargs)
        self.calls.append((url.split("pje.trt7.jus.br", 1)[1], dict(params or {})))
        return self.pages[params["numeroPagina"] - 1]


@pytest.mark.parametrize(
    "body",
    [
        {"codigoErro": "EXEMPLO"},
        {"resultado": {"item": {}}},
        {"totalRegistros": 0, "resultado": {}},
        {"totalRegistros": 0, "resultado": ""},
        {"totalRegistros": 0, "resultado": False},
        {"resultado": ["linha"]},
        {"totalRegistros": 3, "resultado": None},
    ],
)
def test_a_pjejt_pauta_page_without_a_list_of_hearings_is_an_error_not_an_empty_pauta(body):
    from tests.connectors.pje.test_pje_kz import Response

    with pytest.raises(RuntimeError, match="PJe pauta de audiência"):
        audiencias.read_pauta(KzResponses([Response(body=body)]), "trt7-1g", "2026-11-30", "2027-02-28")


def test_a_pjejt_pauta_counting_no_row_may_leave_resultado_out():
    from tests.connectors.pje.test_pje_kz import Response

    session = KzResponses([Response(body={"totalRegistros": 0, "qtdPaginas": 0, "resultado": None})])
    result = audiencias.read_pauta(session, "trt7-1g", "2026-11-30", "2027-02-28")
    assert (result["total"], result["returned"], result["complete"]) == (0, 0, True)


def test_a_pjejt_pauta_answering_204_is_empty_on_the_first_page_and_ends_on_a_later_one():
    from tests.connectors.pje.test_pje_kz import Response

    empty = Response(204, None, text="")
    result = audiencias.read_pauta(KzResponses([empty]), "trt7-1g", "2026-11-30", "2027-02-28")
    assert (result["success"], result["total"], result["items"], result["complete"]) == (True, 0, [], True)

    first = Response(body={"pagina": 1, "qtdPaginas": 3, "totalRegistros": 3, "resultado": [KZ_PAUTA_ROW]})
    session = KzResponses([first, empty, first])
    result = audiencias.read_pauta(session, "trt7-1g", "2026-11-30", "2027-02-28")
    assert (result["returned"], result["total"], result["complete"]) == (1, 3, False)
    assert [params["numeroPagina"] for _, params in session.calls] == [1, 2]
