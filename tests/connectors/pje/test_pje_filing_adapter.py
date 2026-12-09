"""PjeFilingAdapter against an offline PJe (``pje_draft_fake``), run by the filing core's runner.

Every person, CPF, CNPJ, file and draft here is invented.
"""

import io
import logging
from contextlib import nullcontext
from dataclasses import replace

import pytest
from pypdf import PdfReader, PdfWriter

from jurisync import portals
from jurisync.connectors.pje.filing import PjeFilingAdapter, StoredArtifacts
from jurisync.core import artifacts as artifacts_module
from jurisync.core.artifacts import ArtifactStore
from jurisync.core.filing import (
    ArtifactRef,
    FilingAddress,
    FilingAttributes,
    FilingDocument,
    FilingParty,
    FilingRepresentative,
    FilingRunner,
    InitialFilingDraft,
    LocalFilingStore,
)
from tests.connectors.pje.pje_draft_fake import FakePortal, Person

TRF5 = portals.pje("trf5-1g")
TENANT = "office-test"
AUTHOR = "Fulana Fictícia de Teste"
AUTHOR_CPF = "12345678909"
HOMONYM_CPF = "98765432100"
LAWYER = "Beltrano Inventado Advogado"
LAWYER_CPF = "11122233344"
INSS = ("INSTITUTO FICTÍCIO DE SEGURO", "00000000000191")
CEAB = ("CENTRAL FICTÍCIA DE BENEFÍCIOS", "00000000000272")
MP = ("MINISTÉRIO PÚBLICO IMAGINÁRIO", "00000000000353")
FILE_NAMES = ("Petição inicial de Fulana.pdf", "Laudo Médico Fulana.pdf", "Procuração Fulana.pdf")
SECRETS = (AUTHOR, "Fulana", AUTHOR_CPF, "123.456.789-09", LAWYER, LAWYER_CPF, "Laudo", "Procura", "9001")


def pdf(label: str) -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": label})
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def pages_in_process(stream):
    stream.seek(0)
    return len(PdfReader(stream).pages)


@pytest.fixture(autouse=True)
def quick_pdf_pages(monkeypatch):
    # The store validates PDFs in a subprocess, slow to start on some machines; the page count is the same.
    monkeypatch.setattr(artifacts_module, "_pdf_pages", pages_in_process)


@pytest.fixture
def artifacts(tmp_path):
    return ArtifactStore(tmp_path / "artifacts")


def stored(store, name, content):
    artifact = store.put(TENANT, name, io.BytesIO(content))
    return ArtifactRef(artifact_id=artifact.id, sha256=artifact.sha256, size_bytes=artifact.size, pages=artifact.pages)


def make_spec(artifacts, *, portal="trf5-1g", names=FILE_NAMES, contents=None, priorities=("Juízo 100% Digital",)):
    contents = contents or [pdf(f"doc {index}") for index in range(len(names))]
    refs = [stored(artifacts, name, content) for name, content in zip(names, contents, strict=True)]
    documents = [
        FilingDocument(role="main", doc_type="Petição inicial", description="Petição inicial", artifact=refs[0])
    ] + [
        FilingDocument(
            role="supporting",
            doc_type="Documento Comprobatório" if index == 1 else "Procuração",
            description=f"Anexo {index}",
            artifact=ref,
            volume="1/1" if index == 1 else None,
        )
        for index, ref in enumerate(refs[1:], 1)
    ]
    lawyer = FilingRepresentative(name=LAWYER, cpf=LAWYER_CPF, oab_number="12345", oab_state="PE")
    return InitialFilingDraft(
        tenant=TENANT,
        user="lawyer-1",
        portal=portal,
        court=portal,
        parties=(
            FilingParty(
                pole="active",
                role="AUTOR",
                person_type="PF",
                name=AUTHOR,
                tax_id="123.456.789-09",
                address=FilingAddress(cep="50000-000", numero="10"),
                representatives=(lawyer,),
            ),
            FilingParty(pole="passive", role="RÉU", person_type="public_body", name=INSS[0], tax_id=INSS[1]),
            FilingParty(pole="other", role="FISCAL DA LEI", person_type="public_body", name=MP[0], tax_id=MP[1]),
        ),
        attributes=FilingAttributes(claim_value_cents=500_000, legal_aid=True, priorities=priorities),
        documents=tuple(documents),
        routing={
            "classification": {
                "area": "DIREITO PREVIDENCIÁRIO",
                "jurisdiction": "Cidade Fictícia",
                "judicialClass": "PROCEDIMENTO DO JUIZADO ESPECIAL CÍVEL (436)",
            },
            "subjects": [{"search": "Benefício", "code": "11946", "name": "Benefício Fictício"}],
            "publicBodySearch": {INSS[1]: "instituto", MP[1]: "ministério"},
        },
    )


