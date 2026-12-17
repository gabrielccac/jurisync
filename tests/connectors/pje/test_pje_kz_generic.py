"""Pedido genérico, opções e releituras do PJe-JT contra a API fictícia."""

import json
import re
from pathlib import Path

import pytest

from jurisync.connectors.pje.kz_filing import catalog, run
from jurisync.connectors.pje.kz_filing.adapter import KzFilingAdapter
from jurisync.connectors.pje.kz_filing.api import KzFilingApi
from jurisync.connectors.pje.kz_filing.paths import LABOR_FIELDS, PathFields
from jurisync.connectors.pje.kz_filing.projection import plan_from_request
from jurisync.core.errors import InputError
from jurisync.core.filing import ArtifactRef, FilingNeedsHuman, FilingRequestSnapshot
from tests.connectors.pje.filing_support import pdf
from tests.connectors.pje.kz_filing_fake import (
    ADDRESS,
    AUTHOR,
    AUTHORITY,
    CLASSES,
    DEFENDANT,
    DRAFT_ID,
    JURISDICTIONS,
    LAWYER,
    FakeKz,
    Response,
)

PORTALS = ("trt1-1g", "trt5-1g", "trt10-1g", "trt20-1g")
TRT5_SECOND_DEGREE = "trt5-2g"
SECOND_DEGREE_PORTALS = (TRT5_SECOND_DEGREE, "tst", "trt1-2g", "trt10-2g", "trt20-2g")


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
            "estado": "BA",
            "municipio": "Município Fictício",
            "atividade_economica": "Atividade Fictícia",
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


@pytest.mark.parametrize("portal", (*PORTALS, *SECOND_DEGREE_PORTALS))
def test_inventory_only_contains_classified_controls_and_public_metadata(monkeypatch, portal):
    inventory = catalog.observed(portal)
    for filename in inventory.get("bundle", ()):
        assert re.fullmatch(r"(?:main|\d{4})\.[0-9a-f]{16}\.js", filename)
    inventory_data = json.dumps({key: value for key, value in inventory.items() if key != "bundle"})
    assert not re.search(r"\d{7,}", re.sub(r"\b\d{7}-00\.\d{4}\.5\.\d{2}\.\d{4}\b", "CNJ fictício", inventory_data))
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
    classification = catalog.build_catalog(portal)
    field_ids = (
        catalog.FIELD_IDS | catalog.SECOND_DEGREE_FIELDS if portal in SECOND_DEGREE_PORTALS else catalog.FIELD_IDS
    )
    assert set(field_ids.values()) | {"processo.cadastrar_autor"} == {field.id for field in classification.fields}
    assert classification.write_status == "validada"
    assert all(
        field.notes and field.status in {"preenche", "do portal", "bloqueado"} for field in classification.fields
    )
    controls = inventory["controls"]
    controls.append({**controls[0], "control": "campoNovo"})
    monkeypatch.setattr(catalog, "observed", lambda _: inventory)
    with pytest.raises(ValueError, match="divergem"):
        catalog.build_catalog(portal)


@pytest.mark.parametrize("portal", (*PORTALS, *SECOND_DEGREE_PORTALS))
def test_committed_guide_is_generated_and_its_example_validates(portal):
    guide_path = Path(__file__).resolve().parents[3] / "docs" / "protocolo" / "guias" / f"{portal}.md"
    guide = guide_path.read_text(encoding="utf-8")
    assert guide == catalog.guide(portal)
    assert f"kz_filing options --portal {portal}" in guide
    request = json.loads(guide.split("```json\n", 1)[1].split("```", 1)[0])
    assert request["portal"] == portal
    assert request["processo"]["jurisdicao"] == catalog.observed(portal)["capital"]
    plan_from_request(request)


