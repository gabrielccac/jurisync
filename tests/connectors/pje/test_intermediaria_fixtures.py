from pathlib import Path

from bs4 import BeautifulSoup

from jurisync.connectors.pje.jsf import option_labels


def test_tjba_juntada_form():
    path = Path(__file__).parent / "fixtures" / "intermediaria" / "tjba-1g.html"
    form = BeautifulSoup(path.read_text(encoding="utf-8"), "html.parser").select_one("form#formularioUpload")
    assert form is not None
    types = option_labels(form.select_one('select[name="cbTDDecoration:cbTD"]'))
    assert len(types) == 56
    assert "Petição" in types
    assert types.count("Contestação") == 2
    assert form.select_one('input[name="ipDescDecoration:ipDesc"][maxlength="255"]')
    assert form.select_one('input[name="ipNroDecoration:ipNro"]')
    assert form.select_one('input[name="sigDPCBDecoration:sigDPCB"][type="checkbox"]')
    assert {field["value"] for field in form.select('input[name="raTipoDocPrincipal"]')} == {"HTML", "PDF"}
    assert form.select_one("#dvUploadPDF input[type=file]")
    assert form.select_one("#dvEditorHTML textarea")
    assert form.select_one('input[type="button"][value="Salvar"]')
