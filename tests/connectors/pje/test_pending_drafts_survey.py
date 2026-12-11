import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup

from jurisync import portals
from jurisync.connectors.eproc.filing.catalog import catalog_of as eproc_catalog
from jurisync.connectors.eproc.filing.client import DraftSession, Page
from jurisync.connectors.eproc.filing.profile import profile_for
from jurisync.connectors.pje.filing.catalog import build_catalog
from jurisync.connectors.pje.filing.transport import DraftRef, ReadOnlyViolation
from jurisync.connectors.pje.kz_filing.api import KzFilingApi
from jurisync.core.errors import PortalError
from tools.pending_drafts import (
    Categories,
    Sample,
    SurveyPje,
    aggregate,
    eproc_sample,
    jsf_addresses,
    jsf_list,
    jsf_parties,
    jsf_sample,
    jurisdiction_uf,
    kz_list,
    kz_sample,
)


def test_jsf_survey_posts_only_tab_switch_or_safe_slider():
    calls = []

    def post(url, **kwargs):
        calls.append(parse_qs(kwargs["data"]))
        return SimpleNamespace(status_code=200, url=url, headers={}, text="<html></html>", content=b"<html></html>")

    transport = SurveyPje(portals.pje("trf1-1g"), SimpleNamespace(post=post))
    transport.state = "ficticio"
    for action in ("salvar", "incluir", "w_remove", "protocolar", "assinar", "alterarCadastro", "desconhecido"):
        with pytest.raises(ReadOnlyViolation):
            transport.ajax(transport.update_url, {}, "_viewRoot", {action: action, "ajaxSingle": action}, read=True)
    with pytest.raises(ReadOnlyViolation):
        transport.ajax(
            transport.update_url, {"salvar": "salvar"}, "_viewRoot", {"form": "form", "ajaxSingle": "form"}, read=True
        )
    with pytest.raises(ReadOnlyViolation):
        transport.get(transport.register_url)
    slider = """<table id="consultaProcessoNaoProtocoladoGridList"></table>
      <form id="p"><table class="rich-inslider"><tr><td>
        <input class="rich-inslider-field" name="p:slider" value="1">
        <script>new Richfaces.Slider('p:slider',{'maxValue':'2','similarityGroupingId':'p:j_id91'})</script>
      </td></tr></table></form>"""
    with pytest.raises(ReadOnlyViolation):
        transport.next_page(slider.replace("j_id91", "excluir"), 2)
    assert calls == []
    transport.next_page(slider, 2)
    transport.ajax(transport.update_url, {}, "_viewRoot", {"form": "form", "ajaxSingle": "form"}, read=True)
    assert calls[0]["p:slider"] == ["2"]
    assert calls[1]["ajaxSingle"] == ["form"]


def test_jsf_candidate_and_privacy_in_aggregate():
    categories = Categories(build_catalog("trf1-1g"))
    html = """<div id="poloAtivoDatalistDiv"><table id="gridPartesPoloAtivoList"><tr class="rich-table-row">
      <td></td><td>Fulana Fictícia - CPF: 000.000.000-00 (AUTOR)</td></tr></table></div>
      <div id="poloPassivoDatalistDiv">Nenhum registro encontrado</div>
      <div id="outrosParticipantesDatalistDiv">Nenhum registro encontrado</div>"""
    sample = Sample(is_test=True, listed_date="2026-12-11T09:00:00")
    jsf_parties(sample, html, categories, "00000000000")
    report = aggregate([lambda: sample], complete=True, special=True)
    assert report["datas_candidatos_pr_190"] == ["2026-12-11"]
    assert report["datas_teste_pr_190"] == ["2026-12-11"]
    assert report["teste_ou_candidato"] == 1
    assert report["padrões"] == []
    sample = Sample()
    jsf_parties(sample, html, categories, None)
    report = aggregate([lambda: sample], complete=True)
    assert ["ativo.tipo e papel", "pessoa física · AUTOR", 1] in report["padrões"]
    assert "Fulana" not in json.dumps(report)