@pytest.mark.parametrize("portal", SECOND_DEGREE_PORTALS)
def test_second_degree_requires_observed_write_validation(monkeypatch, portal):
    inventory = catalog.observed(portal)
    del inventory["estado_da_escrita"]
    monkeypatch.setattr(catalog, "observed", lambda _: inventory)
    with pytest.raises(InputError, match="Escrita não validada"):
        plan_from_request({"portal": portal, **inventory["exemplo"]})


def test_tst_initial_classes_depend_on_jurisdiction():
    domains = catalog.observed("tst")["dominios"]
    jurisdictions = {row["descricao"]: row["id"] for row in domains["jurisdicoes"]}
    court = jurisdictions["Tribunal Superior do Trabalho"]
    council = jurisdictions["Conselho Superior da Justiça do Trabalho"]
    classes = {(row["jurisdicao"], row["sigla"]): row for row in domains["classes"]}
    assert len(classes) == len(domains["classes"]) == 39
    assert classes[court, "MSCiv"]["podeIncluirAutoridade"] is True
    assert classes[court, "AR"]["requerProcessoReferenciaCodigo"] == "FC"
    assert classes[court, "PetCiv"]["requerProcessoReferenciaCodigo"] == "NE"
    assert classes[court, "SSCiv"]["requerProcessoReferenciaCodigo"] == "OB"
    assert classes[council, "CorPar"]["requerProcessoReferenciaCodigo"] == "FC"
    assert (court, "CorPar") not in classes
    statuses = {field.id: field.status for field in catalog.build_catalog("tst").fields}
    assert statuses["processo.orgao_julgador"] == "do portal"
    assert statuses["processo.processos_associados"] == "bloqueado"
    assert statuses["processo.processo_referencia"] == statuses["parte.autoridade"] == "preenche"


@pytest.mark.parametrize(("act", "code"), [(None, "J"), ("Administrativo", "A")])
@pytest.mark.parametrize("key", SECOND_DEGREE_PORTALS)
def test_second_degree_mandamus_checks_reference_act_and_authority(files, monkeypatch, act, code, key):
    inventory = catalog.observed(key)
    data = {"portal": key, **inventory["exemplo"]}
    mandamus = next(row for row in inventory["dominios"]["classes"] if row["sigla"] == "MSCiv")
    poles = mandamus["polos"]
    data["processo"]["assuntos"] = request()["processo"]["assuntos"][:1]
    data["processo"]["atividade_economica"] = "Atividade Fictícia"
    if act is None:
        data["processo"].pop("tipo_ato")
    else:
        data["processo"]["tipo_ato"] = act
    data["partes"][0].update(nome=AUTHOR["nome"], cpf=AUTHOR["cpf"])
    data["partes"][1].update(nome=AUTHORITY["nome"], autoridade=AUTHORITY["nome"])
    data["documentos"][1].update(arquivo="procuracao.pdf", tipo="Procuração")
    monkeypatch.setitem(JURISDICTIONS[0], "descricao", inventory["capital"])
    monkeypatch.setattr(
        "tests.connectors.pje.kz_filing_fake.CLASSES",
        [
            *CLASSES,
            {
                "id": 105,
                "codigo": "120",
                "descricao": "Mandado de Segurança Cível",
                "requerProcessoReferenciaCodigo": mandamus["requerProcessoReferenciaCodigo"],
                "podeIncluirAutoridade": mandamus["podeIncluirAutoridade"],
            },
        ],
    )
    portal = FakeKz(auto_lawyer=True)
    original_get = portal.get

    def get(path, params):
        if path == "/dominio/classesjudiciais/105/tipospartedospolos":
            return Response(
                200,
                {
                    "idTipoPartePoloAtivo": poles["ativo"]["id"],
                    "idTipoPartePoloPassivo": poles["passivo"]["id"],
                    "descricaoTipoPartePoloAtivo": poles["ativo"]["descricao"],
                    "descricaoTipoPartePoloPassivo": poles["passivo"]["descricao"],
                },
            )
        if path == "/pessoas/autoridades":
            assert params["judicial"] == str(code == "J").lower()
        return original_get(path, params)

    monkeypatch.setattr(portal, "get", get)

    def login(portal_key):
        assert portal_key == key
        return portal.session()

    result = run.run_stage("create-fill", args("create-fill", data, files), login=login)
    assert not result["problems"] and result["checks"]["passivo.parte.autoridade"]
    assert all(result["checks"][field] for field in LABOR_FIELDS)
    options = run.options(key, inventory["capital"], "105", None, login=login)
    assert {row["id"]: row["requerProcessoReferenciaCodigo"] for row in options["classes"]}[105] == "FC"
    assert options["tiposAto"] == ["Judicial", "Administrativo"]
    writes = portal.writes()
    assert all("/processos" in path and not {"assinatura", "protocolo"} & set(path.split("/")) for _, path in writes)
    process = portal.drafts[DRAFT_ID]["process"]
    assert process["mandadoSeguranca"] == {"tipoAto": code}
    assert process["numeroProcessoReferencia"] == data["processo"]["processo_referencia"]
    del process["mandadoSeguranca"], process["numeroProcessoReferencia"]
    reread = run.run_stage("verify", args("verify", data, files), login=login)
    assert set(reread["problems"]) == {"processo.processo_referencia", "processo.tipo_ato"}
    assert portal.writes() == writes


