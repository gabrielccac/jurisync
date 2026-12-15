import hashlib
from contextlib import contextmanager, nullcontext
from io import BytesIO
from unittest.mock import Mock

import pytest

from jurisync.connectors.pje.filing import juntada as ui
from jurisync.connectors.pje.filing import juntada_adapter as a
from jurisync.core.errors import InputError
from jurisync.core.filing.models import (
    ArtifactRef,
    FilingEvent,
    FilingNeedsHuman,
    JuntadaDocument,
    JuntadaRequest,
    JuntadaRequestSnapshot,
)

DATA = b"synthetic"
CNJ = "0000001-00.2026.8.05.0001"


def snapshot(portal="tjba-1g"):
    refs = tuple(
        ArtifactRef(artifact_id=i * 32, sha256=hashlib.sha256(DATA).hexdigest(), size_bytes=len(DATA), pages=1)
        for i in "ab"
    )
    request = JuntadaRequest(
        portal=portal,
        processo=CNJ,
        tipo="peticao",
        documentos=(
            JuntadaDocument(arquivo=refs[0].artifact_id, tipo="peticao", principal=True, descricao="Minuta"),
            JuntadaDocument(arquivo=refs[1].artifact_id, tipo="anexo"),
        ),
    )
    return JuntadaRequestSnapshot(tenant="office", user="lawyer", court="TJBA", request=request, artifacts=refs)


@contextmanager
def opener(ref):
    yield ref.artifact_id[0] + ".pdf", BytesIO(DATA)


def session():
    adapter = a.JsfJuntadaAdapter("tjba-1g", lambda _: nullcontext(None))
    s = a.JsfSession(adapter, snapshot(), None, opener)
    s.process = "21"
    return s


def test_saved_main_must_match_in_the_same_response():
    page = """<span class="outNomeArquivo">a.pdf</span>
    <a id="btnDownloadPdf" onclick="window.open('/pje/downloadProcessoDocumento.seam?id=101&codIni=11')"></a>
    <a id="btnExcluirPdf"></a>"""
    assert a._main_id(page, "a.pdf") == "101"
    for invalid in (page + page, page.replace("a.pdf", "b.pdf"), page.replace("btnExcluirPdf", "other")):
        with pytest.raises(FilingNeedsHuman):
            a._main_id(invalid, "a.pdf")


def test_creation_requires_empty_grid_and_editor(monkeypatch):
    s = session()
    monkeypatch.setattr(ui, "_open_tab", lambda *args: "grid")
    monkeypatch.setattr(
        ui, "_document_rows", lambda html: {"20": a.BeautifulSoup("<tr>Documento não juntado</tr>", "html.parser")}
    )
    post = Mock()
    monkeypatch.setattr(a.Upload, "main", post)
    with pytest.raises(FilingNeedsHuman):
        s.create_pending()
    post.assert_not_called()


def test_unchanged_prefix_and_verification(monkeypatch):
    s = session()
    monkeypatch.setattr(s, "_read", lambda: "view")
    attachment = ui.PendingAttachment("b.pdf", "b", "9", "Outros documentos", 1)
    draft = ui.PendingDraft("21", "101", "45", "Minuta", ())
    rows = []
    monkeypatch.setattr(ui, "pending_draft", lambda html: a.ui.PendingDraft("21", "101", "45", "Minuta", tuple(rows)))
    monkeypatch.setattr(ui, "principal_types", lambda html: {"45": "Petição"})
    monkeypatch.setattr(ui, "_editor", lambda html: a.BeautifulSoup("<form></form>", "html.parser"))
    monkeypatch.setattr(a, "_pdf_view", lambda *args: ("view", "state", "101"))
    attach = Mock(side_effect=lambda *args: rows.append(attachment))
    monkeypatch.setattr(a, "_attach", attach)
    ctx = Mock()
    remote = s._ref(draft.document_id)
    s.prepare_documents(remote, ctx)
    s.prepare_documents(remote, ctx)
    s.verify(remote, ctx)
    attach.assert_called_once()
    ctx.emit_event.assert_called_with("verify", "hash_unverifiable")
    attached = [call for call in ctx.emit_event.call_args_list if call.args[1] == "document_attached"]
    assert [call.kwargs for call in attached] == [{"item_ref": "doc-02"}]
    for call in ctx.emit_event.call_args_list:  # as the hosted store validates them
        FilingEvent(seq=1, at="2026-01-01T00:00:00Z", phase=call.args[0], code=call.args[1], **call.kwargs)
    with pytest.raises(FilingNeedsHuman):
        s.verify(s._ref("102"), ctx)
    rows.append(attachment)
    with pytest.raises(FilingNeedsHuman):
        s.delete_pending(remote)


@pytest.mark.parametrize(
    ("portal", "label"),
    [("trf1-1g", "Documentos Diversos"), ("trf3-1g", "Documento Comprobatório"), ("trf5-1g", "Documentos Diversos")],
)
def test_federal_document_labels(portal, label):
    adapter = a.JsfJuntadaAdapter(portal, lambda _: nullcontext(None))
    assert adapter.catalog.principal_types["peticao"].label == "Manifestação"
    assert adapter.catalog.attachment_types["anexo"].label == label


def test_duplicate_name_rejected():
    adapter = a.JsfJuntadaAdapter("tjba-1g", lambda _: nullcontext(None))
    with pytest.raises(InputError), adapter.open(snapshot(), lambda ref: nullcontext(("same.pdf", BytesIO(DATA)))):
        pytest.fail("same name")