def make_server(portal=TRF5):
    server = FakePortal(portal)
    server.people[AUTHOR_CPF] = Person(AUTHOR, AUTHOR_CPF)
    server.lawyers[LAWYER_CPF] = (LAWYER, "OAB PE12345")
    server.bodies = [INSS, CEAB, MP]
    server.subjects = {
        "11946": "DIREITO PREVIDENCIÁRIO | Benefício Fictício (11946)",
        "6101": "DIREITO PREVIDENCIÁRIO | Benefício Inventado (6101)",
    }
    server.ceps = {"50000-000"}
    return server


@pytest.fixture
def server():
    return make_server()


def adapter_for(server, artifacts, portal=TRF5):
    return PjeFilingAdapter(
        portal, lambda _: nullcontext(server.session()), StoredArtifacts(artifacts), sleep=lambda seconds: None
    )


@pytest.fixture
def store(tmp_path):
    with LocalFilingStore(tmp_path / "filing.sqlite") as store:
        yield store


def runner_for(store, adapter, key="trf5-1g"):
    return FilingRunner(store, {key: adapter}, owner="runner:test", lease_seconds=30, heartbeat_seconds=0.05)


def run_to_end(runner, spec, key="k1"):
    snapshot = runner.enqueue(spec, idempotency_key=key)
    assert runner.wait(snapshot.job_id, 30)
    return runner.status(spec.tenant, snapshot.job_id, event_limit=100)


def resume(runner, spec, job_id):
    runner.start_or_resume(spec.tenant, job_id)
    assert runner.wait(job_id, 30)
    return runner.status(spec.tenant, job_id, event_limit=100)


def test_the_runner_prepares_a_complete_draft_end_to_end(server, artifacts, store, caplog):
    caplog.set_level(logging.DEBUG)
    spec = make_spec(artifacts)
    runner = runner_for(store, adapter_for(server, artifacts))
    status = run_to_end(runner, spec)
    assert status.issue is None, status.issue
    assert status.state == "ready"
    assert status.next_action.action == "manual_protocol_in_portal"
    assert server.created == 1 and server.stale == 0
    draft = server.drafts[status.remote_draft_id]
    assert draft.subjects == ["11946"]
    assert [party["kind"] for party in draft.active] == ["author", "attorney"]
    assert draft.passive == [{"name": INSS[0], "cnpj": INSS[1]}]
    assert draft.others[0]["role"] == "FISCAL DA LEI"
    assert (draft.legal_aid, draft.claim, draft.priorities) == ("true", "5.000,00", ["Juízo 100% Digital"])
    assert [doc["type"] for doc in draft.documents] == ["Petição inicial", "Documento Comprobatório", "Procuração"]
    assert [doc.get("number") for doc in draft.documents[1:]] == ["1/1", ""]
    assert server.people[AUTHOR_CPF].addresses == [{"cep": "50000-000", "numero": "10"}]
    codes = [event.code for event in status.events]
    assert "hash_unverifiable" in codes and codes[-1] == "ready"
    runner.shutdown()