def test_trt20_cumsen_checks_reference_and_uses_attachment_types_from_its_draft(files, monkeypatch):
    key = "trt20-1g"
    data = request()
    data["portal"] = key
    data["processo"]["classe"] = "CumSen"
    data["partes"][0].pop("endereco")
    data["partes"][0]["papel"] = "EXEQUENTE"
    data["partes"][1]["papel"] = "EXECUTADO"
    attachment_type = {"id": 115, "nomeTipoProcessoDocumento": "Documento Diverso"}
    data["documentos"][1]["tipo"] = attachment_type["nomeTipoProcessoDocumento"]
    monkeypatch.setattr(
        "tests.connectors.pje.kz_filing_fake.CLASSES",
        [{"id": 86, "codigo": "156", "sigla": "CumSen", "requerProcessoReferenciaCodigo": "OB"}],
    )
    portal = FakeKz(auto_lawyer=True)
    original_get = portal.get
    minuta = f"/processos/id/{DRAFT_ID}/documentos/minuta/U/parametros"

    def get(path, params):
        if path == "/dominio/classesjudiciais/86/tipospartedospolos":
            return Response(
                200,
                {
                    "idTipoPartePoloAtivo": 2,
                    "idTipoPartePoloPassivo": 3,
                    "descricaoTipoPartePoloAtivo": "EXEQUENTE",
                    "descricaoTipoPartePoloPassivo": "EXECUTADO",
                },
            )
        if path == minuta:
            return Response(
                200,
                {
                    "estruturasDocumento": [{"id": 82, "titulo": "Anexar Documentos"}],
                    "tiposDocumentoProcessoRecurso": [{"tipo": attachment_type, "documentoAnexo": True}],
                },
            )
        return original_get(path, params)

    monkeypatch.setattr(portal, "get", get)

    def login(portal_key):
        assert portal_key == key
        return portal.session()

    options = run.options(key, "Salvador", "CumSen", None, login=login)
    assert options["classes"][0]["requerProcessoReferenciaCodigo"] == "OB"
    with pytest.raises(InputError, match="exige um processo de referência"):
        run.run_stage("create-fill", args("create-fill", data, files), login=login)
    assert not portal.writes()

    reference = "0000001-00.2026.5.20.0001"
    data["processo"]["processo_referencia"] = reference
    # The checkpoint pins the first request even when validation stops before creation.
    (files / "run" / "checkpoint.json").unlink()
    run.run_stage("create-fill", args("create-fill", data, files), login=login)
    assert portal.drafts[DRAFT_ID]["process"]["numeroProcessoReferencia"] == reference
    options = run.options(key, None, None, None, draft_id=str(DRAFT_ID), login=login)
    assert options["tiposAnexo"] == [{"id": attachment_type["id"], "nome": data["documentos"][1]["tipo"]}]
    result = run.run_stage("verify", args("verify", data, files), login=login)
    assert result["checks"]["processo.processo_referencia"] and result["checks"]["anexos"]
    assert result["counts"]["anexos"] == 1 and not result["problems"]


