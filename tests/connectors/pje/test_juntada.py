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
    <select name="{j.TYPE}" onchange="{change(j.TYPE, "cbTDDecoration:j_id1")}">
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
