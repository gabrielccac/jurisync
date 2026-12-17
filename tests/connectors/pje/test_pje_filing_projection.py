"""Equivalência offline de planos e fingerprints dos portais com escrita validada."""

import copy
import json
from dataclasses import replace
from pathlib import Path

import pytest

from jurisync.connectors.pje.filing.projection import plan_from_request
from jurisync.connectors.pje.kz_filing import catalog as kz_catalog
from jurisync.connectors.pje.kz_filing.paths import LABOR_FIELDS
from jurisync.connectors.pje.kz_filing.projection import legacy_plan_hash
from jurisync.connectors.pje.kz_filing.projection import plan_from_request as kz_plan_from_request
from jurisync.core.filing import ArtifactRef
from tests.connectors.pje.test_pje_filing_generic import REQUEST

# Fingerprints capturados do motor anterior com estes mesmos dados fictícios.
JSF_FINGERPRINTS = {
    "tjba-1g": [
        "b603e30d1ff4f4bcab80c786c8628235",
        "3bc56aef3c16a687d97433e20f463d46",
        "e71d0d658b1b8b477227eeecaa16d413",
        "8cb673b593263138745472897271737e",
        "3824f2116e4af752efe548f4b3cf87d1",
        "fe6d319979be218739308eca2378e9e3",
    ],
    "tjba-2g": [
        "f1890fdb705c4020f960ca6d8fda87b5",
        "5e9254adc020a1daab223ce089d89cf6",
        "e71d0d658b1b8b477227eeecaa16d413",
        "8cb673b593263138745472897271737e",
        "968823dc4cb76549a1d84dff9947a6ad",
        "790f0711fa7e47582f3d71704fd82cbf",
    ],
    "trf1-1g": [
        "31a4a26379c4a3fe579f9f8b7265aef6",
        "8920eede5ac513a96bcc5846aac43c17",
        "174912f17eeff3ab1926ab6623e3bd8f",
        "8cb673b593263138745472897271737e",
        "3824f2116e4af752efe548f4b3cf87d1",
        "812761819ec34ca9befbeb4f7a912eb3",
    ],
    "trf1-2g": [
        "7baaa7fb95656f1b3169795557ef20e6",
        "a6fae070333538a73581e3b8779d1f43",
        "e71d0d658b1b8b477227eeecaa16d413",
        "8cb673b593263138745472897271737e",
        "533faee0ed492c628b34c4bc8d94a722",
        "f1fe856976e8e52f69789efa1351fbb4",
    ],
    "trf5-1g": [
        "7c5a324cd00837ec36f6f92a949aafc2",
        "4e7dc5f37c779dc1e9c69e586f2d2579",
        "b7522e5c2af8c96b0f1e3c5573d92e7c",
        "654495d7acf8dfc5d6c1b95a63d3f73f",
        "bd29b466c2f418833888a82e4a83f685",
        "dfb942f6e85078202c7eeaec3b0b1e43",
    ],
}
KZ_HASHES = {
    "trt1-1g": "d7e6b3ee741ae8c64b97dab884b0576c1d0b7c096ce9efd234cd4e59b6e375b5",
    "trt1-2g": "20b93baf193bbe38f2cc0211271eab261624e318f57e942ba16d70dcc4104e44",
    "trt10-1g": "500dac6551474a9aeb05114475965520905e27c2f701d11e57da5ffdf8b4366b",
    "trt10-2g": "2e2bc8aeac86f6571a7a55079568ad1aea0a1e8eac2edab1eaca056d0a1a4f3c",
    "trt20-1g": "93f1960bcd393e6d18a2ea76e7368271663d8f8d85b5cbaafdf9c837e9d4c4af",
    "trt20-2g": "ccbf8071ba564723b836f8c053b651e4be8bf07d2e84986b7b1b19b9f69859bc",
    "trt5-1g": "6738e139e9e037d8f824c929f0dae185a9a9dac62d1b620aa6c819d0319399b7",
    "trt5-2g": "2c935a40eda4a4a768880f84065149a626ec139dbc5a56c87697e126b70d428d",
    "tst": "23b027d93632f68311b8c4ef0e9fa508f429a55b1100955d9f4c3beb03beb5b5",  # pinned at the merge: TST came after the payload format was removed
}


def artifact(path: Path) -> ArtifactRef:
    return ArtifactRef(artifact_id=path.stem, sha256="a" * 64, size_bytes=20, pages=1)