def test_validate_refuses_unsupported_fields_without_logging_in(files):
    data = request()
    data["processo"]["competencia"] = "Competência fictícia"
    data["partes"][0]["situacao_cpf"] = "Regular"
    data["partes"][0]["sexo"] = "Feminino"
    with pytest.raises(InputError, match=r"processo.competencia.*bloqueado.*parte.situacao_cpf.*do portal.*parte.sexo"):
        run.run_stage("validate", args("validate", data, files), login=lambda _: pytest.fail("validate fez login"))


@pytest.mark.parametrize("key", PORTALS)
def test_generic_fill_verify_and_live_options_through_fake(files, monkeypatch, key):
    data = request()
    jurisdiction = catalog.observed(key)["capital"]
    data["portal"] = key
    data["processo"]["jurisdicao"] = jurisdiction
    monkeypatch.setitem(JURISDICTIONS[0], "descricao", jurisdiction)
    portal = FakeKz(auto_lawyer=True)

    def login(chosen):
        assert chosen == key
        return portal.session()

    assert run.run_stage("validate", args("validate", data, files), login=login)["ok"]
    assert portal.calls == []
    result = run.run_stage("create-fill", args("create-fill", data, files), login=login)
    assert all(result["checks"].values()) and result["draftId"] == str(DRAFT_ID)
    assert all(result["checks"][field] for field in LABOR_FIELDS)
    writes = portal.writes()
    assert not any("assinatura" in path or "protocolo" in path for _, path in writes)
    assert not any("/pessoas/" in path or "porParteAdvogados" in path for _, path in writes)
    options = run.parser().parse_args(
        ["options", "--run", str(files / "run"), "--jurisdicao", jurisdiction, "--classe", "ATOrd", "--assunto", "dano"]
    )
    opts = run.run_stage("options", options, login=login)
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
        "ativo.parte.endereco.cep",
        "ativo.parte.endereco.numero",
        "ativo.parte.endereco.complemento",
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


def test_path_fields_merge_only_changes_and_reread_after_resume(files):
    data = request()
    author = data["partes"][0]
    author.pop("representantes")
    author.update(
        nome_social="Nome Social Fictício",
        estado_civil="Solteiro",
        motivo_alteracao_cadastral="Motivo fictício para atualizar o cadastro.",
        contato={"celular_mensagens": False},
        documento_identificacao={
            "tipo": "RG",
            "numero": "00000",
            "orgao_expedidor": "Órgão Fictício",
            "uf": "BA",
            "data_expedicao": "2000-01-01",
            "falso": False,
        },
        outro_nome={"nome": "Outro Nome Fictício"},
    )
    author["endereco"]["correspondencia"] = False
    data["documentos"][1]["sigiloso"] = True
    data["processo"]["processo_referencia"] = "0000000-00.2026.5.05.0000"
    portal = FakeKz(user=AUTHOR["id"])
    portal.people[AUTHOR["id"]].update({"podeUsarCelularParaMensagem": False, "dadoNaoSolicitado": "valor fictício"})
    create = args("create-fill", data, files)
    result = run.run_stage("create-fill", create, login=lambda _: portal.session())
    writes = portal.writes()
    assert all(result["checks"].values())
    assert set(result["camposCadastroAlterados"]) == {
        "parte.nome_social",
        "parte.estado_civil",
        "parte.endereco.correspondencia",
        "parte.documento_identificacao.tipo",
        "parte.documento_identificacao.numero",
        "parte.documento_identificacao.orgao_expedidor",
        "parte.documento_identificacao.uf",
        "parte.documento_identificacao.data_expedicao",
        "parte.documento_identificacao.falso",
        "parte.outro_nome.nome",
    }
    assert sum(method == "PUT" and "/pessoas/fisicas/" in path for method, path in writes) == 1
    assert portal.people[AUTHOR["id"]]["dadoNaoSolicitado"] == "valor fictício"
    assert (
        run.run_stage("create-fill", create, login=lambda _: portal.session())["camposCadastroAlterados"]
        == (result["camposCadastroAlterados"])
    )
    portal.people[AUTHOR["id"]]["nomeSocial"] = "Outro valor fictício"
    report = run.run_stage("verify", args("verify", data, files), login=lambda _: portal.session())
    assert report["problems"] == ["ativo.parte.nome_social"]
    assert report["camposCadastroAlterados"] == result["camposCadastroAlterados"]
    assert portal.writes() == writes


