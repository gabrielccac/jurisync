from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from jurisync.connectors.pje.filing import juntada as j
from jurisync.core.filing.models import FilingNeedsHuman

CNJ = "0000001-00.2026.8.05.0001"
LINK = f"/pje/{j.DETAIL}?id=17&ca={'a' * 32}&aba=tbAnexar"
ROW = f"""<tr><td id="formAcervo:tbProcessos:17:info">{CNJ}
<a title="Peticionar nos autos" onclick="window.open('{LINK}')"></a></td></tr>"""
PAGE = f'<table><tbody id="formAcervo:tbProcessos:tb">{ROW}</tbody></table>'
FORM = (Path(__file__).parent / "fixtures/intermediaria/tjba-1g.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("portal", ["tjba-1g", "trf1-1g", "tjdft-1g"])
def test_exact_case_and_action(portal):
    assert (j.petition_link(PAGE, portal, CNJ) or "").endswith(LINK)
    for wrong in ("tbExpedientes", "tbAnexar&extra=x"):
        assert j.petition_link(PAGE.replace("tbAnexar", wrong), portal, CNJ) is None
    assert j.petition_link(PAGE.replace("id=17", "id=18"), portal, CNJ) is None
    assert j.petition_link(PAGE.replace(CNJ, "0000002-00.2026.8.05.0001"), portal, CNJ) is None
    with pytest.raises(FilingNeedsHuman):
        j.petition_link(PAGE.replace(ROW, ROW + ROW.replace("17", "18")), portal, CNJ)


def test_direct_listing_avoids_search_in_another_box(monkeypatch):
    tab = SimpleNamespace(open=lambda: [{"count": 1}], node=lambda _: PAGE)
    monkeypatch.setattr(j.acervo, "Tab", lambda *_: tab)
    assert j.find_petition(None, "trf1-2g", CNJ).endswith(LINK)


def test_checked_notice_blocks_before_postback():
    html = FORM.replace("</form>", '<input type="checkbox" name="expTb:0:cbExp" checked></form>')
    kind, label = next(iter(j.principal_types(html).items()))
    with pytest.raises(FilingNeedsHuman, match="seleção adicional"):
        j.pdf_controls(None, "tjba-1g", html, kind, label)


def test_duplicate_labels_keep_distinct_codes():
    options = j.principal_types(FORM)
    assert len(options) == 56
    assert list(options.values()).count("Contestação") == 2
    with pytest.raises(FilingNeedsHuman):
        j.pdf_controls(None, "tjba-1g", FORM, "0", "Petição")


def change(name, control):
    return f"""A4J.AJAX.Submit('formularioUpload',event,{{'parameters':{{'ajaxSingle':'{name}','{control}':'{control}'}}}})"""


def test_pdf_selection_refreshes_viewstate_and_never_saves(monkeypatch):
    html = f"""<form id="formularioUpload"><input name="javax.faces.ViewState" value="old">
    <input name="{j.DESCRIPTION}" value=""><select name="{j.TYPE}" onchange="{change(j.TYPE, "cbTDDecoration:j_id1")}">
    <option value="{j.jsf.NO_SELECTION}">Selecione</option><option value="0">Petição</option></select>
    <input type="submit" name="assinar" value="Assinar"></form>"""
    radio = f"""<input name="javax.faces.ViewState" value="fresh">
    <input name="raTipoDocPrincipal" value="PDF" onclick="{change("raTipoDocPrincipal", "j_id2")}">"""
    pdf = '<div id="dvUploadPDF"><input type="file"></div>'
    calls = []

    def post(session, url, fields, **kwargs):
        calls.append(fields)
        return SimpleNamespace(text=radio if len(calls) == 1 else pdf, content=None)

    monkeypatch.setattr(j.jsf, "post", post)
    assert j.pdf_controls(None, "tjba-1g", html, "0", "Petição") == pdf
    assert [fields["javax.faces.ViewState"] for fields in calls] == ["old", "fresh"]
    assert all("assinar" not in fields for fields in calls)
    assert calls[-1]["raTipoDocPrincipal"] == "PDF"
    with pytest.raises(FilingNeedsHuman):
        j.pdf_controls(None, "tjba-1g", html.replace("cbTDDecoration:j_id1", "assinar"), "0", "Petição")
    assert len(calls) == 2


REMOVE = "j_id31:0:commandLinkRemoverArquivo"
EXPECTED = j.PendingDraft(
    "17", "101", "0", "Petição fictícia", (j.PendingAttachment("anexo.pdf", "anexo", "10", "Outros documentos", 1),)
)
PENDING = f"""<form id="formularioUpload">
<input name="javax.faces.ViewState" value="fresh">
<select name="{j.TYPE}"><option value="0" selected>Petição</option></select>
<input name="{j.DESCRIPTION}" value="Petição fictícia">
<input name="raTipoDocPrincipal" type="radio" value="HTML" checked>
<div id="j_id31:0:preview">
<span data-dz-name="anexo.pdf"></span>
<input name="j_id31:0:ordem" value="1">
<select name="j_id31:0:tipoDoc"><option value="10" selected>Outros documentos</option></select>
<input name="j_id31:0:descDoc" value="anexo">
<a id="{REMOVE}" onclick="if (!window.confirm('Excluir este documento anexo?')) return false;
A4J.AJAX.Submit('formularioUpload',event,{{'containerId':'j_id15','oncomplete':function(){{removerArquivo(event, this);}},
'parameters':{{'{REMOVE}':'{REMOVE}'}}}})"></a>
</div>
<script>openPopUp('pop','/pje/Processo/reportReciboPDF.seam?idBin=123&amp;idProcessoDoc=101&amp;idProcessoTrf=17');</script>
<input type="button" name="btn-assinador" id="btn-assinador">
</form>""".replace("&amp;", "&")


def test_trf1_single_attachment_event_is_bound_to_the_same_control():
    page = PENDING.replace("removerArquivo(event, this);", "acaoSincronizarDropzoneAposRemocao();removeComplete();")
    page = page.replace("'parameters':{", "'parameters':{'ajaxSingle':'" + REMOVE + "',")
    fields = j._remove_fields(page, EXPECTED, "trf1-1g")
    assert fields["ajaxSingle"] == fields[REMOVE] == REMOVE
    with pytest.raises(FilingNeedsHuman):
        j._remove_fields(page, EXPECTED, "tjba-1g")
    with pytest.raises(FilingNeedsHuman):
        j._remove_fields(page.replace("'ajaxSingle':'j_id31:0", "'ajaxSingle':'j_id31:1"), EXPECTED, "trf1-1g")


def test_removal_is_bound_to_pending_row(monkeypatch):
    assert j.pending_draft(PENDING) == EXPECTED
    monkeypatch.setattr(j, "open_editor", lambda *args, **kwargs: PENDING)
    posts = []
    monkeypatch.setattr(j.jsf, "post", lambda session, url, data, **kwargs: posts.append(data))
    j.remove_last_attachment(None, "tjba-1g", CNJ, EXPECTED)
    assert len(posts) == 1
    assert posts[0][REMOVE] == REMOVE
    assert posts[0]["javax.faces.ViewState"] == "fresh"
    assert posts[0]["AJAXREQUEST"] == "j_id15"
    assert "btn-assinador" not in posts[0]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("idProcessoDoc=101", "idProcessoDoc=102"),
        ("idProcessoTrf=17", "idProcessoTrf=18"),
        ("anexo.pdf", "outro.pdf"),
        ('value="10"', 'value="10">Outro</option><option value="11"'),
        ('value="10"', 'value="12">Outros documentos</option><option value="11"'),
        ('value="1"', 'value="2"'),
        ("Outros documentos", "Tipo alterado"),
        ("Petição fictícia", "Outra petição"),
        ("commandLinkRemoverArquivo", "commandLinkLimpar"),
        ("btn-assinador", "assinado"),
        ("</form>", '<span data-dz-name="outro.pdf"></span></form>'),
        ("</form>", '<input name="assinar" value="1"></form>'),
    ],
)
def test_changed_or_unknown_draft_prevents_removal(old, new):
    with pytest.raises(FilingNeedsHuman):
        j._remove_fields(PENDING.replace(old, new), EXPECTED)


