from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs

import pytest
from bs4 import BeautifulSoup

from jurisync import portals
from jurisync.connectors.pje.filing.incidental import SEARCH, IncidentalStep, editor_origin
from jurisync.connectors.pje.filing.parsing import PartyRow, document_listing, party_of, priority_labels
from jurisync.connectors.pje.filing.plan import Classification
from jurisync.connectors.pje.filing.profiles import profile_for
from jurisync.connectors.pje.filing.transport import Inconclusive, PjeTransport
from tests.connectors.pje.filing_support import make_server

ORIGIN = "0000101-00.2026.4.01.0001"
TRF1 = portals.pje("trf1-1g")
PROFILE = profile_for(TRF1.key)
CLASS = "CUMPRIMENTO DE SENTENÇA CONTRA A FAZENDA PÚBLICA (12078)"


def ajax(form, action, *, region="_viewRoot", field=None):
    single = f",'ajaxSingle':'{field}'" if field else ""
    return (
        f"A4J.AJAX.Submit('{form}',event,{{'containerId':'{region}',"
        f"'similarityGroupingId':'{action}','parameters':{{'{action}':'{action}'{single}}}}});"
    )


def select(name, value, label, *, event=""):
    return f'<select id="{name}" name="{name}" onchange="{event}"><option value="{value}" selected>{label}</option></select>'


@pytest.mark.parametrize("new_ids", [("9001", "9002"), ("9001",), ("9001", "9002", "9003"), ("9001", "9002", "9002")])
def test_incluir_incidental_without_id_binds_only_one_new_class_row(monkeypatch, new_ids):
    session = make_server(TRF1).session()
    t = PjeTransport(TRF1, session, fresh=True)
    step = IncidentalStep(t, PROFILE, CLASS)
    search_name, confirm_name = f"{SEARCH}:pesquisaProcessoLink", "j_id8:btnConfirmarProcessoParadigma"
    query = f"{SEARCH}:j_id2:{SEARCH}inputProcessoParadigma"
    comp, cls = "form0:form0ComboCompetenciaIncidental", "form0:form0ComboClasseJudicial"
    initial = (
        f'<form id="{SEARCH}"><input id="{query}" name="{query}">'
        f'<a id="{search_name}" onclick="{ajax(SEARCH, search_name)}"></a></form>'
        '<form id="j_id30"></form><form id="j_id40"></form><script>'
        f"{SEARCH}invokeCallbackPesquisaProcessoParadigma=function(){{{ajax('j_id30', 'j_id30:j_id31')}}};"
        f"atualizaInformacoesIncidental=function(){{{ajax('j_id40', 'j_id40:j_id41')}}};</script>"
    )
    form = f'<form id="form0">{select(comp, 5, "Cível Geral", event=ajax("form0", "form0:j_id42", field=comp))}'
    classes = select(cls, 9, CLASS, event=ajax("form0", "form0:j_id43", field=cls))
    confirm = (
        f'<form id="j_id8"><p>Processo encontrado {ORIGIN}</p><input id="{confirm_name}" '
        f'value="Sim, continuar" onclick="{ajax("j_id8", confirm_name)}"></form>'
    )
    inherited = "".join(
        select(f"{SEARCH}:{SEARCH}{suffix}Combo", 1, label)
        for suffix, label in (
            ("areaDireito", "DIREITO PREVIDENCIÁRIO"),
            ("jurisdicao", "Seção Judiciária Fictícia"),
            ("competencia", "Cível Geral"),
        )
    )
    callback = ajax("form0", "form0:j_id44", region="form0Region", field="form0:j_id44")
    save = ajax("form0", "form0:save", region="form0Region")
    ready = f'{form}{classes}<input id="form0:save" value="Incluir" onclick="{save}"></form>'
    responses = [
        confirm,
        inherited,
        "",
        form + "</form>",
        classes,
        f"<script>function form0invokeCallbackSelecaoClasseJudicial(){{{callback}}}</script>",
        "",
        ready,
    ]
    events = []
    posts = []

    def include_or_select(url, *, data, **_kwargs):
        fields = parse_qs(data)
        assert fields["javax.faces.ViewState"] == [session.state]
        posts.append(fields)
        if "form0:save" not in fields:
            return session._reply(url, responses.pop(0))
        assert events == ["before", "reserve"]
        assert fields[cls] == ["9"] and fields[comp] == ["5"]
        events.append("incluir")
        result = session._reply(url, f'<meta name="Location" content="{url}">')
        result.headers.update({"Ajax-Response": "redirect", "Location": url})
        return result

    def office_class(judicial_class):
        assert judicial_class == CLASS
        events.append("after" if events else "before")
        ids = ("9001",) if events == ["before"] else new_ids
        return tuple(
            SimpleNamespace(draft_id=id_, url=f"{t.incidental_url}?idProcesso={id_}&ca=ficticio") for id_ in ids
        )

    monkeypatch.setattr(session, "get", lambda url, **_kwargs: session._reply(url, initial))
    monkeypatch.setattr(session, "post", include_or_select)
    monkeypatch.setattr(step.pending, "office_class", office_class)
    classification = Classification(
        area="DIREITO PREVIDENCIÁRIO",
        jurisdiction="Seção Judiciária Fictícia",
        judicial_class="12078",
        reference_process=ORIGIN,
    )
    bind = Mock(side_effect=lambda *_: events.append("bind"))
    args = {"reserve": lambda: events.append("reserve"), "bind": bind, "classified": lambda: None}
    if new_ids == ("9001", "9002"):
        draft = step.create(classification, **args)
        assert draft.id == t.bound == "9002" and draft.incidental and draft.issued
        assert events == ["before", "reserve", "incluir", "after", "bind"]
    else:
        with pytest.raises(Inconclusive, match="one new draft"):
            step.create(classification, **args)
        bind.assert_not_called()
    with pytest.raises(RuntimeError, match="fresh conversation"):
        t.incluir_incidental({})
    assert not responses and posts[0][query] == [ORIGIN]
    assert sum("form0:save" in post for post in posts) == 1