def test_jsf_survey_reopens_parties_and_keeps_both_roles_for_the_same_cpf(monkeypatch):
    portal = portals.pje("trf1-1g")
    transport = SurveyPje(portal, SimpleNamespace())
    draft = DraftRef("99", "https://pje.example.invalid/draft")
    lawyer = """<tr class="rich-table-row"><td></td>
      <td>Fulana Fictícia - CPF: 000.000.000-00 (ADVOGADA)</td></tr>"""
    petitioner = lawyer.replace("ADVOGADA", "IMPETRANTE")

    def open_tab(ref, tab, *, fresh_view=False):
        assert ref == draft
        if tab != "tabPartes":
            return ""
        rows = petitioner + lawyer if fresh_view else lawyer
        return f"""<div id="poloAtivoDatalistDiv">
          <table id="gridPartesPoloAtivoList">{rows}</table></div>
          <div id="poloPassivoDatalistDiv">Nenhum registro encontrado</div>
          <div id="outrosParticipantesDatalistDiv">Nenhum registro encontrado</div>"""

    monkeypatch.setattr(transport, "open_tab", open_tab)
    sample = jsf_sample(transport, draft, Categories(build_catalog(portal.key)), None)

    assert {
        ("ativo.partes", "1"),
        ("ativo.tipo e papel", "pessoa física · IMPETRANTE"),
        ("ativo.representante", "advogado"),
    } <= sample.patterns


def test_kz_reads_json_without_exposing_party_or_document_fields():
    draft = "/processos/id/99"
    data = {
        "/processos/naoprotocolados": {"resultado": [{"id": 99}]},
        draft: {"jurisdicao": {"id": 42}, "classeJudicial": {"codigo": 985}, "valorDaCausa": 2500},
        draft + "/prioridades": [{"prioridadeProcessual": {"descricao": "Idoso"}}],
        draft + "/assuntos": [{"assunto": {"codigo": 12416}, "principal": True}],
        draft + "/partes": {
            "PASSIVO": [{"id": 44, "enderecoDesconhecido": True}],
            "ATIVO": [
                {
                    "cpf": "00000000000",
                    "nome": "Fulana Fictícia",
                    "idTipoParte": 65,
                    "idEndereco": 888,
                    "representantes": [{"tipo": "TUTOR"}],
                }
            ],
        },
        draft + "/documentos/minuta/U/metadados": {"id": 22, "idTipoDocumento": 12, "titulo": "Nome Fictício"},
        draft + "/documentos": {"resultado": [{"id": 22, "idTipoDocumento": 12}, {"idTipoDocumento": 115}]},
    }

    def get(url, **kwargs):
        found = data[url.partition("/pje-comum-api/api")[2]]
        assert kwargs["data"] is None
        return SimpleNamespace(status_code=200, text=json.dumps(found), json=lambda: found)

    api = KzFilingApi(SimpleNamespace(get=get, cookies={}), "trt5-1g", read_only=True)
    assert api.pending_page(1, 30).rows == [{"id": 99}]
    data["/processos/naoprotocolados"] = {"resultado": None, "totalRegistros": 0}
    assert api.pending_page(1, 30).rows == []
    from jurisync.connectors.pje.kz_filing.catalog import build_catalog as kz_catalog

    sample = kz_sample(api, {"id": 99}, Categories(kz_catalog("trt5-1g")))
    assert {
        ("ativo.representante", "tutor"),
        ("passivo.representante", "nenhum"),
        ("ativo.endereço", "sim"),
        ("assunto principal", "12416"),
        ("documentos", "2"),
        ("documento principal", "sim"),
    } <= sample.patterns
    data[draft + "/documentos/minuta/U/metadados"] = None
    data[draft + "/documentos"] = {"resultado": [{"id": 23, "idTipoDocumento": 115}]}
    listed = {"id": 99, "peticaoInicial": {"id": 22, "idTipoDocumento": 12}}
    saved_pdf = kz_sample(api, listed, Categories(kz_catalog("trt5-1g")), initial_type=12)
    assert {("documentos", "2"), ("documento principal", "sim")} <= saved_pdf.patterns

    output = json.dumps(aggregate([lambda: sample], complete=True))
    assert all(secret not in output for secret in ("Fulana", "Fictício", "00000000000", "888"))
    for method in ("POST", "PUT", "PATCH", "DELETE", "HEAD"):
        with pytest.raises(ValueError, match="apenas GET"):
            api.call(method, draft, label="fictício")


