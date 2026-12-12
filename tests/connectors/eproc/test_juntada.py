from pathlib import Path
from types import SimpleNamespace

import pytest

from jurisync import portals
from jurisync.connectors.eproc.filing import juntada as j
from jurisync.core.filing.models import FilingNeedsHuman

PORTAL = "tjsc-1g"
CNJ = "0000001-00.2026.8.24.0001"
BASE = portals.eproc(PORTAL).base_url
FORM = (Path(__file__).parent / "fixtures/intermediaria/tjsc-1g.html").read_text(encoding="utf-8")
TARGET = f"{BASE}controlador.php?acao=processo_movimento_consultar&acao_origem=movimentar_peticionar&txtNumProcesso={CNJ}&hash=abc"
SCRIPT = f"""<script>
var eventUrl='controlador_ajax.php?acao_ajax=tipo_peticao_judicial_auto_completar_movimentacao&numProcesso={CNJ}&hash=abc';
var typeUrl='controlador_ajax.php?acao_ajax=buscar_tipos_docs_possiveis&hash=abc';
var writeUrl='controlador_ajax.php?acao_ajax=preparar_movimentacao&hash=abc';
</script>"""


def test_future_movement_checks_case_owner_and_never_submits(monkeypatch):
    number = "00000010020268240001"
    token = "a" * 32
    action = (
        f"processo_movimento_consultar&acao_origem=processo_consultar&acao_retorno=processo_consultar"
        f"&txtNumProcesso={number}&idProcessoPendenteMovimentacao=&hash={token}"
    )
    html = FORM.replace("processo_movimento_consultar", action).replace(
        "</form>",
        f"""
    <input name="acao" type="hidden" value="{j.MOVEMENT}">
    <input name="hdnSinJaSolicitadoUsuarioPrepararMovimentacao" value="N">
    <input name="hdnIdUsuarioPrepararMovimentacao" value="">
    <script>exibirSubFrm('controlador.php?acao={j.OWNER}&txtNumProcesso={number}&idUsuarioPrepararMovimentacao=&hash={token}');
    document.getElementById('acao').value = '{j.PREPARE}';
    document.getElementById('frmProcessoLista').submit();</script></form>""",
    )
    option = '<option value="12" selected>Fictício</option>'
    calls = []

    def read(session, method, url, *, portal, actions):
        assert method == "GET" and actions == {j.OWNER}
        calls.append(url)
        return f'<select id="selIdUsuarioPrepararMovimentacao">{option}</select>', None

    monkeypatch.setattr(j.client, "fetch", read)
    assert j.preparation_target(None, PORTAL, TARGET, html, CNJ)[1] == "12"
    for bad in (
        html.replace(j.PREPARE, "peticionar"),
        html.replace(number, "00000020020268240001"),
        html.replace("idProcessoPendenteMovimentacao=", "idProcessoPendenteMovimentacao=5"),
        html.replace("</form>", '<input type="checkbox" checked></form>'),
    ):
        with pytest.raises(FilingNeedsHuman):
            j.preparation_target(None, PORTAL, TARGET, bad, CNJ)
    assert len(calls) == 1
    option *= 2
    with pytest.raises(FilingNeedsHuman):
        j.preparation_target(None, PORTAL, TARGET, html, CNJ)


def test_exact_movement_link():
    link = f'<a href="{TARGET}">Movimentar/Peticionar</a>'
    assert j.movement_url(link, BASE, PORTAL, CNJ) == TARGET
    for bad in (
        link.replace(CNJ, "0000002-00.2026.8.24.0001"),
        link.replace("hash=", "acao=peticionar&hash="),
        link.replace("movimentar_peticionar", "processo_selecionar"),
    ):
        with pytest.raises(FilingNeedsHuman):
            j.movement_url(bad, BASE, PORTAL, CNJ)


def test_only_fresh_form_for_case():
    j.check_form(FORM, CNJ)
    for bad in (
        FORM.replace(CNJ, ""),
        FORM.replace("btnPrepararMovimentacao", "sbmMovimentar"),
        FORM.replace('name="hdnNumDocumentos" value', 'name="hdnNumDocumentos" value="1"'),
        FORM.replace('name="numIdMinuta"', 'name="numIdMinuta" value="42"'),
    ):
        with pytest.raises(FilingNeedsHuman):
            j.check_form(bad, CNJ)


def test_rejects_existing_or_ambiguous_pending_before_detail(monkeypatch):
    monkeypatch.setattr(
        j.report, "list_processes", lambda **kwargs: {"success": True, "items": [{"processNumber": CNJ}]}
    )
    for row in (CNJ, None):
        monkeypatch.setattr(
            j.listas,
            "list_prepared",
            lambda *args, number=row, **kwargs: {"total": 1, "peticoes": [{"processNumber": number}]},
        )
        with pytest.raises(FilingNeedsHuman, match="pendentes"):
            j.open_editor(None, "", "", PORTAL, CNJ)


def test_only_event_specific_catalog(monkeypatch):
    calls = []

    def request(session, method, url, *, actions, portal, ajax, data):
        assert portal == PORTAL and method == "POST" and ajax
        calls.append((actions, data))
        body = '<item id="52" descricao="PETIÇÃO"/>' if not data else '{"15":"PETIÇÃO"}'
        return SimpleNamespace(status_code=200), body

    monkeypatch.setattr(j.client, "request", request)
    catalog = j.petition_catalog(None, PORTAL, TARGET, SCRIPT)
    assert set(catalog.principal_types) == set(catalog.attachment_types) == {"15"}
    assert calls == [
        ({"tipo_peticao_judicial_auto_completar_movimentacao"}, {}),
        ({"buscar_tipos_docs_possiveis"}, {"num_id_evento_cod_tipo_peticao": "52"}),
    ]
    for wrong in (
        SCRIPT.replace(CNJ, "0000002-00.2026.8.24.0001"),
        SCRIPT.replace("hash=abc", "acao_ajax=preparar_movimentacao&hash=abc"),
    ):
        with pytest.raises(FilingNeedsHuman):
            j.petition_catalog(None, PORTAL, TARGET, wrong)
    assert len(calls) == 2
