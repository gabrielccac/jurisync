"""Equivalência offline de planos e fingerprints dos portais com escrita validada."""

import copy
import json
from pathlib import Path

import pytest

from jurisync.connectors.pje.filing import generic
from jurisync.connectors.pje.filing.payload import plan_from_payload
from jurisync.connectors.pje.filing.projection import plan_from_request
from jurisync.connectors.pje.kz_filing import catalog as kz_catalog
from jurisync.connectors.pje.kz_filing import generic as kz_generic
from jurisync.connectors.pje.kz_filing.plan import plan_from_spec, spec_from_payload
from jurisync.connectors.pje.kz_filing.projection import plan_from_request as kz_plan_from_request
from jurisync.core.filing import ArtifactRef
from tests.connectors.pje.test_pje_filing_generic import REQUEST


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
    previous = plan_from_payload(generic.to_payload(request, tmp_path), tenant="teste", store=artifact)
    direct = plan_from_request(request, tmp_path, tenant="teste", resolve=artifact)
    assert direct == previous
    assert [direct.fingerprint(phase) for phase in direct.phases] == [
        previous.fingerprint(phase) for phase in previous.phases
    ]


@pytest.mark.parametrize("portal", sorted(kz_catalog.PORTALS))
def test_kz_projection_matches_the_previous_plan(tmp_path, portal):
    guide = kz_catalog.guide(portal)
    request = json.loads(guide.split("```json\n", 1)[1].split("```", 1)[0])
    for item in request["documentos"]:
        path = tmp_path / item["arquivo"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4\n%fictitious\n")
    previous = plan_from_spec(spec_from_payload(kz_generic.to_payload(request), tmp_path, artifact, tenant="teste"))
    assert kz_plan_from_request(request, tmp_path, tenant="teste", resolve=artifact) == previous