def test_editor_origin_requires_a_field_or_label_and_catalog_scopes_the_class():
    assert editor_origin(f"<p>CNJ avulso {ORIGIN}</p>") == set()
    assert editor_origin(f"<dl><dt>Processo de origem</dt><dd>{ORIGIN}</dd></dl>") == {"00001010020264010001"}
    assert PROFILE.incidental_class("12078") == CLASS
    assert profile_for("trf5-1g").incidental_class(CLASS) is None


def test_incidental_party_reads_the_separate_role_column():
    soup = BeautifulSoup(
        "<tr><td>Editar</td><td>Advogada Fictícia - OAB PE12345 - CPF: 123.456.789-09</td><td>Advogada</td></tr>",
        "html.parser",
    )
    assert party_of(soup.tr) == PartyRow("Advogada Fictícia", "12345678909", "ADVOGADA", "PE12345")


def test_incidental_summary_reads_documents_priorities_and_origin():
    assert editor_origin(f"<p>Processo Originário: <strong>{ORIGIN}</strong></p>") == {"00001010020264010001"}
    html = (
        '<table id="processoDocumentoGridTabList"><thead><tr><th>Id</th><th>Documento</th><th>Tipo</th>'
        '</tr></thead><tbody><tr><td>101</td><td><a href="#" title="Teste.pdf (1 kB)">Teste</a></td>'
        "<td>Cumprimento de Sentença</td></tr></tbody></table>"
        '<table id="processoPrioridadeProcessoGridTabList"><tbody><tr><td>Idoso</td></tr></tbody></table>'
    )
    listing = document_listing(html, incidental=True)
    assert listing.complete and len(listing.rows) == 1
    assert priority_labels(html, incidental=True) == (["Idoso"], True)
