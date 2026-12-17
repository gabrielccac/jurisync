"""The PJe (JSF) filing catalogs: built from each portal's observed controls, every control classified, guides current.

The observed files hold no value of any draft (only screens, controls, kinds, labels and short fixed option lists).
"""

import json
import re
from pathlib import Path

import pytest

from jurisync.connectors.pje.filing import catalog, generic, profiles, run
from jurisync.connectors.pje.filing.generic import request_problems
from jurisync.connectors.pje.filing.profiles import has_profile
from jurisync.core.errors import InputError, NotSupported
from jurisync.core.filing.catalog import CatalogField, PortalCatalog, render_guide
from jurisync.core.filing.request import check_request

GUIDES = Path(__file__).resolve().parents[3] / "docs" / "protocolo" / "guias"
PORTALS = catalog.catalog_portals()


def test_trf5_trf1_and_tjba_have_catalogs():
    assert {"trf5-1g", "trf5-tru", "trf1-1g", "tjba-1g", "tjba-2g", "trf1-2g", "tjdft-1g", "tjdft-2g"} <= set(PORTALS)


@pytest.mark.parametrize("portal", PORTALS)
def test_every_observed_control_is_a_field_or_ignored_and_never_two(portal):
    found, unclassified, ambiguous = catalog.classify(catalog.observed(portal)["controls"])
    assert unclassified == [] and ambiguous == []
    assert catalog.build_catalog(portal).fields


@pytest.mark.parametrize("portal", PORTALS)
def test_all_draft_tabs_and_poles_are_accounted_for(portal):
    controls = catalog.observed(portal)["controls"]
    found, _, _ = catalog.classify(controls)
    screens = {control["screen"] for group in found.values() for control in group}
    tabs = {"form", "assunto", "tabPartes", "processoPrioridadeProcesso", "novoAnexo", "informativo"}
    observed_tabs = {c["screen"][4:] for c in controls if c["screen"].startswith("tab:")}
    assert not observed_tabs - tabs
    # Informativo has only the deletion modal on these captures. TJMG also lacks the party panel.
    gaps = {"trf1-1g": {"informativo"}, "trf5-1g": {"informativo"}, "tjmg-pje-1g": {"tabPartes", "informativo"}}
    assert {tab for tab in tabs if f"tab:{tab}" not in screens} == gaps.get(portal, set())
    # These inventories did not open every pole. Count only actual controls, never inferred catalog fields.
    missing = {
        "tjdft-1g": {"passivo", "outros"},
        "tjdft-2g": {"outros"},
        "tjmg-pje-1g": {"outros"},
        "trf3-1g": {"passivo", "outros"},
        "trf5-tru": {"passivo", "outros"},
    }
    poles = {screen.split(":")[1] for screen in screens if screen.startswith("parte:")}
    assert {"ativo", "passivo", "outros"} - poles == missing.get(portal, set())


def test_a_new_control_in_the_portal_stops_the_catalog_until_it_is_classified():
    controls = [{"screen": "tab:processoPrioridadeProcesso", "control": "novoCampoDoTribunal", "kind": "radio"}]
    assert catalog.classify(controls)[1] == ["tab:processoPrioridadeProcesso#novoCampoDoTribunal"]


@pytest.mark.parametrize("portal", PORTALS)
def test_the_committed_guide_is_the_one_the_catalog_generates(portal):
    expected = render_guide(catalog.build_catalog(portal))
    assert (GUIDES / f"{portal}.md").read_text(encoding="utf-8") == expected, (
        "Regenerate the guide: render_guide(build_catalog(portal)) into docs/protocolo/guias/"
    )


def test_trf5_guide_points_to_the_complete_labels_for_dependent_classification():
    guide = render_guide(catalog.build_catalog("trf5-1g"))
    assert "`generic options` com `--materia`" in guide
    assert "`generic options` com `--materia` e `--jurisdicao`" in guide
    assert "trecho delimitado quando ele identifica uma única opção" in guide
    assert "rótulo completo de uma das opções, tal como aparece no portal" in guide


