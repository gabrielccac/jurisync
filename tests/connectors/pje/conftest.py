"""Fixtures of the PJe filing tests (the helpers are in ``filing_support``)."""

import json

import pytest

from jurisync.core import artifacts as artifacts_module
from jurisync.core.artifacts import ArtifactStore
from jurisync.core.filing import LocalFilingStore
from tests.connectors.pje.filing_support import (
    AUTHOR,
    AUTHOR_CPF,
    INSS,
    LAWYER,
    LAWYER_CPF,
    MP,
    make_server,
    pages_in_process,
    pdf,
)


@pytest.fixture(autouse=True)
def page_capacity(monkeypatch):
    # The fake portal sets its profile's page capacity to its own page size; undone after each test.
    from jurisync.connectors.pje.filing import profiles

    monkeypatch.setattr(profiles, "PROFILES", dict(profiles.PROFILES))


@pytest.fixture(autouse=True)
def fake_new_logins(monkeypatch):
    # A dedicated login (``run.new_login``) is a new session of the fake portal the test made last; never a real login.
    from jurisync.connectors.pje.filing import run
    from tests.connectors.pje import pje_draft_fake

    made = []
    original = pje_draft_fake.FakePortal.__init__

    def remembered(self, *args, **kwargs):
        original(self, *args, **kwargs)
        made.append(self)

    def new_login(portal_key):
        if not made:
            raise AssertionError("a test asked for a real PJe login")
        return made[-1].session()

    monkeypatch.setattr(pje_draft_fake.FakePortal, "__init__", remembered)
    monkeypatch.setattr(run, "new_login", new_login)
    monkeypatch.setattr(run, "read_login", new_login)


@pytest.fixture(autouse=True)
def quick_pdf_pages(monkeypatch):
    # The store validates PDFs in a subprocess, slow to start on some machines; the page count is the same.
    monkeypatch.setattr(artifacts_module, "_pdf_pages", pages_in_process)


@pytest.fixture
def artifacts(tmp_path):
    return ArtifactStore(tmp_path / "artifacts")


@pytest.fixture
def server():
    return make_server()


@pytest.fixture
def store(tmp_path):
    with LocalFilingStore(tmp_path / "filing.sqlite") as store:
        yield store


def legacy_run_payload(run):
    tmp_path = run.parent
    return {
        "portal": "trf5-1g",
        "classification": {
            "area": "DIREITO PREVIDENCIÁRIO",
            "jurisdiction": "Cidade Fictícia",
            "judicialClass": "PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL (436)",
        },
        "subjects": [{"search": "Benefício", "code": "11946", "name": "Benefício Fictício"}],
        "authorCpf": AUTHOR_CPF,
        "author": {"name": AUTHOR, "address": {"cep": "50000000", "numero": "10"}},
        "attorney": {"cpf": LAWYER_CPF, "name": LAWYER, "oabNumber": "12345", "oabState": "PE"},
        "passive": {"search": "instituto", "cnpj": INSS[1], "name": INSS[0]},
        "otherParticipants": [{"role": "FISCAL DA LEI", "search": "ministério", "cnpj": MP[1], "name": MP[0]}],
        "characteristics": {"claimValue": "5.000,00", "legalAid": True, "injunction": False, "priority": False},
        "documents": {
            "main": {"path": str(tmp_path / "peticao.pdf"), "type": "Petição inicial"},
            "supporting": [{"path": str(tmp_path / "laudo.pdf"), "type": "Documento Comprobatório", "number": "1/1"}],
        },
    }


@pytest.fixture
def run_dir(tmp_path, monkeypatch):
    from jurisync.connectors.pje.filing import projection
    from jurisync.connectors.pje.filing.migrate import jsf_request

    # The fake portal's classes and TPU names are deliberately invented.
    real_catalog = projection.catalog_of

    def fake_catalog(portal):
        catalog = real_catalog(portal)
        fields = tuple(
            field.model_copy(
                update={
                    "observed_options": None,
                    "required": field.required and field.id != "processo.segredo_justica_motivo",
                }
            )
            for field in catalog.fields
        )
        if portal == "trf5-1g":
            from jurisync.core.filing.catalog import CatalogField

            fields += (
                CatalogField(
                    id="processo.conflito_competencia",
                    scope="processo",
                    label="Conflito fictício",
                    kind="choice",
                    status="preenche",
                    depends_on=("processo.classe",),
                    options=("Câmara Fictícia",),
                ),
            )

        return catalog.model_copy(update={"fields": fields, "checks_tpu_subjects": False})

    monkeypatch.setattr(projection, "catalog_of", fake_catalog)
    run = tmp_path / "run-local"
    run.mkdir()
    for name in ("peticao.pdf", "laudo.pdf"):
        (tmp_path / name).write_bytes(pdf(name))
    (run / "pedido.json").write_text(json.dumps(jsf_request(legacy_run_payload(run))), encoding="utf-8")
    return run


@pytest.fixture(autouse=True)
def fake_snapshot_catalog(monkeypatch):
    from jurisync.connectors.pje.filing import adapter, projection

    def catalog(portal):
        found = projection.catalog_of("trf5-1g" if portal == "trf9-1g" else portal)
        fields = tuple(
            field if field.id == "processo.prioridades" else field.model_copy(update={"observed_options": None})
            for field in found.fields
        )
        return found.model_copy(update={"portal": portal, "fields": fields, "checks_tpu_subjects": False})

    monkeypatch.setattr(adapter, "catalog_of", catalog)