@pytest.mark.parametrize(
    ("portal", "area", "jurisdiction", "klass"),
    [
        ("trf5-1g", "DIREITO ASSISTENCIAL", "PE / Petrolina", "PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL (436)"),
        (
            "trf1-1g",
            "DIREITO ASSISTENCIAL",
            "Seção Judiciária da Bahia",
            "PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL (436)",
        ),
        ("trf1-2g", "DIREITO DO CONSUMIDOR", "Tribunal Regional Federal da 1ª Região", "Agravo de Instrumento (202)"),
        ("tjba-1g", "DIREITO DO CONSUMIDOR", "SALVADOR", "Procedimento Comum Cível (7)"),
        ("tjba-2g", "DIREITO DO CONSUMIDOR", "Tribunal de Justiça", "Agravo de Instrumento (202)"),
    ],
)
def test_jsf_projection_matches_the_previous_plan(tmp_path, portal, area, jurisdiction, klass):
    request = copy.deepcopy(REQUEST)
    request["portal"] = portal
    request["processo"].update(materia=area, jurisdicao=jurisdiction, classe=klass)
    if portal != "trf5-1g":
        request["processo"].pop("prioridades")
        request["partes"] = request["partes"][:1]
        request["documentos"][1].pop("numero")
    if portal not in {"trf1-1g", "trf5-1g"}:
        request["partes"][0].pop("representantes")
        request["documentos"][1]["tipo"] = {
            "trf1-2g": "Carta de Concessão",
            "tjba-1g": "Procuração",
            "tjba-2g": "Documento de Comprovação",
        }[portal]
    if portal.endswith("-2g"):
        request["processo"]["processo_referencia"] = "0000000-00.2026.5.05.0000"
    request["documentos"].reverse()
    for item in request["documentos"]:
        path = tmp_path / item["arquivo"]
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"%PDF-1.4\n%fictitious\n")
    direct = plan_from_request(request, tmp_path, tenant="teste", resolve=artifact)
    assert [direct.fingerprint(phase) for phase in direct.phases] == JSF_FINGERPRINTS[portal]