def test_trf5_guide_explains_how_to_confirm_subjects_and_representatives():
    guide = render_guide(catalog.build_catalog("trf5-1g"))
    assert "Em `processo.assuntos`, use `generic options --run DIR --assunto` para obter `codigo` e `nome`" in guide
    assert "Copie `codigo` e `nome` da consulta de assuntos. Nunca presuma o código CNJ." in guide
    assert "a parte marcada em cada ficha" in guide
    assert "readonly na aba de informações pessoais" in guide
    steps = guide.split("## Como montar o pedido", 1)[1].split("## Campos do portal", 1)[0]
    assert re.findall(r"^[1-4]\.", steps, re.M) == ["1.", "2.", "3.", "4."]
    assert 'options --portal trf5-1g --materia "DIREITO PREVIDENCIÁRIO" --jurisdicao "PE / Recife' in steps
    assert "pje_search_filing_subjects" in steps and "validate --request pedido.json" in steps
    assert "confere o CNPJ e o papel associados no polo correspondente" in guide


@pytest.mark.parametrize("portal", PORTALS)
def test_observed_files_carry_no_values(portal):
    text = (catalog.OBSERVED / f"{portal}.json").read_text(encoding="utf-8")
    assert not re.search(r"\d{7,}", text)
    for control in json.loads(text)["controls"]:
        assert set(control) <= {"screen", "control", "kind", "label", "required", "optionCount", "options"}
        assert control["control"] != "nomeParte" or "options" not in control


@pytest.mark.parametrize("portal", PORTALS)
def test_capture_covers_all_observed_matters_and_their_jurisdictions(portal):
    snapshot = catalog.observed(portal)["opcoes"]
    model = catalog.build_catalog(portal)
    matter = model.field("processo.materia")
    assert matter is not None
    assert set(snapshot["jurisdicoes_por_materia"]) == set(matter.options)
    for choices in snapshot["jurisdicoes_por_materia"].values():
        assert all(0 <= index < len(snapshot["listas_de_classes"]) for index in choices.values() if index is not None)
        if portal not in {"tjba-1g", "tjdft-1g", "tjdft-2g", "trf3-1g", "trf5-tru"}:
            assert None not in choices.values()
    if model.write_problem() is None:
        assert snapshot["tipos_de_documento"]
        if portal == "tjmg-pje-1g":
            assert model.field("processo.prioridades") is None
        else:
            assert snapshot["prioridades"]


def test_trf5_tru_capture_preserves_the_distinct_jurisdictions_and_main_document_labels():
    model = catalog.build_catalog("trf5-tru")
    classes = model.field("processo.classe")
    assert classes is not None and classes.observed_options is not None
    by_dependency = classes.observed_options.by_dependency
    assert "PRODUÇÃO ANTECIPADA DE PROVAS (15620)" in by_dependency[("DIREITO DO CONSUMIDOR", "TRF5")]
    assert "AGRAVO DE INSTRUMENTO EM RECURSO EXTRAORDINÁRIO (204)" in by_dependency[("DIREITO DO CONSUMIDOR", "TRU")]
    documents = model.field("documento.tipo")
    assert documents is not None and documents.observed_options is not None
    assert {"Petição inicial", "Petição Inicial"} <= set(documents.observed_options.by_dependency[()])


def test_tjdft_1g_capture_uses_the_forum_and_document_labels_of_the_instance():
    instance = "tjdft-1g"
    model = catalog.build_catalog(instance)
    matter, forum = catalog.observed(instance)["exemplo_classificacao"]
    classes = model.field("processo.classe")
    assert classes is not None and classes.observed_options is not None
    assert forum.startswith("Brasília - Fórum ")
    assert "PROCEDIMENTO COMUM CÍVEL (7)" in classes.observed_options.by_dependency[(matter, forum)]
    documents = model.field("documento.tipo")
    assert documents is not None and documents.observed_options is not None
    assert {"Petição Inicial", "Comprovante"} <= set(documents.observed_options.by_dependency[()])
    assert has_profile(instance)