def test_changed_seam_value_only_when_old_code_absent_and_label_unique():
    payload = j._remove_fields(PENDING.replace('value="10"', 'value="11"'), EXPECTED)
    assert payload["j_id31:0:tipoDoc"] == "11"


FID = "processoDocumentoGridList:0:j_id1:formExclusaoDocumentos"
DELETE = FID + ":j_id2"
MAIN = replace(EXPECTED, attachments=())
GRID = f"""<table id="processoDocumentoGridList"><thead><tr>{"<th></th>" * 11}</tr></thead>
<tbody id="processoDocumentoGridList:tb"><tr><td>101</td>{"<td></td>" * 4}
<td>Documento não juntado</td><td>Petição fictícia</td><td>Petição</td><td></td><td></td>
<td><a href="/pje/Processo/Consulta/assinaDocumento.seam?idProcessoDocumento=101">Assinar</a>
<form id="{FID}" action="/pje/{j.DETAIL}" method="post">
<input name="javax.faces.ViewState" value="row-state">
<a id="{DELETE}" title="Excluir" onclick="if(!confirm('Deseja realmente excluir o documento?'))return false;
A4J.AJAX.Submit('{FID}',event,{{'parameters':{{'{DELETE}':'{DELETE}','ajaxSingle':'{DELETE}'}}}})"></a>
</form></td></tr></tbody></table>"""


