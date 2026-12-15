import json
from pathlib import Path

from bs4 import BeautifulSoup


def test_tjsc_movimentacao_form_and_choices():
    fixtures = Path(__file__).parent / "fixtures" / "intermediaria"
    form = BeautifulSoup((fixtures / "tjsc-1g.html").read_text(encoding="utf-8"), "html.parser").select_one(
        "form#frmProcessoLista"
    )
    assert form is not None
    assert form.select_one("#txtEvento[maxlength='100'] + #hdnEvento[type=hidden]")
    assert form.select_one("#txtTipo_Padrao + #selTipoArquivo_Padrao[type=hidden]")
    assert [option["value"] for option in form.select("#selIdSigilo_Padrao option")] == ["0", "1"]
    assert form.select_one("#btnPrepararMovimentacao") and form.select_one("#sbmMovimentar")

    choices = json.loads((fixtures / "tjsc-1g-opcoes.json").read_text(encoding="utf-8"))
    events = {row["id"]: row["descricao"] for row in choices["eventos"]}
    types = {row["id"]: row["descricao"] for row in choices["tiposDocumento"]}
    assert len(choices["eventos"]) == 93 and events["52"] == "PETIÇÃO"
    assert len(choices["tiposDocumento"]) == 399
    allowed = choices["tiposPorEvento"]["52"]
    assert len(set(allowed)) == 327
    assert set(allowed) < types.keys()