def test_trf3_1g_captures_its_classification_and_refuses_unvalidated_health_fields():
    portal = "trf3-1g"
    model = catalog.build_catalog(portal)
    assert model.write_problem() is None and has_profile(portal)
    cpf = model.field("parte.cpf")
    assert cpf is not None and cpf.status == "preenche"
    classes = model.field("processo.classe")
    assert classes is not None and classes.observed_options is not None
    matter, jurisdiction = catalog.observed(portal)["exemplo_classificacao"]
    assert "PROCEDIMENTO COMUM CÍVEL (7)" in classes.observed_options.by_dependency[(matter, jurisdiction)]
    for key in ("pedido_medicamento", "doenca_grave"):
        field = model.field(f"processo.{key}")
        assert field is not None and field.status == "pendente"
        request = {"portal": portal, "processo": {key: True}, "partes": [{"polo": "ativo"}]}
        assert any(problem.startswith(f"processo.{key} ") for problem in check_request(model, request))


@pytest.mark.parametrize("portal", ["tjba-2g", "trf1-2g"])
def test_second_degree_classification_has_the_reference_and_typical_classes(portal):
    model = catalog.build_catalog(portal)
    assert all(
        field.status in ("preenche", "do portal", "bloqueado")
        for field in model.fields
        if field.id not in {"representante.tipo", "parte.orgao_publico_nome"}
    )
    lookup = model.field("parte.orgao_publico_nome")
    assert lookup is not None and lookup.status == ("parcial" if portal == "trf1-2g" else "preenche")
    reference = model.field("processo.processo_referencia")
    assert reference is not None and reference.status == "preenche" and not reference.required
    classes = model.field("processo.classe")
    assert classes is not None and classes.observed_options is not None
    matter, jurisdiction = catalog.observed(portal)["exemplo_classificacao"]
    offered = classes.observed_options.by_dependency[(matter, jurisdiction)]
    assert {"AGRAVO DE INSTRUMENTO (202)", "MANDADO DE SEGURANÇA CÍVEL (120)", "AÇÃO RESCISÓRIA (47)"} <= set(offered)
    assert has_profile(portal) == (model.write_status == "validada")


def test_what_differs_between_portals_comes_from_the_portal():
    trf1, trf5 = catalog.build_catalog("trf1-1g"), catalog.build_catalog("trf5-1g")
    assert trf1.field("processo.juizo_100_digital") is not None and trf5.field("processo.juizo_100_digital") is None
    assert "Ente ou autoridade" in trf5.field("parte.tipo_pessoa").options  # type: ignore[union-attr]
    assert "PERITO" in trf1.field("parte.papel_outros").options  # type: ignore[union-attr]
    reference = trf5.field("processo.processo_referencia")
    assert reference is not None and reference.status == "parcial" and not reference.required
    assert all(
        field.status in ("preenche", "do portal", "bloqueado")
        for model in (trf1, trf5)
        for field in model.fields
        if field.id != "representante.tipo" and field is not reference
    )


@pytest.mark.parametrize("portal", PORTALS)
def test_representative_types_without_live_write_and_readback_are_refused(portal):
    model = catalog.build_catalog(portal)
    field = model.field("representante.tipo")
    assert field is not None
    assert field.depends_on == ("processo.classe", "parte.polo")
    validated = {
        "trf1-1g": ("ADVOGADO",),
        "trf3-1g": ("CURADOR", "REPRESENTANTE", "TUTOR"),
        "trf5-1g": ("ADVOGADO", "CURADOR", "REPRESENTANTE", "TUTOR"),
    }.get(portal, ())
    assert field.status == ("parcial" if validated else "pendente")
    assert field.options == validated

    for kind in ("CURADOR", "PROCURADOR", "REPRESENTANTE", "TESTEMUNHA", "TUTOR", "ADVOGADO"):
        representative = {"tipo": kind, "cpf": "33344455500", "nome": "Representante Fictício"}
        request = {"portal": portal, "processo": {}, "partes": [{"polo": "ativo", "representantes": [representative]}]}
        if problem := model.write_problem():
            assert check_request(model, request) == [f"portal: {problem}"]
            continue
        problems = check_request(model, request)
        type_problems = [problem for problem in problems if problem.startswith("representante.tipo ")]
        if kind in validated:
            assert not type_problems
            assert not any(problem.startswith("representante.cpf ") for problem in problems)
        else:
            assert len(type_problems) == 1
            reason = "preenchimento validado" if validated else "ainda não validou"
            assert reason in type_problems[0]