def test_extra_column_requires_exact_trf1_headers():
    headers = ["", "Id", "", "", "", "", "", "Documento", "Tipo", "", "", ""]
    grid = GRID.replace("<th></th>" * 11, "".join(f"<th>{name}</th>" for name in headers))
    grid = grid.replace("<td>101", "<td></td><td>101")
    assert j._delete_fields(grid, MAIN, "Petição")[DELETE] == DELETE
    with pytest.raises(FilingNeedsHuman):
        j._delete_fields(grid.replace(">Id<", ">Outro<"), MAIN, "Petição")


def test_pdf_reopen_preserves_attachment_grid_and_latest_state(monkeypatch):
    html = f"""<form id="formularioUpload"><input name="javax.faces.ViewState" value="old">
    <input name="{j.DESCRIPTION}" value="Petição fictícia"><select name="{j.TYPE}">
    <option value="1" selected>Petição</option></select>
    <input type="radio" name="raTipoDocPrincipal" value="HTML" checked>
    <input type="radio" name="raTipoDocPrincipal" value="PDF" onclick="{change("raTipoDocPrincipal", "j_id2")}">
    <div id="divArquivos"></div><div data-dz-name="anexo.pdf"></div></form>"""
    fragment = (
        '<input name="javax.faces.ViewState" value="fresh"><div id="divArquivos"><a id="btnDownloadPdf"></a></div>'
    )
    calls = []

    def post(session, url, fields, **kwargs):
        calls.append(fields)
        return SimpleNamespace(text=fragment, content=None)

    monkeypatch.setattr(j.jsf, "post", post)
    view = j._render_pdf(None, "tjba-1g", html)
    assert "anexo.pdf" in view and "btnDownloadPdf" in view
    assert j.jsf.view_state(view) == "fresh"
    j._render_pdf(None, "tjba-1g", view)
    assert len(calls) == 1


def test_only_row_deletion_command():
    fields = j._delete_fields(GRID, MAIN, "Petição")
    assert fields[DELETE] == fields["ajaxSingle"] == DELETE
    assert fields["javax.faces.ViewState"] == "row-state"
    assert not any("assin" in key or "btnExcluirPdf" in key for key in fields)
    with pytest.raises(FilingNeedsHuman):
        j._delete_fields(GRID, EXPECTED, "Petição")


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("não juntado", "juntado"),
        ("Petição fictícia", "Outra descrição"),
        ("idProcessoDocumento=101", "idProcessoDocumento=102"),
        ("<td>101</td>", "<td>102</td>"),
        ('title="Excluir"', 'title="Assinar"'),
        ("</tbody>", '</tbody><tfoot class="rich-datascr"></tfoot>'),
        ("'ajaxSingle'", "'outro'"),
        ("formExclusaoDocumentos", "formAssinar"),
    ],
)
def test_wrong_document_or_changed_action_cannot_delete(before, after):
    with pytest.raises(FilingNeedsHuman):
        j._delete_fields(GRID.replace(before, after), MAIN, "Petição")