def test_eproc_refuses_even_a_post_to_navigation_and_get_to_delete():
    profile = profile_for("trf4-1g-pr")
    session = DraftSession(profile, None, "", "", read_only=True)
    with pytest.raises(ValueError, match="aceita GET"):
        session._request("POST", "", profile.entry)
    with pytest.raises(ValueError, match="aceita GET"):
        session._request("GET", "", profile.delete)


def test_eproc_sample_reads_saved_controls_and_leaves_form_only_steps_unknown():
    profile = profile_for("trf4-1g-pr")
    html = """<form><select id="selLocalidadeJudicial"><option selected>Curitiba</option></select>
      <select id="selIdSigilo"><option selected>Sem Sigilo (Nível 0)</option></select>
      <input id="txtValorCausa" value="5000,00">
      <input id="hdnListaAssuntos" value="23±Sim±Assunto fictício±PROCEDIMENTO±±01110502±±null">
      <table id="tbDocumentosCadastradas"><tr><td><input id="hdnTipoArquivo_17" value="1"></td></tr></table>
      <button name="sbmProcessoEtapa1">Avançar</button></form>"""
    transport = DraftSession(profile, None, "", "", read_only=True)
    transport.open_pending = lambda pending: Page("", BeautifulSoup(html, "html.parser"))
    sample = eproc_sample(transport, None, Categories(eproc_catalog("trf4-1g-pr")))
    assert {
        ("processo.jurisdicao", "PR"),
        ("processo.segredo_justica", "não"),
        ("processo.valor_causa", "R$ 1–10 mil"),
        ("assunto principal", "01110502"),
        ("documento principal", "sim"),
        ("ativo.partes", "desconhecido"),
    } <= sample.patterns


@pytest.mark.parametrize(
    ("status", "body", "page", "expected"),
    [
        (200, {"pagina": 1, "qtdPaginas": 0, "totalRegistros": 0}, 1, []),
        (200, {"pagina": 2, "qtdPaginas": 1, "totalRegistros": 1}, 2, []),
        (200, [{"id": 99}], 1, [{"id": 99}]),
        (200, {"resultado": [{"id": 99}]}, 1, [{"id": 99}]),
        (204, "", 1, []),
        (200, "", 1, []),
    ],
)
def test_kz_pending_page_accepts_empty_envelopes_and_lists(status, body, page, expected):
    response = SimpleNamespace(status_code=status, text=body if body == "" else json.dumps(body), json=lambda: body)
    api = KzFilingApi(SimpleNamespace(get=lambda *_args, **_kwargs: response), "trt5-1g", read_only=True)
    assert api.pending_page(page, 30).rows == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"resultado": [{"id": 11}, {"id": 99}]}, [{"id": 99}]),
        ([{"id": 99}], [{"id": 99}]),
        ({"pagina": 1, "tamanhoPagina": 10}, []),
        ({"resultado": None}, []),
        (False, []),
    ],
)
def test_kz_filtered_filing_read_preserves_legacy_behavior(body, expected):
    def get(url, **kwargs):
        assert url.endswith("/processos/naoprotocolados")
        assert kwargs["params"] == {"pagina": "1", "tamanhoPagina": "10", "idProcesso": "99"}
        return SimpleNamespace(status_code=200, text=json.dumps(body), json=lambda: body)

    api = KzFilingApi(SimpleNamespace(get=get), "trt5-1g")
    assert api.pending("99") == expected