def test_tjba_observations_classify_the_fields_without_overriding_the_portal_guard(monkeypatch):
    portal = "tjba-1g"
    model = catalog.build_catalog(portal)
    conflict = model.field("processo.conflito_competencia")
    assert conflict is not None and conflict.status == "preenche"
    assert "Relações de Consumo" in conflict.options
    assert model.write_status == "validada"
    assert model.coverage()["preenche"] > 0
    assert not model.coverage().get("bloqueado")
    assert has_profile(portal)
    unvalidated = model.model_copy(update={"write_status": "não validada"})
    monkeypatch.setattr(generic, "catalog_of", lambda _portal: unvalidated)
    monkeypatch.setattr(profiles, "build_catalog", lambda _portal: unvalidated)
    assert not has_profile(portal)
    guide = render_guide(unvalidated)
    assert "Escrita não validada para tjba-1g" in guide.splitlines()[2]
    assert 'options --portal tjba-1g --materia "DIREITO DO CONSUMIDOR" --jurisdicao "SALVADOR"' in guide
    assert "Como montar o pedido" not in guide
    problems = request_problems(
        {"portal": portal, "processo": {"justica_gratuita": True}, "partes": [{"polo": "ativo"}]}
    )
    assert problems == [f"portal: {unvalidated.write_problem()}"]
    with pytest.raises(InputError, match="Escrita não validada"):
        run._request_portal({"portal": portal})
    with pytest.raises(NotSupported, match="Escrita não validada"):
        run.flow_portal(portal)


def test_tjba_salvador_classes_depend_on_the_observed_matter():
    jurisdiction_groups = catalog.observed("tjba-1g")["opcoes"]["jurisdicoes_por_materia"]
    for matter, groups in jurisdiction_groups.items():
        assert {jurisdiction for jurisdiction, group in groups.items() if group is not None} == {
            jurisdiction for jurisdiction in groups if matter == "DIREITO DO CONSUMIDOR" or jurisdiction == "SALVADOR"
        }
    classification = catalog.build_catalog("tjba-1g").field("processo.classe")
    assert classification is not None and classification.observed_options is not None
    options = classification.observed_options.by_dependency
    civil_small_claims = "PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL (436)"
    assert civil_small_claims in options[("DIREITO DA CRIANÇA E DO ADOLESCENTE", "SALVADOR")]
    assert civil_small_claims not in options[("DIREITO DO CONSUMIDOR", "SALVADOR")]


def test_a_choice_needs_its_options_and_a_partial_field_says_what_it_covers():
    with pytest.raises(ValueError):
        CatalogField(id="processo.x", scope="processo", label="X", kind="choice", status="pendente")
    with pytest.raises(ValueError):
        CatalogField(id="processo.x", scope="processo", label="X", kind="text", status="parcial")


def test_the_guide_lists_every_field_with_its_status():
    field = CatalogField(id="processo.valor_causa", scope="processo", label="Valor", kind="money", status="preenche")
    guide = render_guide(PortalCatalog(portal="x-1g", family="f", source="s", fields=(field,)))
    assert "`processo.valor_causa`" in guide and "preenche e confere" in guide
    with pytest.raises(ValueError):
        PortalCatalog(portal="x-1g", family="f", source="s", fields=(field, field))
