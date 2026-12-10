"""The PJe (JSF) filing catalogs: built from each portal's observed controls, every control classified, guides current.

The observed files hold no value of any draft (only screens, controls, kinds, labels and short fixed option lists).
"""

import json
import re
from pathlib import Path

import pytest

from jurisync.connectors.pje.filing import catalog
from jurisync.core.filing.catalog import CatalogField, PortalCatalog, render_guide

GUIDES = Path(__file__).resolve().parents[3] / "docs" / "protocolo" / "guias"
PORTALS = catalog.catalog_portals()


def test_trf5_and_trf1_have_catalogs():
    assert {"trf5-1g", "trf1-1g"} <= set(PORTALS)


@pytest.mark.parametrize("portal", PORTALS)
def test_every_observed_control_is_a_field_or_ignored_and_never_two(portal):
    found, unclassified, ambiguous = catalog.classify(catalog.observed(portal)["controls"])
    assert unclassified == [] and ambiguous == []
    assert catalog.build_catalog(portal).fields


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


def test_trf5_guide_explains_how_to_confirm_subjects_and_attorneys():
    guide = render_guide(catalog.build_catalog("trf5-1g"))
    assert "Em `processo.assuntos`, use `generic options --run DIR --assunto` para obter `codigo` e `nome`" in guide
    assert "Copie `codigo` e `nome` da consulta de assuntos. Nunca presuma o código CNJ." in guide
    assert "A ficha do representante mostra as partes vinculadas." in guide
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
        assert all(0 <= index < len(snapshot["listas_de_classes"]) for index in choices.values())
    assert snapshot["tipos_de_documento"] and snapshot["prioridades"]


def test_what_differs_between_portals_comes_from_the_portal():
    trf1, trf5 = catalog.build_catalog("trf1-1g"), catalog.build_catalog("trf5-1g")
    assert trf1.field("processo.juizo_100_digital") is not None and trf5.field("processo.juizo_100_digital") is None
    assert "Ente ou autoridade" in trf5.field("parte.tipo_pessoa").options  # type: ignore[union-attr]
    assert "PERITO" in trf1.field("parte.papel_outros").options  # type: ignore[union-attr]
    assert all(
        field.status in ("preenche", "do portal", "bloqueado") for model in (trf1, trf5) for field in model.fields
    )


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