@pytest.mark.parametrize("portal", sorted(kz_catalog.PORTALS))
def test_kz_projection_matches_the_previous_plan(tmp_path, portal):
    guide = kz_catalog.guide(portal)
    request = json.loads(guide.split("```json\n", 1)[1].split("```", 1)[0])
    for item in request["documentos"]:
        path = tmp_path / item["arquivo"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4\n%fictitious\n")
    direct = kz_plan_from_request(request, tmp_path, tenant="teste", resolve=artifact)
    assert direct
    # The labor tab came after the pins: without it, the plan is still the previous one.
    process = {key: value for key, value in direct.fields["processo"].items() if key not in LABOR_FIELDS}
    previous = replace(direct, fields={**direct.fields, "processo": process})
    routing = request["processo"]
    assert legacy_plan_hash(previous, routing["jurisdicao"], routing["classe"]) == KZ_HASHES[portal]


def test_offline_converter_preserves_jsf_plan_and_checkpoint(tmp_path):
    from jurisync.connectors.pje.filing.migrate import migrate
    from jurisync.core.errors import InputError

    request = copy.deepcopy(REQUEST)
    request["partes"] = request["partes"][:1]
    request["documentos"] = [{"principal": True, "arquivo": "peticao.pdf"}]
    legacy = {
        "portal": "trf5-1g",
        "classification": {
            "area": request["processo"]["materia"],
            "jurisdiction": request["processo"]["jurisdicao"],
            "judicialClass": request["processo"]["classe"],
        },
        "subject": {"search": "Assistencial", "code": "11946", "name": "Pessoa com Deficiência"},
        "characteristics": {
            "claimValue": "5.000,00",
            "legalAid": True,
            "injunction": False,
            "priority": "Pessoa com deficiência",
            "flags": {"processo.segredo_justica": False},
        },
        "authorCpf": "123.456.789-09",
        "author": {"name": "MARIA FICTÍCIA DE TESTE", "address": {"cep": "00000-000", "numero": "10"}},
        "attorney": {"name": "ADVOGADA FICTÍCIA", "cpf": "111.222.333-00", "oabNumber": "12345", "oabState": "PE"},
        "documents": {"main": {"path": "peticao.pdf"}},
    }
    (tmp_path / "payload.json").write_text(json.dumps(legacy), encoding="utf-8")
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text('{"draftId": "1000"}', encoding="utf-8")
    path = migrate(tmp_path)
    converted = json.loads(path.read_text(encoding="utf-8"))
    assert plan_from_request(converted, tmp_path, resolve=artifact) == plan_from_request(
        request, tmp_path, resolve=artifact
    )
    assert checkpoint.read_text(encoding="utf-8") == '{"draftId": "1000"}'
    with pytest.raises(InputError, match="já tem pedido.json"):
        migrate(tmp_path)


def test_offline_converter_preserves_kz_plan_and_legacy_digest(tmp_path):
    from jurisync.connectors.pje.filing.migrate import migrate

    legacy = {
        "portal": "trt5-1g",
        "jurisdicao": "Salvador",
        "classe": "ATOrd",
        "assuntos": ["14010"],
        "assuntoNomes": {"14010": "Indenização por Dano Moral"},
        "assuntoBuscas": {"14010": "dano"},
        "valorCausa": "10.000,00",
        "autor": {"polo": "ativo", "nome": "AUTORA FICTÍCIA", "cpf": "12345678909", "papel": "RECLAMANTE"},
        "autorJaCadastrado": True,
        "papelAtivo": "RECLAMANTE",
        "reu": {"polo": "passivo", "nome": "EMPRESA FICTÍCIA", "cnpj": "11222333000100"},
        "camposKz": {
            "processo": {
                "processo.estado": "BA",
                "processo.municipio": "Município Fictício",
                "parte.atividade_economica": "Atividade Fictícia",
            },
            "ativo": {},
            "passivo": {},
        },
        "documentos": {
            "principal": {"arquivo": "peticao.pdf", "titulo": "Petição Inicial"},
            "anexos": [{"arquivo": "procuracao.pdf", "tipo": "52", "titulo": "Procuração", "sigiloso": False}],
        },
    }
    request = {
        "portal": "trt5-1g",
        "processo": {
            "jurisdicao": "Salvador",
            "classe": "ATOrd",
            "assuntos": [{"codigo": "14010", "nome": "Indenização por Dano Moral", "busca": "dano"}],
            "valor_causa": "10.000,00",
            "estado": "BA",
            "municipio": "Município Fictício",
            "atividade_economica": "Atividade Fictícia",
        },
        "partes": [
            {
                "polo": "ativo",
                "papel": "RECLAMANTE",
                "tipo_pessoa": "Física",
                "nome": "AUTORA FICTÍCIA",
                "cpf": "12345678909",
            },
            {"polo": "passivo", "tipo_pessoa": "Jurídica", "nome": "EMPRESA FICTÍCIA", "cnpj": "11222333000100"},
        ],
        "documentos": [
            {"principal": True, "arquivo": "peticao.pdf", "descricao": "Petição Inicial"},
            {"arquivo": "procuracao.pdf", "tipo": "52", "descricao": "Procuração", "sigiloso": False},
        ],
    }
    (tmp_path / "payload.json").write_text(json.dumps(legacy), encoding="utf-8")
    destination = migrate(tmp_path)
    converted = json.loads(destination.read_text(encoding="utf-8"))
    direct = kz_plan_from_request(request, tmp_path, resolve=artifact)
    assert direct and kz_plan_from_request(converted, tmp_path, resolve=artifact) == direct


def test_offline_converter_refuses_a_field_without_mapping(tmp_path):
    from jurisync.connectors.pje.filing.migrate import migrate
    from jurisync.core.errors import InputError

    (tmp_path / "payload.json").write_text('{"portal": "trf5-1g", "campoObsoleto": true}', encoding="utf-8")
    with pytest.raises(InputError, match="sem mapeamento"):
        migrate(tmp_path)
    assert not (tmp_path / "pedido.json").exists()


def test_migrated_jsf_run_resumes_and_checks_status_without_local_sources(server, run_dir):
    from jurisync.connectors.pje.filing.migrate import migrate
    from jurisync.connectors.pje.filing.run import run_stage
    from tests.connectors.pje.conftest import legacy_run_payload

    options = {
        "request_path": str(run_dir / "pedido.json"),
        "checkpoint_path": str(run_dir / "checkpoint.json"),
        "session": server.session(),
    }
    prepared = run_stage("create-fill", **options)
    writes = server.writes()
    (run_dir / "pedido.json").unlink()
    (run_dir / "payload.json").write_text(json.dumps(legacy_run_payload(run_dir)), encoding="utf-8")
    migrate(run_dir)
    resume = run_stage("fill", **options)
    assert resume["draftId"] == prepared["draftId"] and server.writes() == writes
    for name in ("peticao.pdf", "laudo.pdf"):
        (run_dir.parent / name).unlink()
    status = run_stage("status-check", **options)
    assert status["conclusion"] == "verified" and server.writes() == writes