def test_labor_tab_is_written_and_reread(files):
    portal = FakeKz()
    result = run.run_stage("create-fill", args("create-fill", request(), files), login=lambda _: portal.session())
    saved = portal.drafts[DRAFT_ID]["process"]["processoJT"]
    assert saved["municipio"] == {"id": 37, "nome": "Município Fictício", "idEstado": 29}
    assert saved["atividade"]["id"] == 9 and "filhos" not in saved["atividade"]
    assert all(result["checks"][field] for field in LABOR_FIELDS)
    saved["municipio"] = None
    report = run.run_stage("verify", args("verify", request(), files), login=lambda _: portal.session())
    assert report["problems"] == ["processo.estado", "processo.municipio"]


def test_labor_tab_is_checked_on_the_reread_when_the_portal_drops_it(files):
    portal = FakeKz(drops_labor_tab=True)
    with pytest.raises(FilingNeedsHuman, match="processo.municipio"):
        run.run_stage("create-fill", args("create-fill", request(), files), login=lambda _: portal.session())


@pytest.mark.parametrize("key", sorted(catalog.PORTALS))
@pytest.mark.parametrize("field", ("processo.estado", "processo.municipio", "processo.atividade_economica"))
def test_labor_tab_is_required_before_any_login(files, field, key):
    data = catalog.observed(key).get("exemplo", request())
    data["portal"] = key
    del data["processo"][field.removeprefix("processo.")]
    with pytest.raises(InputError, match=field):
        run.run_stage("create-fill", args("create-fill", data, files), login=lambda _: pytest.fail("fez login"))


@pytest.mark.parametrize(
    ("field", "value"),
    [("estado", "XX"), ("municipio", "Outro Município"), ("atividade_economica", "Grupo Fictício")],
)
def test_labor_tab_with_an_unknown_option_creates_no_draft(files, field, value):
    data, portal = request(), FakeKz()
    data["processo"][field] = value
    with pytest.raises(InputError, match=f"processo.{field}"):
        run.run_stage("create-fill", args("create-fill", data, files), login=lambda _: portal.session())
    assert portal.writes() == []


def test_labor_tab_labels_are_the_ones_the_screen_offers():
    fields = PathFields(KzFilingApi(FakeKz().session(), "trt5-1g"))
    assert fields.labels("processo.estado") == ["BA"]
    assert fields.labels("processo.municipio", ("BA",)) == ["Município Fictício"]
    labels = fields.labels("processo.atividade_economica")
    assert labels == ["Atividade Fictícia", "Grupo Fictício > Repetida", "Outro Grupo > Repetida"]
    assert fields.expected("processo.atividade_economica", labels[2], {})["id"] == 14
    with pytest.raises(InputError, match="ambígua"):
        fields.expected("processo.atividade_economica", "Repetida", {})
    with pytest.raises(InputError, match="processo.estado"):
        fields.labels("processo.municipio")


