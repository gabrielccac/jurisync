import hashlib
from contextlib import nullcontext
from io import BytesIO
from unittest.mock import Mock

import pytest

from jurisync.connectors.eproc.filing import movement as m
from jurisync.connectors.eproc.filing.juntada_adapter import EprocJuntadaAdapter
from jurisync.core.filing.models import (
    ArtifactRef,
    FilingNeedsHuman,
    JuntadaDocument,
    JuntadaRequest,
    JuntadaRequestSnapshot,
)


@pytest.mark.parametrize("key", ["tjsc-1g", "tjsc-2g", "trf6-1g"])
def test_lifecycle_binds_the_saved_documents_before_deactivation(monkeypatch, key):
    content = b"%PDF-test"
    ref = ArtifactRef(
        artifact_id="a" * 32, sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content), pages=1
    )
    request = JuntadaRequest(
        portal=key,
        processo="0000001-00.2026.4.06.0001" if key == "trf6-1g" else "0000001-00.2026.8.24.0001",
        tipo="52",
        documentos=(JuntadaDocument(arquivo=ref.artifact_id, tipo="13", principal=True),),
    )
    spec = JuntadaRequestSnapshot(
        tenant="office", user="user", court="TRF6" if key == "trf6-1g" else "TJSC", request=request, artifacts=(ref,)
    )

    def login(portal):
        assert portal == key
        return nullcontext((None, "panel", "url"))

    adapter = EprocJuntadaAdapter(login, key)
    assert adapter.catalog.attachment_types["262"].label == ("ANEXO" if key == "trf6-1g" else "Anexo")
    prep = Mock(fields={"hdnIdProcesso": "1" * 30}, owner="owner")
    row = Mock(key="2" * 30)
    row.verify.return_value = ("3" * 30,)
    monkeypatch.setattr(m.Preparation, "open", Mock(return_value=prep))
    monkeypatch.setattr(m, "document_ids", Mock(return_value=row.verify.return_value))
    pending = Mock(return_value=row)
    monkeypatch.setattr(m, "pending", pending)
    with adapter.open(spec, lambda _: nullcontext(("file.pdf", BytesIO(content)))) as session:
        prep.page.soup = session.files[0].name
        remote = session.create_pending()
        assert pending.call_args.kwargs["portal"] == key
        prep.stage.assert_called_once()
        prep.save.assert_called_once()
        assert session.inspect_pending(remote) == remote
        row.verify.return_value = ("4" * 30,)
        with pytest.raises(FilingNeedsHuman):
            session.delete_pending(remote)
        row.remove.assert_not_called()
        row.verify.return_value = ("3" * 30,)
        session.delete_pending(remote)
        row.remove.assert_called_once()
        pending.return_value = None
        monkeypatch.setattr(m.ui, "open_editor", lambda *args: ("url", "<form></form>"))
        assert session.inspect_pending(remote) is None


def test_pending_requires_same_case_row_and_removal_action():
    key = "1" * 30
    case = "0000001-00.2026.8.24.0001"
    url = "https://" + m.ui.portals.eproc(m.PORTAL).host + "/eproc/controlador.php"
    link = f"controlador.php?acao={m.VIEW}&acao_origem={m.LIST}&acao_retorno=principal&txtNumProcesso=00000010020268240001&idProcessoPendenteMovimentacao={key}&hash={'a' * 32}"
    html = f"""<form id="frmMovimentacaoFutura" method="post">
    <table class="infraTable"><tr><td><input name="chkInfraItem0" type="checkbox" value="{key}"></td>
    <td>{case}</td><td>PETIÇÃO</td>{"<td></td>" * 5}<td><a href="{link}"></a>
    <a onclick="acaoDesativar('{key}', 'teste')"></a></td></tr></table></form>"""
    row = m.pending_row(html, url, case)
    assert row and row.key == key
    for wrong in (
        html.replace(case, "0000002-00.2026.8.24.0001"),
        html.replace("acaoDesativar('1", "acaoDesativar('2"),
        html.replace("Movimentacao=1", "Movimentacao=2"),
        html.replace('type="checkbox"', 'type="checkbox" checked'),
    ):
        with pytest.raises(FilingNeedsHuman):
            m.pending_row(wrong, url, case)
    with pytest.raises(FilingNeedsHuman):
        m.removal(html, url, key)


def test_never_post_real_movement_or_extra_action(monkeypatch):
    send = Mock()
    monkeypatch.setattr(m.client, "send", send)
    for fields in (
        {"acao": "movimentar"},
        {"acao": m.ui.PREPARE, "sbmMovimentar": "1"},
        {"acao": m.ui.PREPARE, "chkPrazo": "1"},
    ):
        with pytest.raises(FilingNeedsHuman):
            m.post(None, "", m.ui.MOVEMENT, fields)
    send.assert_not_called()


def test_staged_documents_must_match_in_order():
    files = (m.File("a.pdf", "13", "A", b"%PDF-"), m.File("b.pdf", "262", "B", b"%PDF-"))
    rows = "".join(
        f"""<tr><td><input name="hdnDoc" value="{i}"><input id="hdnTipoArquivo_{i}" value="{file.kind}">
    <input id="hdnSigiloArquivo_{i}" value="0"><input id="hdnObsArquivo_{i}" value="{file.description}"></td></tr>"""
        for i, file in enumerate(files, 1)
    )
    html = f'<table id="tbDocumentosCadastradas">{rows}</table>'
    assert m.document_ids(html, files) == ("1", "2")
    for wrong in (
        html.replace('value="0"', 'value="1"'),
        html.replace('value="2"', 'value="1"'),
        html.replace('value="A"', 'value="B"'),
    ):
        with pytest.raises(FilingNeedsHuman):
            m.document_ids(wrong, files)
    with pytest.raises(FilingNeedsHuman):
        m.document_ids(html, files[::-1])