def test_only_full_empty_tab_confirms_absence(monkeypatch):
    assert j.pending_draft(FORM) is None
    for page in (
        PENDING,
        '<div id="dvUploadPDF"><input type="file"></div>',
        FORM.replace("</form>", '<span data-dz-name="anexo.pdf"></span></form>'),
        FORM.replace("</form>", '<script>var x="idProcessoDoc=101";</script></form>'),
    ):
        monkeypatch.setattr(j, "open_editor", lambda *args, html=page, **kwargs: html)
        with pytest.raises(j.FilingDeleteUncertain):
            j.confirm_deletion(None, "tjba-1g", CNJ, MAIN)
    monkeypatch.setattr(j, "open_editor", lambda *args, **kwargs: FORM)
    monkeypatch.setattr(j, "_open_tab", lambda *args: GRID)
    with pytest.raises(j.FilingDeleteUncertain):
        j.confirm_deletion(None, "tjba-1g", CNJ, MAIN)
    monkeypatch.setattr(j, "_open_tab", lambda *args: GRID.replace("101", "102"))
    j.confirm_deletion(None, "tjba-1g", CNJ, MAIN)


def test_complete_removal_reopens_between_writes_and_afterwards(monkeypatch):
    without_attachment = PENDING[: PENDING.index('<div id="j_id31')] + PENDING[PENDING.index("<script>") :]
    sessions = iter([1, 2, 3])
    posts = []

    def editor(session, portal, number, *, process_id):
        assert (portal, number, process_id) == ("tjba-1g", CNJ, "17")
        return {1: PENDING, 2: without_attachment, 3: FORM}[session]

    def grid(session, portal, number, process_id, tab):
        assert tab == j.DOCUMENTS
        return {2: GRID, 3: GRID.replace("101", "102")}[session]

    def post(session, url, fields, **kwargs):
        assert url.endswith(j.DETAIL)
        posts.append((session, fields))

    monkeypatch.setattr(j, "open_editor", editor)
    monkeypatch.setattr(j, "_open_tab", grid)
    monkeypatch.setattr(j.jsf, "post", post)
    j.delete_pending(lambda: nullcontext(next(sessions)), "tjba-1g", CNJ, EXPECTED)
    assert [(session, fields.get(REMOVE), fields.get(DELETE)) for session, fields in posts] == [
        (1, REMOVE, None),
        (2, None, DELETE),
    ]


@pytest.mark.parametrize("timeout", [True, False])
def test_uncertain_attachment_removal_stops_before_main(monkeypatch, timeout):
    posts = []

    def post(session, url, fields, **kwargs):
        posts.append(fields)
        if timeout:
            raise TimeoutError

    monkeypatch.setattr(j, "open_editor", lambda *args, **kwargs: PENDING)
    monkeypatch.setattr(j.jsf, "post", post)
    with pytest.raises(j.FilingDeleteUncertain):
        j.delete_pending(lambda: nullcontext(None), "tjba-1g", CNJ, EXPECTED)
    assert len(posts) == 1 and REMOVE in posts[0]


def test_unvalidated_portal_and_reassigned_case_stop_before_any_action(monkeypatch):
    with pytest.raises(FilingNeedsHuman):
        j.delete_pending(lambda: nullcontext(None), "tjdft-1g", CNJ, EXPECTED)
    monkeypatch.setattr(j, "find_petition", lambda *args: LINK)
    with pytest.raises(FilingNeedsHuman):
        j.open_editor(None, "tjba-1g", CNJ, process_id="18")


def test_trf5_process_parameter_is_scoped_to_the_portal():
    page = PAGE.replace("id=17&", "idProcesso=17&")
    assert j.petition_link(page, "trf5-1g", CNJ)
    assert not j.petition_link(page, "trf1-1g", CNJ)
    assert not j.petition_link(PAGE, "trf5-1g", CNJ)
    assert not j.petition_link(page.replace("idProcesso=17", "idProcesso=18"), "trf5-1g", CNJ)


def test_federal_removal_controls_are_scoped_to_the_portal():
    page = PENDING.replace("j_id31:", "repeatAnexos:")
    control = "repeatAnexos:0:commandLinkRemoverArquivo"
    assert j._remove_fields(page, EXPECTED, "trf3-1g")[control] == control
    assert j._remove_fields(PENDING, EXPECTED, "trf5-1g")[REMOVE] == REMOVE
    with pytest.raises(FilingNeedsHuman):
        j._remove_fields(page, EXPECTED, "trf5-1g")
    with pytest.raises(FilingNeedsHuman):
        j._remove_fields(PENDING, EXPECTED, "trf3-1g")