def test_kz_all_pages_sorts_drafts_with_dates_and_rejects_unrecognized_envelope():
    pages = {
        "1": {"qtdPaginas": 2, "resultado": [{"id": 11, "dataInicio": "2026-12-10T18:00:00"}]},
        "2": {"qtdPaginas": 2, "resultado": [{"id": 99, "dataInicio": "2026-12-11T09:00:00"}]},
    }

    def get(_url, *, params, **_kwargs):
        body = pages[params["pagina"]]
        return SimpleNamespace(status_code=200, text=json.dumps(body), json=lambda: body)

    api = KzFilingApi(SimpleNamespace(get=get), "trt5-1g", read_only=True)
    assert kz_list(api, 1) == ([pages["1"]["resultado"][0]], 0, False)
    assert kz_list(api, None) == ([pages["2"]["resultado"][0], pages["1"]["resultado"][0]], 0, True)
    pages["2"] = {"resultado": "inválido", "qtdPaginas": 2}
    with pytest.raises(PortalError, match="não apresentou a lista"):
        kz_list(api, None)


def test_jsf_all_pages_sorts_drafts_and_keeps_the_default_limit(monkeypatch):
    transport = SurveyPje(portals.pje("trf1-1g"), None)
    path = urlsplit(transport.update_url).path

    def page(number, day):
        return f"""
        <table id="consultaProcessoNaoProtocoladoGridList">
          <tr class="rich-table-row"><td>
            <a href="{path}?idProcesso={number}&amp;ca=ficticio">Abrir</a>
          </td><td><div>Autora Fictícia X Ré Fictícia</div></td><td>{day}</td></tr>
        </table>
        <form id="p"><table class="rich-inslider"><tr><td>
          <input class="rich-inslider-field" name="p:slider" value="{number}">
          <script>new Richfaces.Slider('p:slider',{{'maxValue':'2','similarityGroupingId':'p:j_id91'}})</script>
        </td></tr></table></form>"""

    monkeypatch.setattr(transport, "get", lambda _: page(1, "10/12/2026 12:00"))
    monkeypatch.setattr(transport, "next_page", lambda _html, number: page(number, "11/12/2026 09:00"))
    limited, _, complete = jsf_list(transport, 1)
    assert [row.id for row, _ in limited] == ["1"] and not complete
    all_rows, _, complete = jsf_list(transport, None)
    assert [row.id for row, _ in all_rows] == ["2", "1"] and complete


def test_jurisdiction_uses_only_uf():
    assert jurisdiction_uf("Subseção Fictícia-BA") == "BA"
    assert jurisdiction_uf("PE / Cidade Fictícia") == "PE"
    assert jurisdiction_uf("Comarca Fictícia") == "desconhecido"


def test_jsf_address_reads_the_party_modal_and_ignores_the_representative():
    html = """
    <div id="poloAtivoDatalistDiv"><table id="gridPartesPoloAtivoList">
      <tr class="rich-table-row"><td>
        <a id="f:0:gridPartesPoloAtivoEdit" onclick="abrir()">Abrir</a>
      </td><td>Autora Fictícia - CPF: 000.000.000-00 (AUTOR)</td></tr>
      <tr class="rich-table-row"><td>
        <a id="f:1:gridPartesPoloAtivoEdit" onclick="abrir()">Abrir</a>
      </td><td>Advogada Fictícia - CPF: 111.111.111-11 (ADVOGADO)</td></tr>
    </table></div>"""
    calls = []

    def component(control, *, expected):
        calls.append((control["id"], expected))
        if expected == "gridPartesPoloAtivoEdit":
            return '<table id="m:enderecoUsuario_shifted" onclick="abrir()"></table>'
        return """
        <table id="m:cadastroPartePessoaEnderecoenderecoGridTabList">
          <tr class="rich-table-row"><td><img src="/radio-button_16x16.png"></td></tr>
        </table>"""

    transport = SimpleNamespace(read_component=component)
    sample = Sample()
    sample.add("ativo.partes", 1)
    jsf_addresses(transport, None, html, sample)
    assert calls == [
        ("f:0:gridPartesPoloAtivoEdit", "gridPartesPoloAtivoEdit"),
        ("m:enderecoUsuario_shifted", "enderecoUsuario_shifted"),
    ]
    assert ("ativo.endereço", "sim") in sample.patterns