def test_a_draft_prepared_before_the_labor_tab_can_still_be_deleted(files):
    portal = FakeKz()
    run.run_stage("create-fill", args("create-fill", request(), files), login=lambda _: portal.session())
    old = request()
    for field in LABOR_FIELDS:
        del old["processo"][field.removeprefix("processo.")]
    refs = tuple(ArtifactRef(artifact_id=key * 32, sha256=key * 64, size_bytes=10, pages=1) for key in "ab")
    spec = FilingRequestSnapshot(tenant="teste", user="teste", court="TRT5", request=old, artifacts=refs)
    KzFilingAdapter(KzFilingApi(portal.session(), "trt5-1g")).delete_remote_draft(spec, str(DRAFT_ID))
    assert DRAFT_ID not in portal.drafts


def test_registration_reason_depends_on_actual_change(files):
    data = request()
    author = data["partes"][0]
    author.pop("representantes")
    portal = FakeKz(user=AUTHOR["id"])
    portal.people[AUTHOR["id"]]["nomeSocial"] = "Nome Social Fictício"
    author["nome_social"] = "Novo Nome Fictício"
    with pytest.raises(InputError, match="parte.motivo_alteracao_cadastral"):
        run.run_stage("create-fill", args("create-fill", data, files), login=lambda _: portal.session())
    assert not portal.writes()
    author["nome_social"] = "Nome Social Fictício"
    retry = args("create-fill", data, files)
    retry.run_dir = str(files / "run-igual")
    result = run.run_stage("create-fill", retry, login=lambda _: portal.session())
    assert result["checks"]["ativo.parte.nome_social"]
    assert not result["camposCadastroAlterados"]
    assert not any("/pessoas/" in path for _, path in portal.writes())


def test_priority_beneficiary_and_disability_dependencies(files):
    data = request()
    process = data["processo"]
    portal = FakeKz(
        priorities=[
            {"id": 10, "codigo": "P04", "descricao": "Pessoa com Deficiência", "tipoPessoaPermitido": "F"},
            {"id": 11, "codigo": "P07", "descricao": "Recuperação de Teste", "tipoPessoaPermitido": "J"},
        ]
    )
    process["prioridades"] = ["Pessoa com Deficiência"]
    with pytest.raises(InputError, match="processo.prioridade_deficiencias"):
        run.run_stage("create-fill", args("create-fill", data, files), login=lambda _: portal.session())
    assert not portal.writes()
    process["prioridade_deficiencias"] = ["V"]
    data["partes"][0]["motivo_alteracao_cadastral"] = "Motivo cadastral fictício"
    retry = args("create-fill", data, files)
    retry.run_dir = str(files / "run-deficiencia")
    result = run.run_stage("create-fill", retry, login=lambda _: portal.session())
    assert result["checks"]["processo.prioridade_deficiencias"]
    assert result["camposCadastroAlterados"] == ["processo.prioridade_deficiencias"]
    assert portal.disabilities[AUTHOR["id"]] == ["V"]


def test_third_party_uses_portal_role_domain_and_is_reread(files):
    data = request()
    data["partes"].append(
        {
            "polo": "outros",
            "papel": "TERCEIRO FICTÍCIO",
            "tipo_pessoa": "Física",
            "cpf": AUTHOR["cpf"],
            "nome": AUTHOR["nome"],
            "endereco": {"desconhecido": True},
        }
    )
    portal = FakeKz()
    result = run.run_stage("create-fill", args("create-fill", data, files), login=lambda _: portal.session())
    assert result["checks"]["parte-01.parte"]
    assert result["checks"]["parte-01.parte.endereco.desconhecido"]
    assert portal.drafts[DRAFT_ID]["parties"]["OUTROS"][0]["idTipoParte"] == 49


