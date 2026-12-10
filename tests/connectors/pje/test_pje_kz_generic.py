"""Pedido genérico, opções e releituras do TRT5 contra a API fictícia."""

import json
import re
from pathlib import Path

import pytest

from jurisync.connectors.pje.kz_filing import catalog, generic, run
from jurisync.core.errors import InputError
from jurisync.core.filing import FilingNeedsHuman
from tests.connectors.pje.filing_support import pdf
from tests.connectors.pje.kz_filing_fake import ADDRESS, AUTHOR, DEFENDANT, DRAFT_ID, LAWYER, FakeKz


@pytest.fixture(name="files")
def pdfs(tmp_path):
    (tmp_path / "peticao.pdf").write_bytes(pdf("peticao"))
    (tmp_path / "procuracao.pdf").write_bytes(pdf("procuracao"))
    return tmp_path


def request():
    return {
        "portal": "trt5-1g",
        "processo": {
            "jurisdicao": "Salvador",
            "classe": "Ação Trabalhista - Rito Ordinário",
            "assuntos": [
                {"codigo": "14010", "busca": "dano", "nome": "Indenização por Dano Moral"},
                {"codigo": "13875", "busca": "13875", "nome": "Adicional de Insalubridade"},
            ],
            "valor_causa": "10.000,12",
            "justica_gratuita": True,
            "tutela_liminar": True,
            "segredo_justica": True,
            "prioridades": ["Idoso"],
            "juizo_100_digital": True,
        },
        "partes": [
            {
                "polo": "ativo",
                "papel": "RECLAMANTE",
                "tipo_pessoa": "Física",
                "cpf": AUTHOR["cpf"],
                "nome": AUTHOR["nome"],
                "endereco": {
                    "cep": ADDRESS["nroCep"],
                    "numero": ADDRESS["numero"],
                    "complemento": ADDRESS["complemento"],
                },
                "representantes": [
                    {
                        "tipo": "Advogado",
                        "cpf": LAWYER["cpf"],
                        "nome": LAWYER["nome"],
                        "oab_numero": LAWYER["numeroOab"],
                        "oab_uf": "BA",
                    }
                ],
            },
            {
                "polo": "passivo",
                "papel": "RECLAMADO",
                "tipo_pessoa": "Jurídica",
                "cnpj": DEFENDANT["cnpj"],
                "nome": DEFENDANT["nome"],
            },
        ],
        "documentos": [
            {"arquivo": "peticao.pdf", "principal": True, "tipo": "Petição Inicial", "descricao": "Inicial de teste"},
            {"arquivo": "procuracao.pdf", "tipo": "Procuração", "descricao": "Procuração de teste"},
        ],
    }


def args(stage, payload, folder):
    path = folder / "pedido.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return run.parser().parse_args([stage, "--request", str(path), "--run", str(folder / "run")])


def test_inventory_only_contains_classified_controls_and_public_metadata(monkeypatch):
    inventory = catalog.observed()
    assert not re.search(r"\d{7,}", catalog.OBSERVED.read_text(encoding="utf-8"))
    for control in inventory["controls"]:
        assert set(control) <= {
            "screen",
            "control",
            "kind",
            "label",
            "required",
            "conditional",
            "optionCount",
            "options",
        }
        assert len(control.get("options", [])) <= 40
    assert set(catalog.FIELD_IDS.values()) == {field.id for field in catalog.build_catalog().fields}
    controls = inventory["controls"]
    controls.append({**controls[0], "control": "campoNovo"})
    monkeypatch.setattr(catalog, "observed", lambda: inventory)
    with pytest.raises(ValueError, match="divergem"):
        catalog.build_catalog()


def test_committed_guide_is_generated_and_its_example_validates():
    guide_path = Path(__file__).resolve().parents[3] / "docs" / "protocolo" / "guias" / "trt5-1g.md"
    guide = guide_path.read_text(encoding="utf-8")
    assert guide == catalog.guide()
    assert generic.to_payload(json.loads(guide.split("```json\n", 1)[1].split("```", 1)[0]))


def test_validate_refuses_unsupported_fields_without_logging_in(files):
    data = request()
    data["processo"]["processo_referencia"] = "0000000-00.2026.5.05.0000"
    data["partes"][0]["endereco"]["logradouro"] = "Rua Inventada"
    data["documentos"][0]["sigiloso"] = False
    with pytest.raises(
        InputError, match=r"processo.processo_referencia.*parte.endereco.logradouro.*documento.sigiloso"
    ):
        run.run_stage("validate", args("validate", data, files), login=lambda _: pytest.fail("validate fez login"))


def test_generic_fill_verify_and_live_options_through_fake(files):
    data = request()
    portal = FakeKz(auto_lawyer=True)

    def login(_):
        return portal.session()

    assert run.run_stage("validate", args("validate", data, files), login=login)["ok"]
    assert portal.calls == []
    result = run.run_stage("create-fill", args("create-fill", data, files), login=login)
    assert all(result["checks"].values()) and result["draftId"] == str(DRAFT_ID)
    writes = portal.writes()
    assert not any("assinatura" in path or "protocolo" in path for _, path in writes)
    assert not any("/pessoas/" in path or "porParteAdvogados" in path for _, path in writes)
    opts = run.options("trt5-1g", "Salvador", "ATOrd", "dano", draft_id=str(DRAFT_ID), login=login)
    assert opts["assuntos"][0]["nome"] == "Indenização por Dano Moral"
    assert opts["tiposAnexo"] == [{"id": 52, "nome": "Procuração"}]
    assert opts["prioridades"] == ["Idoso"]
    draft = portal.drafts[DRAFT_ID]
    draft["process"].update(tutelaOuLiminar=False, segredoDeJustica=False)
    draft["subjects"][0]["principal"] = False
    draft["parties"]["ATIVO"][0]["idEndereco"] = 10
    draft["parties"]["ATIVO"][0]["representantes"][0]["cpf"] = AUTHOR["cpf"]
    draft["priorities"].clear()
    report = run.run_stage("verify", args("verify", data, files), login=login)
    assert set(report["problems"]) == {
        "assunto_principal",
        "advogado",
        "tutela_liminar",
        "segredo_justica",
        "prioridades",
        "endereco_autor",
    }
    assert portal.writes() == writes


@pytest.mark.parametrize("change", ("subject", "address", "lawyer", "role"))
def test_generic_preflight_never_writes_on_mismatched_case_data(files, change):
    data = request()
    if change == "subject":
        data["processo"]["assuntos"][0]["nome"] = "Um assunto diferente"
    elif change == "address":
        data["partes"][0]["endereco"]["numero"] = "99"
    elif change == "lawyer":
        data["partes"][0]["representantes"][0]["oab_numero"] = "99999"
    else:
        data["partes"][0]["papel"] = "AUTOR"
    portal = FakeKz()
    with pytest.raises(InputError if change != "address" else FilingNeedsHuman):
        run.run_stage("create-fill", args("create-fill", data, files), login=lambda _: portal.session())
    assert portal.writes() == []
