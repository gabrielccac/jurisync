import json
from pathlib import Path


def test_trt10_peticionar_params_and_fields():
    path = Path(__file__).parent / "fixtures" / "intermediaria" / "trt10-1g.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["estruturasDocumento"][0]["padraoFuncionalidade"] is True
    assert payload["camposFormulario"] == {
        "metadados": {"tipo": None, "descricao": "", "sigiloso": False},
        "formato": ["PDF", "HTML"],
        "anexos": [],
    }

    types = payload["tiposDocumentoProcessoRecurso"]
    assert len(types) == 147
    assert len({row["id"] for row in types}) == 147
    assert sum(row["documentoPrincipalPdf"] for row in types) == 52
    assert sum(row["documentoPrincipalHtml"] for row in types) == 52
    attachments = {row["tipo"]["nomeTipoProcessoDocumento"] for row in types if row["documentoAnexo"]}
    assert sum(row["documentoAnexo"] for row in types) == 95
    assert "Procuração" in attachments