def test_passport_and_public_entity_selectors_confirm_party_ids(files):
    data = request()
    author, defendant = data["partes"]
    author.pop("cpf")
    author.update(brasileiro=False, passaporte="INV000", pais_passaporte="Brasil")
    defendant.update(esfera_governamental="F", tipo_entidade="A")
    portal = FakeKz()
    result = run.run_stage("create-fill", args("create-fill", data, files), login=lambda _: portal.session())
    assert result["checks"]["ativo.parte.passaporte"]
    assert result["checks"]["ativo.parte.pais_passaporte"]
    assert result["checks"]["passivo.parte.tipo_entidade"]
    assert result["checks"]["passivo.parte.esfera_governamental"]
    assert not any("/pessoas/" in path for _, path in portal.writes())


def test_html_minute_is_stored_and_its_contents_are_reread(files):
    data = request()
    data["documentos"][0] = {
        "principal": True,
        "formato_principal": "Editor HTML",
        "texto_editor": "Texto fictício\nUma segunda linha & detalhes",
    }
    portal = FakeKz()
    result = run.run_stage("create-fill", args("create-fill", data, files), login=lambda _: portal.session())
    assert result["checks"]["documento.texto_editor"]
    stored = portal.drafts[DRAFT_ID]["html"]
    assert stored["topicos"][0]["conteudo"] == "<p>Texto fictício</p><p>Uma segunda linha &amp; detalhes</p>"
    stored["topicos"][0]["conteudo"] = "<p>Alteração fictícia</p>"
    report = run.run_stage("verify", args("verify", data, files), login=lambda _: portal.session())
    assert report["problems"] == ["documento.texto_editor"]


def test_registration_without_tax_document_and_authority_are_reread(files):
    data = request()
    data["processo"].pop("prioridades")
    author, defendant = data["partes"]
    author.pop("cpf")
    author.pop("endereco")
    author.update(sem_cpf=True, nome="Autora Sem CPF Fictícia", nome_no_processo="Autora Sem CPF Fictícia")
    defendant.pop("cnpj")
    defendant.update(
        sem_cnpj=True,
        nome="Ré Sem CNPJ Fictícia",
        data_abertura_sem_cnpj="2000-01-01",
        documento_identificacao={
            "outro": True,
            "tipo": "RG",
            "numero": "INV000",
            "nome": "Ré Sem CNPJ Fictícia",
            "data_expedicao": "2020-01-01",
        },
    )
    data["partes"].append(
        {
            "polo": "outros",
            "papel": "TERCEIRO FICTÍCIO",
            "nome": AUTHORITY["nome"],
            "autoridade": AUTHORITY["nome"],
        }
    )
    portal = FakeKz()
    create = args("create-fill", data, files)
    report = run.run_stage("create-fill", create, login=lambda _: portal.session())
    assert report["problems"] == []
    assert report["checks"]["ativo.parte.sem_cpf"]
    assert report["checks"]["ativo.parte.nome_no_processo"]
    assert report["checks"]["passivo.parte.sem_cnpj"]
    assert report["checks"]["passivo.parte.data_abertura_sem_cnpj"]
    assert report["checks"]["passivo.parte.documento_identificacao.nome"]
    assert report["checks"]["passivo.parte.documento_identificacao.outro"]
    assert report["checks"]["parte-01.parte.autoridade"]
    writes = portal.writes()
    run.run_stage("create-fill", create, login=lambda _: portal.session())
    assert portal.writes() == writes


def test_advogados_are_selected_and_reread_in_each_requested_pole(files):
    data = request()
    portal = FakeKz()
    other = {
        "id": 778,
        "nome": "Outro Advogado Fictício",
        "cpf": "99999999900",
        "numeroOab": "0001",
        "ufOab": {"sigla": "BA"},
    }
    portal.lawyers[other["id"]] = other
    data["partes"][1]["representantes"] = [
        {"tipo": "ADVOGADO", "nome": other["nome"], "cpf": other["cpf"], "oab_numero": "0001", "oab_uf": "BA"}
    ]
    result = run.run_stage("create-fill", args("create-fill", data, files), login=lambda _: portal.session())
    assert result["checks"]["advogado"] and result["checks"]["passivo.advogado"]
    passive = portal.drafts[DRAFT_ID]["parties"]["PASSIVO"][0]
    assert [row["idPessoa"] for row in passive["representantes"]] == [other["id"]]


