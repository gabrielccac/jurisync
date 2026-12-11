import json
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
from bs4 import BeautifulSoup

from jurisync import portals
from jurisync.connectors.eproc.filing.catalog import catalog_of as eproc_catalog
from jurisync.connectors.eproc.filing.client import DraftSession, Page
from jurisync.connectors.eproc.filing.profile import profile_for
from jurisync.connectors.pje.filing.catalog import build_catalog
from jurisync.connectors.pje.filing.transport import ReadOnlyViolation
from jurisync.connectors.pje.kz_filing.api import KzFilingApi
from tools.pending_drafts import Categories, Sample, SurveyPje, aggregate, eproc_sample, jsf_parties, kz_sample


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
    sample = Sample(listed_date="2026-12-11")
    jsf_parties(sample, html, categories, "00000000000")
    report = aggregate([lambda: sample], complete=True, special=True)
    assert report["datas_candidatos_pr_190"] == ["2026-12-11"]
    assert report["teste_ou_candidato"] == 1
    assert report["padrões"] == []
    jsf_parties(sample, html, categories, None)
    report = aggregate([lambda: sample], complete=True)
    assert ["ativo.tipo e papel", "pessoa física · AUTOR", 1] in report["padrões"]
    assert "Fulana" not in json.dumps(report)


def test_kz_reads_json_without_exposing_party_or_document_fields():
    draft = "/processos/id/99"
    data = {
        "/processos/naoprotocolados": {"resultado": [{"id": 99}]},
        draft: {"jurisdicao": {"id": 42}, "classeJudicial": {"codigo": 985}, "valorDaCausa": 2500},
        draft + "/prioridades": [{"prioridadeProcessual": {"descricao": "Idoso"}}],
        draft + "/assuntos": [{"assunto": {"codigo": 12416}, "principal": True}],
        draft + "/partes": {
            "ATIVO": [
                {
                    "cpf": "00000000000",
                    "nome": "Fulana Fictícia",
                    "idTipoParte": 65,
                    "idEndereco": 888,
                    "representantes": [{"tipo": "TUTOR"}],
                }
            ]
        },
        draft + "/documentos/minuta/U/metadados": {"id": 22, "idTipoDocumento": 12, "titulo": "Nome Fictício"},
        draft + "/documentos": {"resultado": [{"id": 22, "idTipoDocumento": 12}, {"idTipoDocumento": 115}]},
    }

    def get(url, **kwargs):
        found = data[url.partition("/pje-comum-api/api")[2]]
        assert kwargs["data"] is None
        return SimpleNamespace(status_code=200, text=json.dumps(found), json=lambda: found)

    api = KzFilingApi(SimpleNamespace(get=get, cookies={}), "trt5-1g", read_only=True)
    assert api.pending_page(1, 30) == [{"id": 99}]
    data["/processos/naoprotocolados"] = {"resultado": None, "totalRegistros": 0}
    assert api.pending_page(1, 30) == []
    from jurisync.connectors.pje.kz_filing.catalog import build_catalog as kz_catalog

    sample = kz_sample(api, "99", Categories(kz_catalog("trt5-1g")))
    assert {
        ("ativo.representante", "tutor"),
        ("ativo.endereço", "sim"),
        ("assunto principal", "12416"),
        ("documentos", "2"),
        ("documento principal", "sim"),
    } <= sample.patterns
    output = json.dumps(aggregate([lambda: sample], complete=True))
    assert all(secret not in output for secret in ("Fulana", "Fictício", "00000000000", "888"))
    for method in ("POST", "PUT", "PATCH", "DELETE", "HEAD"):
        with pytest.raises(ValueError, match="apenas GET"):
            api.call(method, draft, label="fictício")


def test_eproc_refuses_even_a_post_to_navigation_and_get_to_delete():
    profile = profile_for("trf4-1g-pr")
    session = DraftSession(profile, None, "", "", read_only=True)
    with pytest.raises(ValueError, match="por GET"):
        session._request("POST", "", profile.entry)
    with pytest.raises(ValueError, match="por GET"):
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
        ("processo.jurisdicao", "Curitiba"),
        ("processo.segredo_justica", "não"),
        ("processo.valor_causa", "R$ 1–10 mil"),
        ("assunto principal", "01110502"),
        ("documento principal", "sim"),
        ("ativo.partes", "desconhecido"),
    } <= sample.patterns