@pytest.mark.parametrize("amount", ["0,99", "10.000,01", "10.000.000.000,00"])
def test_claim_outside_class_or_database_limits_never_creates_a_draft(files, monkeypatch, amount):
    data, portal = request(), FakeKz()
    data["processo"]["valor_causa"] = amount
    data["processo"]["classe"] = CLASSES[1]["descricao"]
    for key, value in {"controlaValorCausa": True, "pisoValorCausa": 1, "tetoValorCausa": 10000}.items():
        monkeypatch.setitem(CLASSES[1], key, value)
    with pytest.raises(InputError, match="processo.valor_causa"):
        run.run_stage("create-fill", args("create-fill", data, files), login=lambda _: portal.session())
    assert not portal.writes()


@pytest.mark.parametrize(
    "missing", [("emails",), ("dddCelular",), ("numeroCelular",), ("emails", "dddCelular", "numeroCelular")]
)
def test_digital_court_checks_missing_lawyer_contacts_on_reread(files, missing):
    portal = FakeKz()
    run.run_stage("create-fill", args("create-fill", request(), files), login=lambda _: portal.session())
    lawyer = portal.drafts[DRAFT_ID]["parties"]["ATIVO"][0]["representantes"][0]
    for key in missing:
        del lawyer[key]
    report = run.run_stage("verify", args("verify", request(), files), login=lambda _: portal.session())
    assert report["problems"] == ["advogado.email_e_celular"]


@pytest.mark.parametrize("missing", ["nome", "data_expedicao"])
def test_alternate_document_requires_name_and_issue_date_before_login(files, missing):
    data = request()
    party = data["partes"][1]
    party.pop("cnpj")
    party.update(
        sem_cnpj=True,
        data_abertura_sem_cnpj="2000-01-01",
        documento_identificacao={
            "outro": True,
            "tipo": "RG",
            "numero": "INV000",
            "nome": party["nome"],
            "data_expedicao": "2020-01-01",
        },
    )
    del party["documento_identificacao"][missing]
    with pytest.raises(InputError, match=f"parte.documento_identificacao.{missing}"):
        run.run_stage("create-fill", args("create-fill", data, files), login=lambda _: pytest.fail("fez login"))


@pytest.mark.parametrize(
    ("path", "field"),
    [
        ("/escritoriosadvocacia/responsaveis/enderecos", "advogado.endereco"),
        ("/dominio/competencias", "processo.competencia"),
    ],
)
def test_missing_portal_requirement_prevents_ready(files, monkeypatch, path, field):
    portal = FakeKz()
    original = portal.get
    monkeypatch.setattr(portal, "get", lambda url, params: Response(200, []) if url == path else original(url, params))
    with pytest.raises(FilingNeedsHuman, match=field):
        run.run_stage("create-fill", args("create-fill", request(), files), login=lambda _: portal.session())


@pytest.mark.parametrize("public", [True, False])
def test_ordinary_claim_limits_depend_on_actual_public_entity(files, monkeypatch, public):
    portal = FakeKz()
    original = portal.get
    monkeypatch.setitem(CLASSES[0], "controlaValorCausa", True)
    monkeypatch.setitem(CLASSES[0], "pisoValorCausa", 20000)
    monkeypatch.setattr(
        portal,
        "get",
        lambda url, params: (
            Response(200, public) if url.endswith("/partes/possuientespublicos") else original(url, params)
        ),
    )
    create = args("create-fill", request(), files)
    if public:
        assert not run.run_stage("create-fill", create, login=lambda _: portal.session())["problems"]
    else:
        with pytest.raises(InputError, match="processo.valor_causa"):
            run.run_stage("create-fill", create, login=lambda _: portal.session())
